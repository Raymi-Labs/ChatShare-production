"""WebSocket 转发：p2/ws 现在每几秒吃一个 403，UI 的状态通道是断的。

这一层必须和 HTTP 走同一个号：同一个 cookie、同一个 UA、同一条出口。测试用
一个本地的 WS 回显服务当上游。
"""
from __future__ import annotations

import socket
from dataclasses import replace

import pytest
import pytest_asyncio
import websockets
from mirror.accounts import Account, StaticAccounts
from mirror.app import create_app
from mirror.config import Settings
from mirror.identity import Client
from mirror.pool import Pool

from mirror import seats
from tests.conftest import ACCOUNT, _serve, pass_for
from tests.fake_upstream import OUR_COOKIE

KEY = "test-key"


def _free_port() -> int:
    """Pick the port up front: `public_origin` has to name the exact origin the
    client will send, and production always configures it (the compose file
    requires MIRROR_PUBLIC_ORIGIN)."""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@pytest_asyncio.fixture
async def ws_app(tmp_path):
    seen: list[dict] = []

    async def echo(websocket):
        seen.append(dict(websocket.request.headers))
        async for message in websocket:
            await websocket.send(message)

    server = await websockets.serve(echo, "127.0.0.1", 0)
    upstream_port = server.sockets[0].getsockname()[1]
    origin = f"http://127.0.0.1:{upstream_port}"
    port = _free_port()
    settings = Settings(
        upstream_origin=origin, proxy=None, cookies={},
        user_agent="template-UA", originator="chatgpt.com", access_token="",
        plan_type="plus", sandbox_origin=origin, state_dir=str(tmp_path),
        control_origin="http://carpool.invalid", control_key=KEY,
        public_origin=f"http://127.0.0.1:{port}")
    account = Account(
        account_id=ACCOUNT, plan="plus",
        cookies={"__Secure-next-auth.session-token": OUR_COOKIE,
                 "oai-did": "jar-device"},
        user_agent="Account-UA", originator="chatgpt.com", access_token="",
        seats=3,
        client=Client(user_agent="Profile-UA", locale="zh-CN",
                      timezone="Asia/Tokyo", device_id="device-1"))
    pool = Pool(settings, StaticAccounts([account]))
    try:
        pool._sync = None  # Static transport fixture: no business authority.
        app = create_app(pool)
        # Static authority is only for signing/route tests, never telemetry.
        app.state.event_reporter.settings = replace(settings, control_origin='')
        async with _serve(app, port=port) as (_base, port):
            yield port, seen
    finally:
        await pool.aclose()
        server.close()
        await server.wait_closed()


async def test_ws_带席位票据就能双向转发(ws_app):
    port, seen = ws_app
    cookie = f"{seats.COOKIE}={pass_for(seats.OWNER, secret=KEY)}"
    async with websockets.connect(
            f"ws://127.0.0.1:{port}/p2/ws/user/user-1?verify=abc",
            origin=f"http://127.0.0.1:{port}",
            additional_headers={"Cookie": cookie}) as ws:
        await ws.send("hello")
        assert await ws.recv() == "hello"
    assert seen, "上游没收到连接"
    headers = {k.lower(): v for k, v in seen[-1].items()}
    assert headers["user-agent"] == "Profile-UA"
    assert headers["oai-device-id"] == "device-1"
    assert "oai-did=device-1" in headers["cookie"]
    assert headers["oai-language"] == "zh-CN"


async def test_ws_分片前缀变了也照样转发(ws_app):
    """`p2/ws` 只是当时那一次见到的编号；上游换成 `p13/ws` 之后，写死前缀
    会把整条实时通道拒掉，页面的发送随之显示 "Failed to fetch"。
    """
    port, seen = ws_app
    cookie = f"{seats.COOKIE}={pass_for(seats.OWNER, secret=KEY)}"
    async with websockets.connect(
            f"ws://127.0.0.1:{port}/p13/ws/user/user-1?verify=abc",
            origin=f"http://127.0.0.1:{port}",
            additional_headers={"Cookie": cookie}) as ws:
        await ws.send("hello")
        assert await ws.recv() == "hello"
    assert seen, "上游没收到连接"


