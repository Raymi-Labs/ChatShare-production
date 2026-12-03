"""镜像专用的接口。**服务端对服务端，浏览器碰不到这些路。**

## 为什么有这一层，而不是让镜像查库

一个进程读得到用户表和订单表，就等于它能读到钱和身份。镜像唯一需要知道的是
「这张票对应哪个席位」「这个号怎么出网」「这条对话是谁创建的」。所以它按需来问，
一次问一件事，而不是拿一个数据库连接。

## 一把钥匙，没配就没有这些路由

**没配密钥时整个路由不存在**——忘了配环境变量的后果是「镜像进不去」，
而不是「谁都能进去」。写成条件注册而不是在函数里判断：不存在的路由不可能被绕过。

## 拒绝时不说原因

密钥不对就 403，不带任何解释，**也不把收到的值记进日志**：它可能是一次试探，
而日志会被人看到。
"""
from __future__ import annotations

import hmac
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from . import accounts, clock, entry, requestlog
from . import conversations as convs
from .config import settings

log = logging.getLogger("carpool")
router = APIRouter()


def _str(body: dict, key: str, limit: int = 64) -> str:
    """取一个字符串字段并截断。所有长度都在这里限死，下面不再各写一遍。"""
    return str(body.get(key, ""))[:limit]


