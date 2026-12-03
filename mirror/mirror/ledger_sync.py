"""绑定归属与用量的持久 outbox。

事件先写本地队列文件，再异步发送；200/409 才确认，网络失败或 5xx 退避重试。
生产必须设置 state_dir。冷启动 hydrate 必须完整成功；每个用户请求还要向业务站
核验 grant 和当前绑定，业务站不可达时拒绝授权。队列只存资源 ID、标题和计数。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path

from curl_cffi.requests import AsyncSession, RequestsError

from .observability import internal_headers

log = logging.getLogger("mirror.ledger")

# 业务站一跳的超时。本地网络，一秒足够；三秒不让一台忙的机器误伤。
TIMEOUT = 3.0

# 请求号的字母表。和业务站那份（`carpool/ids.py`）同一套：去掉形近字，
# 因为**这个号会被人从屏幕上抄到聊天窗口里**。
_REF_ALPHABET = "23456789abcdefghkmnpqrstuvwxyz"


def send_ref() -> str:
    """一次发送的号。12 个字符，够在 7 天的日志里不撞，也够短到能念。"""
    import secrets
    return "".join(secrets.choice(_REF_ALPHABET) for _ in range(12))


class LedgerSync:
    """写回队列 + 启动时的一次读。"""

    def __init__(self, origin: str, key: str, path: str = "") -> None:
        self._origin = origin.rstrip("/")
        self._key = key
        self._queue: asyncio.Queue[tuple[str, dict]] = asyncio.Queue()
        self._task: asyncio.Task | None = None
        self._path = Path(path) if path else None
        self._pending: list[tuple[str, dict]] = []
        if self._path and self._path.exists():
            self._pending = [(p, b) for p, b in json.loads(self._path.read_text())]
            for item in self._pending:
                self._queue.put_nowait(item)
        if self._pending:
            self._ensure_drainer()

    def _save(self) -> None:
        if self._path:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            temp = self._path.with_suffix(".tmp")
            with temp.open("w") as handle:
                json.dump(self._pending, handle)
                handle.flush()
                os.fsync(handle.fileno())
            temp.replace(self._path)
            directory = os.open(self._path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)

    # ------------------------------------------------------------ 写

    def claim(self, account_id: str, seat: str, conv_id: str) -> None:
        self._put("conversations/claim",
                  {"account_id": account_id, "seat": seat, "conv_id": conv_id})

    def titles(self, account_id: str, seat: str, titles: dict[str, str]) -> None:
        if titles:
            self._put("conversations/titles",
                      {"account_id": account_id, "seat": seat, "titles": titles})

    def usage(self, account_id: str, seat: str, feature: str, used: int,
              window_key: str) -> None:
        self._put("usage", {"account_id": account_id, "seat": seat,
                            "feature": feature, "used": used,
                            "window_key": window_key})

    def outcome(self, account_id: str, seat: str, ok: bool, ms: int = 0,
                detail: str = "", request_id: str = "") -> None:
        """报一次**发送**的结局。

        用户对这件事的说法是「我按了发送，没反应」。而「没反应」到底是什么
        （上游 429、超时、被额度挡了、还是他自己的网络）**只在这里知道**——
        业务站那边只看见他点过「进入聊天」。

        所以这一条是让两边连起来的那根线：后台按号或按席位一查，就能看到
        「这个位置刚才的每一次发送分别是什么结局」。
        """
        self._put("log", {"request_id": request_id or send_ref(),
                          "account_id": account_id, "seat": seat,
                          "action": "chat.send", "ok": ok, "ms": ms,
                          "detail": detail})

    def _put(self, path: str, body: dict) -> None:
        scope = body.get("seat", "")
        if "@" in scope:
            body = dict(body)
            body["seat"], body["binding_id"] = scope.split("@", 1)
        item = (path, body)
        if item not in self._pending:
            self._pending.append(item)
            self._queue.put_nowait(item)
        try:
            self._save()
        finally:
            # A storage outage must leave runnable retry work, even though the
            # caller cannot yet publish the local ownership change.
            self._ensure_drainer()

    async def start(self) -> None:
        self._ensure_drainer()

    def _ensure_drainer(self) -> None:
        if self._task is not None and not self._task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            # 没有事件循环：入队的东西发不出去，本地那份仍是真相。跳过而不是报错。
            return
        self._task = loop.create_task(self._drain())

    async def _drain(self) -> None:
        async with AsyncSession() as client:
            while True:
                path, body = await self._queue.get()
                delay = 1
                while True:
                    try:
                        # Retry a failed initial save before any remote commit.
                        self._save()
                        answer = await client.post(
                            f"{self._origin}/internal/{path}", json=body,
                            headers=internal_headers(self._key), timeout=TIMEOUT)
                        if answer.status_code in (200, 409):
                            index = self._pending.index((path, body))
                            item = self._pending.pop(index)
                            try:
                                self._save()
                            except OSError:
                                self._pending.insert(index, item)
                                raise
                            self._queue.task_done()
                            break
                        log.warning("ledger retry path=%s status=%s", path, answer.status_code)
                    except (RequestsError, OSError) as error:
                        log.warning("ledger retry path=%s error=%s", path, type(error).__name__)
                    await asyncio.sleep(delay)
                    delay = min(30, delay * 2)

    # ------------------------------------------------------------ 读

    async def authorize(self, who) -> bool:
        if not who.binding_id or not who.grant_id:
            return False
        try:
            async with AsyncSession() as client:
                answer = await client.post(f"{self._origin}/internal/entry/validate",
                    json={"grant_id": who.grant_id, "account_id": who.account_id,
                          "seat": who.seat, "binding_id": who.binding_id},
                    headers=internal_headers(self._key), timeout=TIMEOUT)
            if answer.status_code == 403:
                return False
            if answer.status_code != 200:
                log.warning("authorization stage=validate status=%s", answer.status_code)
                raise RuntimeError("authorization unavailable")
            payload = answer.json()
            if not isinstance(payload, dict):
                raise ValueError("invalid authorization answer")
            return payload.get("valid") is True
        except (RequestsError, ValueError) as exc:
            log.warning("authorization stage=validate error=%s", type(exc).__name__)
            raise RuntimeError("authorization unavailable") from exc

    async def activity(self, who, *, touch=False):
        try:
            async with AsyncSession() as client:
                answer = await client.post(f"{self._origin}/internal/entry/activity",
                    json={"grant_id": who.grant_id, "account_id": who.account_id,
                          "seat": who.seat, "binding_id": who.binding_id, "touch": touch},
                    headers=internal_headers(self._key), timeout=TIMEOUT)
            if answer.status_code == 403:
                return None
            if answer.status_code != 200:
                raise RuntimeError("lease activity unavailable")
            data = answer.json()
            if (not isinstance(data, dict) or type(data.get('idle_seconds')) is not int
                    or data['idle_seconds'] < 0 or type(data.get('running')) is not bool):
                raise ValueError("invalid lease status")
            return data
        except (RequestsError, ValueError) as exc:
            raise RuntimeError("lease activity unavailable") from exc

    async def support_binding(self, account_id, seat, conversation, instance_id):
        body = {'account_id': account_id, 'seat': seat, 'conversation': conversation, 'instance_id': instance_id}
        try:
            async with AsyncSession(trust_env=False) as client:
                answer = await client.post(f'{self._origin}/internal/support-download/binding',
                    json=body, headers=internal_headers(self._key), timeout=TIMEOUT, allow_redirects=False)
            if answer.status_code == 403:
                return None
            if answer.status_code != 200:
                raise RuntimeError('support binding unavailable')
            data = answer.json()
            if (not isinstance(data, dict) or data.get('binding_id') != 'b-' + seat[3:]
                    or not isinstance(data.get('lease_id'), str) or not data['lease_id']
                    or type(data.get('ends_at')) is not int):
                raise ValueError('invalid support binding')
            return data
        except (RequestsError, ValueError) as exc:
            raise RuntimeError('support binding unavailable') from exc

    async def hydrate(self, account_id: str) -> dict:
        """业务库上关于这个号的一切：`{owned, released, counters}`。

        **`released` 和 `owned` 一样重要**：它是凭证作废的依据。只把归属补回来
        而不补它，等于把上一任乘客的老凭证复活——他的凭证签名有效、没过期、
        席位号相同，就能读到新买家的会话。

        读不到或缺字段时抛错，不能把未知撤销状态解释成空表。
        """
        found: dict = {"owned": {}, "released": {}, "bindings": {}, "counters": []}
        try:
            async with AsyncSession() as client:
                headers = internal_headers(self._key)
                for path in ("conversations", "usage"):
                    answer = await client.get(f"{self._origin}/internal/{path}",
                        params={"account_id": account_id}, headers=headers, timeout=TIMEOUT)
                    if answer.status_code != 200:
                        log.warning("authorization stage=hydrate endpoint=%s status=%s",
                                    path, answer.status_code)
                        raise RuntimeError("authorization hydrate failed")
                    payload = answer.json()
                    if not isinstance(payload, dict):
                        raise ValueError("invalid authorization snapshot")
                    fields = (("owned", dict), ("released", dict), ("bindings", dict)) if path == "conversations" else (("counters", list),)
                    for key, shape in fields:
                        value = payload.get(key)
                        if not isinstance(value, shape):
                            raise ValueError("invalid authorization snapshot")
                        found[key] = value
        except (RequestsError, ValueError) as error:
            log.warning("authorization stage=hydrate endpoint=%s error=%s",
                        path, type(error).__name__)
            raise RuntimeError("authorization unavailable") from error
        found["released"] = {str(k): int(v) for k, v in found["released"].items()
                             if isinstance(v, (int, float))}
        return found

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):     # noqa: BLE001
                pass
            self._task = None
