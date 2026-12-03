"""WebSocket 路由（方案 3.6）。

为什么单独一个文件，和 HTTP 那条路的理由正好相反：**WebSocket 路由不存在被贪婪
通配路由吃掉的问题**——Starlette 按协议类型匹配，`/{path:path}` 那条 HTTP 通配路由
看不见 WebSocket 作用域。所以它可以放心地由 `site/routes_chat.py` 在任意位置挂上；
而 HTTP 的改写入口（`mirror/sockets.py`）刻意**不注册任何路由**，免得出现「代码是对的、
导入也在、功能是死的」。

这一层只做传输与准入：认会话、解析席位、拿闸口的租约、把 Starlette 的 WebSocket
适配成 `sockets.Link`。协议规则（地址改写、不透明引用、帧白名单、身份投影）全在
`chatshare/mirror/sockets.py`，这里一条都不重复。

关闭码只用三类，含义固定：

  1008  策略：没登录、没有席位、引用认不出、来错了域、命令不在白名单、会话作废
  1011  我们这边现在给不了：没配置上游连接口、闸口拒绝放行、上游连不上
  1000  正常结束

**两个必须在握手之外反复核的东西**（见 `sockets.Guard`）：席位会因为换号、到期、
故障随时变；会话会被用户自己下线。一个已经作废的连接继续转发帧，就是把别人的数据
递给这一端，所以中继期间按 `sockets.RECHECK_SECONDS` 复查。

**上游连接口从 `app.state.ws_connector` 取**，没配就明确失败（1011）。它不是可选的
装饰：拿不到它就没有出口、没有指纹、没有凭据可用，接受一条连不上的 socket 只会让
用户看到一个永远不动的界面。
"""
from __future__ import annotations

from urllib.parse import urlsplit

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from chatshare.errors import AccountUnavailable, Cooling, Denied
from chatshare.mirror import entry, identity, sockets
from chatshare.site import session
from chatshare.upstream import client
from chatshare.upstream.gate import Outcome

router = APIRouter()


class _BrowserLink:
    """把 Starlette 的 WebSocket 适配成 `sockets.Link`。

    二进制帧**如实报成 bytes**，不在这一层解成字符串、也不在这一层决定怎么处理：
    「这一帧是什么类型」是协议规则，属于 mirror 那一层。

    这里唯一多出来的是 ASGI 状态机的那两条规矩（见下面两处注释）——它们不是猜的
    兜底，是 Starlette 明确写出来的行为，不处理就会在中继收尾时炸出 RuntimeError。
    """

    def __init__(self, websocket: WebSocket) -> None:
        self._ws = websocket
        self._closed = False

    async def send(self, data: str) -> None:
        if self._closed:
            return
        try:
            await self._ws.send_text(data)
        except WebSocketDisconnect:
            # 对端在这两次之间走了。这是**正常结束**，不是错误：记下来，
            # 让中继按「浏览器断了」这一个方向收尾（调用方会接到这个异常）。
            self._closed = True
            raise

    async def recv(self) -> str | bytes | None:
        message = await self._ws.receive()
        if message["type"] == "websocket.disconnect":
            return None
        if message.get("bytes") is not None:
            return message["bytes"]
        return message.get("text")

    async def close(self, code: int = 1000, reason: str = "") -> None:
        """可以重复调用：两个泵会同时结束，两端也会各自走一次收尾。

        第二次是空操作而不是错误——但 Starlette 在**它自己**已经把 close 发出去
        之后会拒绝再一次（`Cannot call "send" once a close message has been
        sent.`），所以那一种也按「关闭已经完成」处理。
        """
        if self._closed:
            return
        self._closed = True
        try:
            await self._ws.close(code=code, reason=reason)
        except (RuntimeError, WebSocketDisconnect):
            pass