if settings.entry_key:

    def _denied(request: Request, why: str) -> bool:
        given = request.headers.get("x-carpool-key", "")
        if hmac.compare_digest(given, settings.entry_key):
            return False
        log.warning("%s 被拒：密钥不对", why)
        return True

    @router.post("/internal/entry/validate")
    async def validate_entry(request: Request):
        if _denied(request, "entry validate"):
            return JSONResponse({"error": "denied"}, status_code=403)
        from .app import db
        body = await request.json()
        valid = await db.read(lambda c: entry.validate_on(
            c, _str(body, "grant_id", 128), _str(body, "account_id"),
            _str(body, "seat", 32), _str(body, "binding_id"), clock.now()))
        return JSONResponse({"valid": valid}, status_code=200 if valid else 403)

    @router.post("/internal/entry/consume")
    async def consume_entry(request: Request):
        """镜像拿票据换席位、号和到期时间。"""
        if _denied(request, "entry 兑换"):
            return JSONResponse({"error": "denied"}, status_code=403)

        from .app import db
        body = await request.json()
        ticket = _str(body, "ticket", 120)
        grant = await db.run(lambda c: entry.consume_on(c, ticket, clock.now()))
        return {"user_id": grant.user_id, "account_id": grant.account_id,
                "seat": grant.seat, "ends_at": grant.ends_at, "binding_id": grant.binding_id, "grant_id": grant.grant_id}

    @router.post("/internal/account/credentials")
    async def account_credentials(request: Request):
        """镜像来取「这个号怎么出网、凭据是什么」。

        **凭据从这里出去，也只从这里出去。** 后台里导入的号要能用，就必须经过
        这一条。它答的是上游号的凭据——比席位分配更值得保护的东西，
        所以凭据本身**不进日志，连长度都不打**。
        """
        if _denied(request, "凭据请求"):
            return JSONResponse({"error": "denied"}, status_code=403)

        from .app import db
        body = await request.json()
        account_id = _str(body, "account_id")
        payload = await db.read(
            lambda c: accounts.credentials_for_on(c, account_id))
        if payload is None:
            # 404 而不是空包：一个没有凭据的号对镜像来说就是不存在。
            return JSONResponse({"error": "no such account"}, status_code=404)
        return payload

    @router.post("/internal/conversations/claim")
    async def claim_conversation(request: Request):
        """镜像说：这条对话是这个人创建的。

        **第一次认领赢，后来的不改归属。** 一条对话是在一次发送里创建的，
        而那一次发送只属于一个席位；第二次认领要么是重试，要么是别人伸手。

        认领失败（席位已经放掉了）回 409 而不是 200：镜像那边本地账本仍然记着，
        用户不受影响，但**后台必须看得见这件事**——一个「有人认领了却没入库」
        的静默失败，会变成后台显示的归属少了一条。
        """
        if _denied(request, "对话认领"):
            return JSONResponse({"error": "denied"}, status_code=403)

        from .app import db
        body = await request.json()
        ok = await db.run(lambda c: convs.claim_on(
            c, _str(body, "account_id"), _str(body, "seat", 32),
            _str(body, "conv_id"), clock.now(), binding_id=_str(body, "binding_id")))
        return JSONResponse({"claimed": ok}, status_code=200 if ok else 409)

    @router.post("/internal/conversations/titles")
    async def conversation_titles(request: Request):
        """镜像列侧栏时看到的标题，顺手补上。一条一批，不逐条发。"""
        if _denied(request, "标题回填"):
            return JSONResponse({"error": "denied"}, status_code=403)

        from .app import db
        body = await request.json()
        titles = body.get("titles")
        if not isinstance(titles, dict):
            return JSONResponse({"error": "no titles"}, status_code=400)
        changed = await db.run(lambda c: convs.titles_on(
            c, _str(body, "account_id"), _str(body, "seat", 32),
            {str(k): str(v) for k, v in list(titles.items())[:200]}, clock.now(),
            binding_id=_str(body, "binding_id")))
        return {"updated": changed}

    @router.get("/internal/conversations")
    async def list_conversations(request: Request):
        """镜像启动时把归属补回来：这个席位在这个号上拥有哪些对话。

        本地那份账本是运行时的真相，但**丢了不该等于归属丢了**——
        丢一份文件就让所有人的对话退回号主名下，是把一次磁盘事故变成一次泄漏。
        """
        if _denied(request, "归属读取"):
            return JSONResponse({"error": "denied"}, status_code=403)

        from .app import db
        account_id = request.query_params.get("account_id", "")[:64]
        owned, released, bindings = await db.read(lambda c: (
            convs.owned_on(c, account_id, scoped=True), convs.released_on(c, account_id),
            convs.bindings_on(c, account_id)))
        return {"owned": owned, "released": released, "bindings": bindings}

    @router.post("/internal/usage")
    async def record_usage(request: Request):
        """镜像报一个席位在这个窗口里用掉多少。**覆盖，不是累加。**

        累加会把同一个回合算两遍：镜像自己记了一次，这里再加一次。
        """
        if _denied(request, "用量记录"):
            return JSONResponse({"error": "denied"}, status_code=403)

        from .app import db
        body = await request.json()
        await db.run(lambda c: convs.record_usage_on(
            c, _str(body, "account_id"), _str(body, "seat", 32),
            _str(body, "feature", 40), int(body.get("used") or 0),
            _str(body, "window_key"), clock.now(), binding_id=_str(body, "binding_id")))
        return {"ok": True}

    @router.get("/internal/usage")
    async def read_usage(request: Request):
        """镜像启动时读回计数，和归属同一个理由。"""
        if _denied(request, "用量读取"):
            return JSONResponse({"error": "denied"}, status_code=403)

        from .app import db
        rows = await db.read(lambda c: convs.usage_on(
            c, request.query_params.get("account_id", "")[:64], scoped=True))
        return {"counters": [{"seat": s, "feature": f, "window_key": w, "used": n}
                             for (s, f, w), n in rows.items()]}

    # /internal/log is owned exclusively by observability.internal_router:
    # legacy and batch payloads share authentication, limits and privacy checks.
    async def report_log(request: Request):
        """镜像报一次发送的结局。

        **这是两边连起来的那一条线。** 用户报「我刚才发消息没反应」时手里是
        一个请求号；业务站那一行只说了「他点了进入聊天」，真正发生了什么在
        镜像那边（上游回了什么、超时了、还是被配额挡了）。两行落在同一张表上，
        按同一个号一查，故事才是完整的。

        **不收正文**（`requestlog` 的模块文档里写了理由）：这里要的是
        「哪一步失败了」，不是他说了什么。所以字段就这几个，多的会被截断。
        """
        if _denied(request, "日志上报"):
            return JSONResponse({"error": "denied"}, status_code=403)

        from .app import db
        body = await request.json()
        await db.run(lambda c: requestlog.record_on(
            c, requestlog.MIRROR, _str(body, "action", 40),
            bool(body.get("ok", True)),
            request_id=_str(body, "request_id"),
            actor=f"{_str(body, 'account_id')}/{_str(body, 'seat', 32)}".strip("/"),
            ms=int(body.get("ms") or 0), detail=_str(body, "detail", 300),
            at=clock.now()))
        return {"ok": True}
