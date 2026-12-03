"""本地应答的接口。

有些请求**不该转发给上游**，理由分三类：

  1. **上游的数据是整号所有人的。** 历史列表、置顶、项目列表——转发出去
     等于把同车别人的对话标题列给用户看。列表由本站台账回答。
  2. **上游的应答里带凭据。** `api/auth/session` 会把账号的登录令牌返回给
     浏览器。这个必须要本地合成，绝不下发上游令牌。
  3. **它对我们没有价值。** 遥测（`ces/`）转出去只是白占出口，还多一个
     被上游看出「这个号的请求长得和正常浏览器不一样」的机会。

这里所有的应答都用**本站的编号与合成身份**，不是上游的。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Mapping

from chatshare import clock
from chatshare.db import Db
from chatshare.errors import NotFound
from chatshare.mirror import history

Json = dict | list


@dataclass(frozen=True)
class LocalResponse:
    status: int
    body: bytes
    headers: dict[str, str]


def _ok(payload: Json, *, status: int = 200) -> LocalResponse:
    return LocalResponse(
        status,
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode(),
        {"content-type": "application/json; charset=utf-8", "cache-control": "no-store"},
    )


def _empty(status: int = 200) -> LocalResponse:
    return LocalResponse(status, b"", {"cache-control": "no-store"})


async def answer(db: Db, path: str, *, owner_id: str, method: str,
                 body: bytes, headers: Mapping[str, str],
                 identity: dict | None = None) -> LocalResponse:
    """按路径分派。**没有兜底分支**——不在下面的路径不该走到这里，
    走到了说明放行名单和这里对不上，那是要修的 bug，不是要吞的输入。
    """
    if path == "backend-api/conversations":
        return await _conversation_list(db, owner_id)
    if path.startswith("backend-api/conversations/"):
        return await _conversation_item(db, owner_id, path)
    if path.startswith("backend-api/chatshare/"):
        return await _chatshare(db, path, owner_id=owner_id, method=method, body=body)
    if path == "api/auth/session":
        return _session_shell(identity or {})
    if path.startswith("backend-api/pins"):
        return _ok([])
    if path.startswith("ces/"):
        return _empty(204)
    raise NotFound(f"本地接口未实现: {path}")


async def _conversation_list(db: Db, owner_id: str) -> LocalResponse:
    """侧栏列表。**完全由本站台账回答，不访问上游。**

    这也顺手解决了旧系统的一个大问题：历史读取是把上游拖垮的主因
    （728 次 429 全撞在一个号上），而其中 86% 来自一个每 30 秒重复拉列表的后台任务。
    """
    items = await history.list_for(db, owner_id)
    return _ok([{
        "id": item.conv_id,
        "title": item.title,
        "update_time": item.updated_at,
        # 换过号的对话在列表里就要看得出来，否则用户点进去才发现打不开。
        "readonly": item.mode != "writable",
    } for item in items])


async def _conversation_item(db: Db, owner_id: str, path: str) -> LocalResponse:
    conv_id = path[len("backend-api/conversations/"):].split("/")[0]
    ref = await history.locate(db, conv_id, owner_id, current_account_id=None)
    return _ok({
        "id": ref.conv_id,
        "title": ref.title,
        "update_time": ref.updated_at,
        "mode": ref.mode,
        "note": ref.note,
    })


async def _chatshare(db: Db, path: str, *, owner_id: str, method: str,
                     body: bytes) -> LocalResponse:
    """本站自有接口。路径形如 `backend-api/chatshare/quota`。

    `backend-alt` 已经在上游被归一过，这里只认一种写法。
    """
    tail = path[len("backend-api/chatshare/"):]

    if tail == "quota":
        from chatshare.mirror import research
        return _ok(await research.quota_view(db, owner_id))

    if tail == "turn-outcome":
        from chatshare.mirror import chat
        return _ok(await chat.record_outcome(db, owner_id, body))

    raise NotFound(f"本站接口不存在: {tail}")


def _session_shell(identity: dict) -> LocalResponse:
    """合成一个会话应答。

    **身份必须与页面启动数据里的那一份逐字相同。** 官方前端把 `/api/auth/session`
    当成「我是谁」，然后拿它和页面里的启动数据对；对不上就认为账号过期，
    带着 `?refresh_account=true` 重新加载，整页渲染成**匿名态**——
    页面看着还在，发消息一点反应都没有。这里以前回的是空身份
    （`"id": ""`、`email: ""`），就等于告诉前端「没登录」。

    身份由调用方传进来，**不在这里重算**：它的派生规则只有一处
    （`identity.synthetic_identity`），页面与接口必须用同一个。

    **三个令牌字段仍然必须为空**。上游这个接口返回的是账号持有者的登录令牌；
    下发出去，任何用户都能拿着它直接连官方——**绕开我们全部的收费控制，
    而且号被回收之后仍然有效**。这正是 2026-09-30 那次泄漏里漏出去的东西之一。
    """
    expires = clock.now() + 30 * 86400
    return _ok({
        "user": {"id": identity.get("id", ""), "name": identity.get("name", "ChatGPT"),
                 "email": identity.get("email", ""), "image": "", "picture": "",
                 "groups": []},
        # 官方前端会看这个字段判断会话还剩多久；空串是「已过期」。
        "expires": datetime.fromtimestamp(expires, timezone.utc).isoformat(),
        "accessToken": "",
        "sessionToken": "",
        "refreshToken": "",
    })