async def test_live_socket_closes_at_signed_deadline_and_reconnect_is_denied(ws_app):
    """An idle real socket must expire without waiting for another frame."""
    import asyncio
    import time
    port, seen = ws_app
    deadline = int(time.time()) + 2
    value = pass_for(seats.OWNER, secret=KEY, ends_at=deadline)
    headers = {"Cookie": f"{seats.COOKIE}={value}"}
    uri = f"ws://127.0.0.1:{port}/p2/ws/user/user-1"
    async with websockets.connect(uri, origin=f"http://127.0.0.1:{port}",
                                  additional_headers=headers) as ws:
        await ws.send("before-expiry")
        assert await ws.recv() == "before-expiry"
        with pytest.raises(websockets.ConnectionClosedOK):
            await asyncio.wait_for(ws.recv(), 3)
        assert time.time() >= deadline
    count = len(seen)
    with pytest.raises(websockets.InvalidStatus):
        async with websockets.connect(uri, origin=f"http://127.0.0.1:{port}",
                                      additional_headers=headers):
            pytest.fail("expired socket reconnected")
    assert len(seen) == count


@pytest_asyncio.fixture
async def ws_push_app(tmp_path):
    """上游按 `emit <json>` 主动推帧，用来测下游过滤。"""
    async def pushy(websocket):
        async for message in websocket:
            if isinstance(message, str) and message.startswith("emit "):
                await websocket.send(message[5:])
            else:
                await websocket.send(message)

    server = await websockets.serve(pushy, "127.0.0.1", 0)
    port_up = server.sockets[0].getsockname()[1]
    origin = f"http://127.0.0.1:{port_up}"
    port = _free_port()
    settings = Settings(
        upstream_origin=origin, proxy=None, cookies={},
        user_agent="template-UA", originator="chatgpt.com", access_token="",
        plan_type="plus", sandbox_origin=origin, state_dir=str(tmp_path),
        control_origin="http://carpool.invalid", control_key=KEY,
        public_origin=f"http://127.0.0.1:{port}")
    account = Account(
        account_id=ACCOUNT, plan="plus",
        cookies={"__Secure-next-auth.session-token": OUR_COOKIE,
                 "oai-did": "jar-device"},
        user_agent="Account-UA", originator="chatgpt.com", access_token="",
        seats=3)
    pool = Pool(settings, StaticAccounts([account]))
    try:
        pool._sync = None
        app = create_app(pool)
        app.state.event_reporter.settings = replace(settings, control_origin='')
        async with _serve(app, port=port) as (base, port):
            yield port, pool
    finally:
        await pool.aclose()
        server.close()
        await server.wait_closed()


async def test_乘客只收到自己会话的帧_别的席位与无归属的都丢掉(ws_push_app):
    """账号级 pubsub 打开给乘客，但下游按会话归属过滤。

    实测 2026-10-18：研究组件点开时唯一动作是连这条通道，被拒即显示
    「无法打开 应用」。所以通道要开；泄漏风险用「只转发点名本席位会话的帧，
    以及本连接自己订阅的 topic 的应答」来关掉。
    """
    import asyncio
    port, pool = ws_push_app
    book = pool.ledger(ACCOUNT)
    assert book.scoped("seat-2", "").claim("conv-mine", "seat-2")
    cookie = f"{seats.COOKIE}={pass_for('seat-2', secret=KEY)}"
    async with websockets.connect(
            f"ws://127.0.0.1:{port}/p2/ws/user/user-1",
            origin=f"http://127.0.0.1:{port}",
            additional_headers={"Cookie": cookie}) as ws:
        mine = '{"type":"x","payload":{"conversation_id":"conv-mine"}}'
        await ws.send("emit " + mine)
        assert await asyncio.wait_for(ws.recv(), 2) == mine
        # 别人的会话：丢掉。
        await ws.send('emit {"type":"x","payload":{"conversation_id":"conv-other"}}')
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(ws.recv(), 0.6)
        # 没有会话可归属、topic 也不是本连接订阅过的：丢掉。
        await ws.send('emit {"type":"notice","topic_id":"t2"}')
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(ws.recv(), 0.6)
        # 自己订阅过的 topic 的应答：放行。
        command = '{"id":1,"command":{"type":"subscribe","topic_id":"t1"}}'
        await ws.send(command)
        assert await asyncio.wait_for(ws.recv(), 2) == command


