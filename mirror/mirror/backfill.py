"""把本地账本里已有的归属推回业务站。**上线时跑一次。**

归属从「镜像自己的一个文件」变成「镜像写、业务站也存一份」之后，老部署上
有一批认领只存在于那个文件里——它们创建于这次改动之前，业务站从没见过。
不管它们，那批对话在后台就是查不到的；而只要本地文件一丢，它们就退回号主。

    docker exec -i mirror python -m mirror.backfill

它读 `/state/ledger/*.json`（或 `MIRROR_STATE` 指的地方），逐个账号把 `owned`
推给业务站。**只增不改**：业务站那边是 `ON CONFLICT DO NOTHING`，所以重跑安全，
而一条已经属于别人的记录不会被这次推送改走。

**它不打印凭据，也不打印对话内容**——只有账号和条数。
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import pathlib
import sys

from curl_cffi.requests import AsyncSession, RequestsError

from .config import load_settings
from .observability import internal_headers

log = logging.getLogger("mirror.backfill")

TIMEOUT = 5.0


def ledgers(state_dir: str) -> list[tuple[str, dict[str, str]]]:
    """每个账号那一份账本：`(账号, {对话: 席位})`。"""
    if not state_dir:
        return []
    directory = pathlib.Path(state_dir) / "ledger"
    if not directory.is_dir():
        return []
    out = []
    for path in sorted(directory.glob("*.json")):
        try:
            raw = json.loads(path.read_text())
        except (OSError, ValueError) as error:
            print(f"读不了 {path.name}：{error}", file=sys.stderr)
            continue
        owned = raw.get("owned") if isinstance(raw, dict) else None
        if isinstance(owned, dict) and owned:
            out.append((path.stem, {str(k): str(v) for k, v in owned.items()}))
    return out


async def push(origin: str, key: str, account_id: str,
               owned: dict[str, str]) -> int:
    """把一份归属推过去，返回成功条数。**逐条**，因为业务站那边逐条判断席位。"""
    sent = 0
    async with AsyncSession() as client:
        for conv_id, seat in owned.items():
            try:
                answer = await client.post(
                    f"{origin}/internal/conversations/claim",
                    json={"account_id": account_id, "seat": seat, "conv_id": conv_id},
                    headers=internal_headers(key), timeout=TIMEOUT)
            except RequestsError as error:
                print(f"  {account_id}: 发不出去（{type(error).__name__}）", file=sys.stderr)
                break
            if answer.status_code == 200:
                sent += 1
            elif answer.status_code != 409:
                # 409 是「席位已经放掉了」，正常；其余要看得见。
                print(f"  {account_id}: 被拒 {answer.status_code}", file=sys.stderr)
    return sent


async def main() -> int:
    settings = load_settings()
    if not settings.control_ready:
        print("没有配业务站（MIRROR_CONTROL / MIRROR_CONTROL_KEY），无处可推",
              file=sys.stderr)
        return 2
    books = ledgers(settings.state_dir)
    if not books:
        print(f"{settings.state_dir or '(未配 MIRROR_STATE)'} 下没有本地账本")
        return 0
    total = 0
    for account_id, owned in books:
        sent = await push(settings.control_origin, settings.control_key,
                          account_id, owned)
        total += sent
        print(f"{account_id}：本地 {len(owned)} 条，推过去 {sent} 条")
    print(f"合计推过去 {total} 条。重跑安全（业务站那边先到先得）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
