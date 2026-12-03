"""P0: one stdout row per relayed socket, saying which side ended it.

The browser is closed with 1000 either way, so without this the only visible
fact is a reconnect. The upstream's own close code is what tells an idle reclaim
apart from a refusal. Local fake upstream only — never the real one.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import socket
import time
from dataclasses import replace

import pytest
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
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextlib.asynccontextmanager
async def _mirror_app(tmp_path, origin):
    """A full mirror app pointed at one local upstream, with events kept.

    `Reporter.add` is replaced instead of reading its queue: the live reporter
    drains every 0.2s, so a queue read would be a race, not evidence.
    """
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
    events: list[tuple[dict, bool]] = []
    try:
        pool._sync = None
        app = create_app(pool)
        # Static authority is for signing/route tests, never telemetry.
        app.state.event_reporter.settings = replace(settings, control_origin='')
        app.state.event_reporter.add = (
            lambda row, span=False: events.append((row, span)) or True)
        async with _serve(app, port=port) as (_base, port):
            yield port, events
    finally:
        await pool.aclose()


@contextlib.asynccontextmanager
async def _observed_app(tmp_path, handler):
    server = await websockets.serve(handler, "127.0.0.1", 0)
    upstream_port = server.sockets[0].getsockname()[1]
    origin = f"http://127.0.0.1:{upstream_port}"
    try:
        async with _mirror_app(tmp_path, origin) as pair:
            yield pair
    finally:
        server.close()
        await server.wait_closed()


@contextlib.asynccontextmanager
async def _upstream_answering(status):
    """A raw HTTP server that answers every WebSocket upgrade with `status`."""
    accepted: list[bytes] = []

    async def handler(reader, writer):
        try:
            request = await reader.readuntil(b"\r\n\r\n")
            accepted.append(request)
            writer.write(
                f"HTTP/1.1 {status} Too Many Requests\r\n"
                "Content-Length: 0\r\nConnection: close\r\n\r\n".encode())
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}", accepted
    finally:
        server.close()
        await server.wait_closed()


def _close_rows(capsys):
    """The event is stdout-only by decision: read it from captured output."""
    rows = []
    for line in capsys.readouterr().out.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            doc = json.loads(line)
        except ValueError:
            continue
        if doc.get("evt") == "ws.upstream_close":
            rows.append(doc)
    return rows


def _cookie(ends_at: float | None = None) -> str:
    return f"{seats.COOKIE}={pass_for(seats.OWNER, secret=KEY, ends_at=ends_at)}"


async def test_upstream_close_code_is_recorded_without_close_reason(tmp_path, capsys):
    """The browser only ever sees 1000; the log must keep the real 4001."""
    async def closing(websocket):
        await websocket.recv()
        await websocket.close(code=4001, reason="synthetic-secret-close")

    async with _observed_app(tmp_path, closing) as (port, events):
        async with websockets.connect(
                f"ws://127.0.0.1:{port}/p2/ws/user/user-1",
                origin=f"http://127.0.0.1:{port}",
                additional_headers={"Cookie": _cookie()}) as ws:
            await ws.send("trigger-upstream-close")
            # curl_cffi surfaces the close frame's payload once as a binary
            # message before the next recv reports the close; drain to the end.
            with pytest.raises(websockets.ConnectionClosed):
                while True:
                    await asyncio.wait_for(ws.recv(), 2)
        await asyncio.sleep(0.1)

        rows = _close_rows(capsys)
        assert len(rows) == 1
        row = rows[0]
        assert row["ok"] == 0
        assert "ended_by upstream" in row["detail"]
        assert "upstream_close 4001" in row["detail"]
        assert "downstream_close 1000" in row["detail"]
        # The peer's reason is text we do not control; it must never be logged.
        assert "synthetic-secret-close" not in str(row)
        # Decision 2026-11-04: this observation is stdout-only, not audit storage.
        assert not [r for r, _ in events if r.get("event") == "ws.upstream_close"]


async def test_client_close_is_attributed_to_the_client(tmp_path, capsys):
    async def echo(websocket):
        async for message in websocket:
            await websocket.send(message)

    async with _observed_app(tmp_path, echo) as (port, _events):
        async with websockets.connect(
                f"ws://127.0.0.1:{port}/p2/ws/user/user-1",
                origin=f"http://127.0.0.1:{port}",
                additional_headers={"Cookie": _cookie()}) as ws:
            await ws.send("hello")
            assert await ws.recv() == "hello"
        await asyncio.sleep(0.1)

        rows = _close_rows(capsys)
        assert len(rows) == 1
        assert "ended_by client" in rows[0]["detail"]
        assert "client_close 1000" in rows[0]["detail"]


async def test_signed_deadline_is_attributed_to_the_deadline(tmp_path, capsys):
    """Commercial-only control: an expired seat ends the socket without a frame."""
    async def echo(websocket):
        async for message in websocket:
            await websocket.send(message)

    async with _observed_app(tmp_path, echo) as (port, _events):
        deadline = int(time.time()) + 1
        async with websockets.connect(
                f"ws://127.0.0.1:{port}/p2/ws/user/user-1",
                origin=f"http://127.0.0.1:{port}",
                additional_headers={"Cookie": _cookie(deadline)}) as ws:
            with pytest.raises(Exception):
                await asyncio.wait_for(ws.recv(), 4)
        await asyncio.sleep(0.1)

        rows = _close_rows(capsys)
        assert len(rows) == 1
        assert "ended_by deadline" in rows[0]["detail"]


async def test_upstream_429_on_handshake_is_tried_once(tmp_path):
    """A refused upgrade must not become a retry loop against a rate limiter."""
    async with _upstream_answering(429) as (origin, accepted):
        async with _mirror_app(tmp_path, origin) as (port, _events):
            with pytest.raises((websockets.InvalidStatus,
                                websockets.ConnectionClosed)):
                async with websockets.connect(
                        f"ws://127.0.0.1:{port}/p2/ws/user/user-1",
                        origin=f"http://127.0.0.1:{port}",
                        additional_headers={"Cookie": _cookie()}) as ws:
                    await asyncio.wait_for(ws.recv(), 2)
            await asyncio.sleep(0.3)
    upgrades = [request for request in accepted
                if b"upgrade: websocket" in request.lower()]
    assert len(upgrades) == 1, "upstream refusal was retried"


async def test_client_reconnects_and_reads_again_after_upstream_close(tmp_path, capsys):
    """Necessary recovery still works: a new socket is a new, working relay."""
    seen: list[int] = []

    async def flaky(websocket):
        seen.append(1)
        if len(seen) == 1:
            await websocket.recv()
            await websocket.close(code=1001)
        else:
            async for message in websocket:
                await websocket.send(message)

    url = None
    async with _observed_app(tmp_path, flaky) as (port, _events):
        url = f"ws://127.0.0.1:{port}/p2/ws/user/user-1"
        headers = {"Cookie": _cookie()}
        async with websockets.connect(url, origin=f"http://127.0.0.1:{port}",
                                      additional_headers=headers) as ws:
            await ws.send("drop-me")
            with pytest.raises(websockets.ConnectionClosed):
                while True:
                    await asyncio.wait_for(ws.recv(), 2)
        async with websockets.connect(url, origin=f"http://127.0.0.1:{port}",
                                      additional_headers=headers) as ws:
            await ws.send("after-reconnect")
            assert await ws.recv() == "after-reconnect"
        await asyncio.sleep(0.1)

    rows = _close_rows(capsys)
    assert len(rows) == 2
    assert "ended_by upstream" in rows[0]["detail"]
    assert "upstream_close 1001" in rows[0]["detail"]
    assert rows[0]["ok"] == 1
    assert "ended_by client" in rows[1]["detail"]