async def test_批量帧按项过滤_只留下本席位的事件(ws_push_app):
    """实测 2026-10-18：客户端收到的下游帧是数组（批量）。整帧丢弃会把
    同一批里属于本席位的事件一起丢掉，所以按项过滤。"""
    import asyncio
    import json
    port, pool = ws_push_app
    book = pool.ledger(ACCOUNT)
    assert book.scoped("seat-2", "").claim("conv-mine", "seat-2")
    cookie = f"{seats.COOKIE}={pass_for('seat-2', secret=KEY)}"
    batch = [
        {"type": "x", "payload": {"conversation_id": "conv-mine"}},
        {"type": "x", "payload": {"conversation_id": "conv-other"}},
    ]
    async with websockets.connect(
            f"ws://127.0.0.1:{port}/p2/ws/user/user-1",
            origin=f"http://127.0.0.1:{port}",
            additional_headers={"Cookie": cookie}) as ws:
        await ws.send("emit " + json.dumps(batch))
        got = json.loads(await asyncio.wait_for(ws.recv(), 2))
    assert got == [batch[0]]


async def test_研究控制socket的订阅应答放行_他人会话与未订阅topic丢弃(ws_push_app):
    """深度研究组件 `subscribe` 成功后拿到的 websocket_url 指回这条通道。

    实测帧形（2026-09-17）：客户端先发一批
    `{id, command:{type:"connect"}}` + `{id, command:{type:"subscribe",topic_id}}`，
    下游是数组，里面既有本连接命令的应答，也有事件。应答没有会话可归属，
    只能靠本连接自己的命令号放行；事件按 conversation_id 归属或本连接订阅过的
    topic 放行；别人的会话、没订阅过的 topic 一律丢弃。
    """
    import asyncio
    import json
    port, pool = ws_push_app
    book = pool.ledger(ACCOUNT)
    assert book.scoped("seat-2", "").claim("conv-mine", "seat-2")
    cookie = f"{seats.COOKIE}={pass_for('seat-2', secret=KEY)}"
    async with websockets.connect(
            f"ws://127.0.0.1:{port}/p3/ws/user/user-1",
            origin=f"http://127.0.0.1:{port}",
            additional_headers={"Cookie": cookie}) as ws:
        await ws.send(json.dumps([
            {"id": 1, "command": {"type": "connect"}},
            {"id": 2, "command": {"type": "subscribe", "topic_id": "topic-mine"}},
        ]))
        # 回显服务器把命令原样送回；connect 无归属被丢，subscribe 命中自己
        # 刚订阅的 topic，是这条连接自己的命令，放行。
        assert json.loads(await asyncio.wait_for(ws.recv(), 2)) == [
            {"id": 2, "command": {"type": "subscribe", "topic_id": "topic-mine"}}]
        reply = {"id": 2, "type": "reply",
                 "reply": {"topic_id": "topic-mine", "recovered": False}}
        mine = {"type": "event", "payload": {"conversation_id": "conv-mine"}}
        foreign = {"type": "event", "payload": {"conversation_id": "conv-other"}}
        unsubscribed = {"type": "event", "topic_id": "topic-other"}
        await ws.send("emit " + json.dumps([reply, mine, foreign, unsubscribed]))
        got = json.loads(await asyncio.wait_for(ws.recv(), 2))
    assert got == [reply, mine]


