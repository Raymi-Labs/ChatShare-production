"""聊天域的路由（方案 3.3 / 6.3）。

分两部分：

  `router`          主站上的 `/chat/enter`——发一张一次性票据，然后 302 到聊天域
  `create_chat_app()`  聊天域自己的应用

**为什么是两个 app 而不是一套路由按路径分**：主站和聊天域在生产上是两台机器、
两个域名（方案 6.3 实测：入口在洛杉矶，聊天页在 Buffalo）。靠路径区分会让我们
以为它们在一起，部署时才发现分不开。

聊天域的每一个请求都要过三道：

  1. 认会话（`session.resolve`）——认不出就是没登录
  2. 解析席位（`entry.resolve_seat`）——**每次都重新解析，不缓存**。
     席位会因为换号、到期、故障随时变。
  3. 交给代理（`proxy`）——它自己再走放行名单和身份投影
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse

from chatshare import config
from chatshare.db import Db
from chatshare.errors import ChatShareError, Cooling, Denied, NotFound
from chatshare.mirror import entry, files, proxy, sandbox
from chatshare.mirror.allowlist import decide_api
from chatshare.mirror.entry import SeatRef
from chatshare.site import deps, routes_ws, session
from chatshare.upstream import client
from chatshare.upstream.gate import Gate

router = APIRouter()


@router.get("/chat/enter")
async def enter_chat(db: deps.DbDep, user: deps.UserDep):
    """主站的进入口。

    四跳在这里压成一跳：发票据后直接 303 到聊天域的最终地址，中间那几跳
    不再让浏览器跑腿。实测跳转链的服务端处理只占 37–111 毫秒，
    省下的全是三次跨太平洋往返。
    """
    ticket, seat = await entry.issue(db, user.user_id)
    return RedirectResponse(f"{entry.chat_origin(seat.exclusive)}/enter?t={ticket}",
                            status_code=303)


async def _db(request: Request) -> Db:
    return request.app.state.db


def _sandbox_archive() -> sandbox.Archive:
    """沙箱留档的落盘位置。

    **按进程建一次就够**（它只是个目录句柄，没有状态），所以按目录缓存。
    上游一次漏传文件时，这里存着的上一次原文就是用户不白屏的保险
    （2026-09-14 那次事故买的就是这份保险）。
    """
    global _ARCHIVE
    if _ARCHIVE is None:
        _ARCHIVE = sandbox.Archive(config.settings.data_dir / "sandbox")
    return _ARCHIVE


_ARCHIVE: sandbox.Archive | None = None


# ---------------------------------------------------------------- 聊天域

def create_chat_app(db: Db | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        database = db or Db(config.settings.db_path)
        database.migrate()
        app.state.db = database
        app.state.gate = Gate(database)
        # WebSocket 的上游连接口。**实现在 `upstream/client.py`**：
        # 出网点必须唯一（分层测试守着），而且 socket 必须和 HTTP 走同一份
        # 出口与指纹——换一套 TLS 栈等于让上游看到同一个号有两副面孔。
        from chatshare.upstream.client import connect_socket
        app.state.ws_connector = connect_socket
        yield
        database.close_all()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    # WebSocket 路由按协议类型匹配，HTTP 的 `/{path:path}` 挡不住它，
    # 所以注册位置不影响匹配——但放在最前面读起来最清楚。
    app.include_router(routes_ws.router)

    @app.exception_handler(ChatShareError)
    async def on_error(request: Request, exc: ChatShareError):
        if isinstance(exc, NotFound):
            # 放行名单拒绝时也是 404，而且**返回体是一样的**——
            # 「此功能不开放」等于告诉试探的人「这里有东西，只是不给你」。
            return Response(status_code=404)
        if isinstance(exc, Denied):
            # **登录页在主站，聊天域没有这一页。**
            # 以前这里写的是 `RedirectResponse("/login")` —— 那是聊天域自己的
            # `/login`，它落到兜底路由、又触发一次 Denied、再弹一次……用户看到的是
            # 「重定向次数过多」。聊天域不认识任何一个用户，它只知道主站。
            return RedirectResponse(f"{config.settings.site_origin}/login", status_code=303)
        return JSONResponse({"error": str(exc)}, status_code=403)

    @app.exception_handler(Cooling)
    async def on_cooling(request: Request, exc: Cooling):
        return JSONResponse({"error": "服务繁忙，请稍后重试。",
                             "retry_at": exc.retry_at}, status_code=429)

    # ---- 进入 ----

    @app.get("/healthz")
    async def healthz(request: Request):
        """聊天域的探活。和主站同一个口径：只验能不能读库，不验上游。"""
        database: Db = request.app.state.db

        def probe(conn):
            return conn.execute("SELECT 1").fetchone()[0]

        try:
            await database.run_read(probe)
        except Exception as exc:                      # noqa: BLE001
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=503)
        return JSONResponse({"ok": True})

    @app.get("/enter")
    async def do_enter(t: str, db: Annotated[Db, Depends(_db)]):
        """消费票据，在这里建立聊天域的登录态。

        **票据是一次性的**：同一张用第二次会拿到 404。这是安全边界，
        压掉的三跳不能把这个性质一起压掉。
        """
        seat = await entry.consume(db, t)
        sid, _ = await session.create(db, seat.user_id)
        response = RedirectResponse("/", status_code=303)
        # 不加 Domain：这是宿主专属 cookie，只发给聊天域这一个主机名。
        # 共享到父域等于让主站的任何子域都能读到它。
        response.set_cookie(session.COOKIE_NAME, sid, httponly=True, secure=True,
                            samesite="lax", max_age=config.settings.session_days * 86400,
                            path="/")
        return response

    @app.get("/chat/exit")
    async def chat_exit(request: Request, db: Annotated[Db, Depends(_db)]):
        sid = request.cookies.get(session.COOKIE_NAME, "")
        if sid:
            await session.revoke(db, sid, "chat_logout")
        response = RedirectResponse(config.settings.site_origin, status_code=303)
        response.delete_cookie(session.COOKIE_NAME, path="/")
        return response

    # ---- 沙箱 ----
    #
    # 深度研究的界面跑在一个 iframe 里，它的资源来自 `web-sandbox.oaiusercontent.com`。
    # 那个域用户连不上（直连官方正是他付费要解决的问题），而**没有这一层，
    # 研究面板会一直白屏**——这是必须保留的 15 项机制之一。
    #
    # 路径形状由 `sandbox.rewrite` 决定：页面里的沙箱域被改写成 `<origin>/sandbox`。
    # **必须注册在 `/{path:path}` 之前**，否则会被兜底路由吃成页面请求。

    @app.get("/sandbox/{path:path}")
    async def sandbox_asset(path: str, request: Request,
                            db: Annotated[Db, Depends(_db)]):
        seat = await _seat_or_login(db, request)
        asset = await sandbox.serve(
            request.app.state.gate, _sandbox_archive(),
            account_id=seat.account_id, path="/" + path,
            origin=entry.chat_origin(seat.exclusive),
            query=request.url.query,
        )
        # ETag 来自**上游原文**（`sandbox.etag(entry.body)`），不是改写后的字节——
        # 改写只跟 origin 有关，而 origin 对同一个部署是常量。
        if request.headers.get("if-none-match") == asset.etag:
            return Response(status_code=304)
        return Response(content=asset.body, media_type=asset.content_type,
                        headers={"etag": asset.etag, "cache-control": "no-cache"})

    # ---- 上传代发 ----
    #
    # 浏览器拿到的是句柄（`proxy._hide_upload_url` 换的），真地址只存在服务端。
    # 上传走这个路由代发：**必须从账号固定的出口出去**，而且不能用浏览器直连——
    # 上游那个地址通常在另一个域，用户根本连不上。
    #
    # `PUT` 与 `POST` 都收：上游要哪种我们照抄，不让浏览器去猜。

    @app.api_route("/upload/{handle}", methods=["PUT", "POST"])
    async def upload_relay(handle: str, request: Request,
                           db: Annotated[Db, Depends(_db)]):
        seat = await _seat_or_login(db, request)
        try:
            target, account_id = await files.relay_target(db, handle, seat.user_id)
        except NotFound:
            # 别人的句柄、过期的句柄、不存在的句柄，对外表现一样。
            return Response(status_code=404)

        body = await request.body()
        headers = {"content-type": request.headers.get("content-type", "application/octet-stream")}
        async with request.app.state.gate.use(account_id, "file", user_id=seat.user_id) as lease:
            try:
                response = await client.request(lease, request.method, target,
                                                headers=headers, body=body)
            except client.UpstreamNetworkError as exc:
                await lease.release(client.network_outcome(exc))
                raise
            await lease.release(response.outcome())

        if response.status < 400:
            await files.mark_uploaded(db, handle, seat.user_id)
        return Response(status_code=response.status)

    # ---- 接口 ----
    #
    # **必须注册在 `/{path:path}` 之前。** Starlette 按注册顺序匹配，
    # 通配路由放在前面会把 `/backend-api/*` 全吃成页面请求——
    # 表现是接口全部返回 HTML，而且不会报错，只会让人以为官方改版了。

    @app.api_route("/backend-api/{path:path}",
                   methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def chat_api(path: str, request: Request, db: Annotated[Db, Depends(_db)]):
        return await _serve_api(request, db, path="backend-api/" + path)

    @app.api_route("/backend-alt/{path:path}",
                   methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def chat_api_alt(path: str, request: Request, db: Annotated[Db, Depends(_db)]):
        return await _serve_api(request, db, path="backend-alt/" + path)

    # ---- 页面 ----

    @app.get("/")
    async def chat_home(request: Request, db: Annotated[Db, Depends(_db)]):
        return await _serve_page(request, db, path="/")

    @app.get("/c/{conv_id}")
    async def chat_conversation(conv_id: str, request: Request,
                                db: Annotated[Db, Depends(_db)]):
        # 归属校验在代理之外再做一次：`/c/<编号>` 是可以被猜的，
        # 而正文的归属在 `conversations` 台账里。
        return await _serve_page(request, db, path=f"/c/{conv_id}")

    @app.api_route("/{path:path}",
                   methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
    async def chat_page_or_asset(path: str, request: Request,
                                 db: Annotated[Db, Depends(_db)]):
        """兜底：接口、页面、静态资源，或 404。

        **这是接口还是页面，由放行名单说，不按 URL 前缀猜。**
        上面那两条 `/backend-api/*` / `/backend-alt/*` 只覆盖了前缀是这两个的接口，
        而名单里还有别的接口路径——`api/auth/session`（本地合成会话）、`ces/*`（遥测，
        本地吃掉）。它们没有那两个前缀，于是以前一律落到页面兜底，**名单上写着
        「本地合成」的那条规则永远走不到**。

        后果不是 404 而已：官方前端拿不到会话应答就认为「没登录」，整页渲染成匿名态。
        页面看着还在，**发消息一点反应都没有**——用户那一句显示出来了，助手那一条永远
        空白。实测就是这样。这和上面那条「页面的 JS 没换域名」是同一类毛病：
        接口能不能通，决定的是产品能不能用。
        """
        seat = await _seat_or_login(db, request)
        action, _rule = decide_api(path, exclusive=seat.exclusive)
        if action != "deny":
            return await _serve_api(request, db, path=path, seat=seat)
        if request.method != "GET":
            return Response(status_code=405)
        return await _serve_page(request, db, path="/" + path, seat=seat)

    return app


async def _seat_or_login(db: Db, request: Request):
    """认会话 + 解析席位。聊天域每个请求都要走。"""
    sid = request.cookies.get(session.COOKIE_NAME, "")
    user = await session.resolve(db, sid)
    if user is None:
        raise Denied("请先登录。")
    return await entry.resolve_seat(db, user.user_id)


async def _serve_page(request: Request, db: Db, *, path: str,
                      seat: SeatRef | None = None) -> Response:
    seat = seat or await _seat_or_login(db, request)
    result = await proxy.fetch_page(db, request.app.state.gate,
                                    account_id=seat.account_id, owner_id=seat.user_id,
                                    path=path, exclusive=seat.exclusive)
    if result.status == 404:
        return Response(status_code=404)
    return Response(content=result.body, status_code=result.status,
                    headers=result.headers, media_type=None)


async def _serve_api(request: Request, db: Db, *, path: str,
                     seat: SeatRef | None = None) -> Response:
    # 席位可以由调用方先解析好再传进来：兜底路由必须先知道席位才能问名单，
    # 再解析一次就是同一个请求里问两遍库（而且两遍的答案必须一致才有意义）。
    seat = seat or await _seat_or_login(db, request)
    body = await request.body()
    result = await proxy.forward_api(
        db, request.app.state.gate,
        account_id=seat.account_id, owner_id=seat.user_id,
        path=path, method=request.method,
        headers={k.lower(): v for k, v in request.headers.items()},
        body=body, exclusive=seat.exclusive,
        stream="text/event-stream" in request.headers.get("accept", ""),
        sid=request.cookies.get(session.COOKIE_NAME, ""),
    )
    if result.stream is not None:
        return StreamingResponse(result.stream, status_code=result.status,
                                 headers=result.headers)
    return Response(content=result.body, status_code=result.status, headers=result.headers)