@router.websocket(f"{sockets.RELAY_PATH_PREFIX}/{sockets.REF_SEGMENT}/{{reference}}")
async def relay_user_socket(websocket: WebSocket, reference: str) -> None:
    """中继官方前端的用户 socket。

    准入顺序是**先全部核完再接受连接**：核不过就在 `accept` 之前关掉，
    浏览器侧表现为这次连接没建立，而不是「建立之后立刻断」。
    """
    browser = _BrowserLink(websocket)
    db = websocket.app.state.db
    connector = getattr(websocket.app.state, "ws_connector", None)
    if connector is None:
        await browser.close(1011)
        return

    sid = websocket.cookies.get(session.COOKIE_NAME, "")
    user = await session.resolve(db, sid)
    if user is None:
        await browser.close(1008)
        return
    try:
        seat = await entry.resolve_seat(db, user.user_id)
    except Denied:
        await browser.close(1008)
        return

    origin = entry.chat_origin(seat.exclusive)
    if websocket.url.query or urlsplit(origin).netloc != websocket.headers.get("host", ""):
        # 地址里带查询串：引用本来就完整存在于服务端，客户端没有理由再补参数，
        # 放行它等于让我们去解析一段没校验过的输入。
        # 域不符：引用是按域签发的，换个域来解必须是同一个答案——认不出。
        await browser.close(1008)
        return

    found = await sockets.resolve(db, reference, sid=sid, origin=origin)
    if found is None or found.account_id != seat.account_id:
        # 席位换过号：这个引用指着的上游 socket 属于**上一个**号，
        # 连过去就是拿错的号去接这一轮。作废。
        await browser.close(1008)
        return

    try:
        lease = await websocket.app.state.gate.acquire(
            found.account_id, "history", user_id=user.user_id)
    except (Cooling, AccountUnavailable):
        # 号在冷却或故障：这次不连。页面会重试，而重试是它本来就会做的事。
        await browser.close(1011)
        return

    # 握手也要带上游凭据：在上游眼里这一步就是一次普通的、带会话的请求。
    #
    # 凭据**从租约里取**（闸口放行时已经把凭据和出口、指纹一起读好了）。
    # 以前这里是在拿租约之前自己读一遍库——那样「这个号以什么身份出门」
    # 就有两个答案，而且读到的凭据和租约可能来自不同的时刻。
    try:
        upstream_session = lease.credential("sess")
    except AccountUnavailable:
        await lease.release(Outcome("auth_failed", detail="没有上游会话凭据"))
        await browser.close(1011)
        return

    headers = {
        "Origin": sockets.upstream_origin(),
        "cookie": f"__Secure-next-auth.session-token={upstream_session}",
    }
    try:
        handshake = await connector.connect(lease, found.upstream_url, headers=headers)
    except client.UpstreamNetworkError as exc:
        await lease.release(client.network_outcome(exc))
        await browser.close(1011)
        return
    # **握手一到就结算租约**，和 `proxy.forward_api` 的流式路径同一个口径：
    # 闸口的账是按「一次出网请求」记的，而这个连接可以活很久——握着租约不放
    # 会把这个号的在途数按小时算着，等于用一条长连接替用户占住整个号。
    await lease.release(handshake.outcome())
    if handshake.link is None:
        await browser.close(1011)
        return

    guard = sockets.Guard(
        authorize=_authorizer(db, sid=sid, user_id=user.user_id, account_id=found.account_id),
        topics_owned=lambda batch: sockets.topics_owned(db, batch, owner_id=user.user_id),
    )

    await websocket.accept()
    try:
        await sockets.relay(
            handshake.link, browser,
            mode=sockets.mode_for(exclusive=seat.exclusive),
            identity=identity.synthetic_identity(user.user_id, seat.account_id),
            guard=guard,
        )
    except WebSocketDisconnect:
        # 浏览器先断了。中继已经按这一条结束，不是错误。
        pass
    finally:
        await handshake.link.close()


def _authorizer(db, *, sid: str, user_id: str, account_id: str):
    """会话与席位的复查。认不出抛 `Denied`，由中继统一关成 1008。"""

    async def authorize() -> None:
        live = await session.resolve(db, sid)
        if live is None or live.user_id != user_id:
            raise Denied("聊天会话已失效。")
        current = await entry.resolve_seat(db, user_id)   # 没有席位时它自己抛 Denied
        if current.account_id != account_id:
            raise Denied("席位已经换到别的号上。")

    return authorize