async def test_自己命令的应答放行_别的命令号仍然丢(ws_push_app):
    """应答形状实测是 `{id, reply, type}`，没有会话也没有 topic；它的 id 是
    本连接自己发过的命令号，所以放行。别的 id 不认。"""
    import asyncio
    import json
    port, _ = ws_push_app
    cookie = f"{seats.COOKIE}={pass_for('seat-2', secret=KEY)}"
    async with websockets.connect(
            f"ws://127.0.0.1:{port}/p2/ws/user/user-1",
            origin=f"http://127.0.0.1:{port}",
            additional_headers={"Cookie": cookie}) as ws:
        await ws.send(json.dumps({"id": 7, "command": {"type": "connect"}}))
        ack = [{"id": 7, "reply": {"ok": True}, "type": "reply"}]
        await ws.send("emit " + json.dumps(ack))
        assert json.loads(await asyncio.wait_for(ws.recv(), 2)) == ack
        await ws.send('emit [{"id": 99, "reply": {"ok": true}, "type": "reply"}]')
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(ws.recv(), 0.6)


async def test_owner_的帧不过滤(ws_push_app):
    """老号（owner）行为不变：账号级通道全量放行。"""
    import asyncio
    port, _ = ws_push_app
    cookie = f"{seats.COOKIE}={pass_for(seats.OWNER, secret=KEY)}"
    async with websockets.connect(
            f"ws://127.0.0.1:{port}/p2/ws/user/user-1",
            origin=f"http://127.0.0.1:{port}",
            additional_headers={"Cookie": cookie}) as ws:
        frame = '{"type":"x","payload":{"conversation_id":"conv-anyone"}}'
        await ws.send("emit " + frame)
        assert await asyncio.wait_for(ws.recv(), 2) == frame


async def test_没有席位票据就拒绝(ws_app):
    port, seen = ws_app
    with pytest.raises(websockets.InvalidStatus):
        async with websockets.connect(
                f"ws://127.0.0.1:{port}/p2/ws/user/user-1"):
            pass
    assert not seen


async def test_别的路径不转发(ws_app):
    port, seen = ws_app
    cookie = f"{seats.COOKIE}={pass_for(seats.OWNER, secret=KEY)}"
    for path in ("/backend-api/not-ws", "/pp/ws/user/user-1",
                 "/p13/wsx/user/user-1"):
        with pytest.raises(websockets.InvalidStatus):
            async with websockets.connect(
                    f"ws://127.0.0.1:{port}{path}",
                    additional_headers={"Cookie": cookie}):
                pass
    assert not seen


async def test_account_ws_response_cannot_echo_credentials(ws_app):
    port,_=ws_app
    cookie=f'{seats.COOKIE}={pass_for(seats.OWNER,secret=KEY)}'
    async with websockets.connect(f'ws://127.0.0.1:{port}/p2/ws/user/user-1',
                                  origin=f'http://127.0.0.1:{port}',
                                  additional_headers={'Cookie':cookie}) as ws:
        await ws.send('{"sessionToken":"synthetic-secret"}')
        assert 'synthetic-secret' not in await ws.recv()


async def test_owner_ws_succeeds_only_from_the_public_origin(ws_app):
    """The owner's realtime channel is the one cross-origin surface that is
    accepted, and only from the origin the browser is actually on. A matching
    Origin reaches upstream; a different one is closed before any connection."""
    port, seen = ws_app
    cookie = f"{seats.COOKIE}={pass_for(seats.OWNER, secret=KEY)}"
    async with websockets.connect(
            f"ws://127.0.0.1:{port}/p2/ws/user/user-1",
            origin=f"http://127.0.0.1:{port}",
            additional_headers={"Cookie": cookie}) as ws:
        await ws.send("owner")
        assert await ws.recv() == "owner"
    assert seen
    before = len(seen)
    with pytest.raises(websockets.InvalidStatus):
        async with websockets.connect(
                f"ws://127.0.0.1:{port}/p2/ws/user/user-1",
                origin="https://elsewhere.test",
                additional_headers={"Cookie": cookie}):
            pass
    assert len(seen) == before
