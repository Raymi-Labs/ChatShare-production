"""P1: keep the relayed upstream realtime socket from being reclaimed idle.

Measured 2026-11-04: the path reclaims an unpinged upstream socket at ~62s, the
browser reconnects with `recovered=false`, and the native UI re-reads the whole
conversation. These tests use a local fake upstream only — never the real one.
"""
from __future__ import annotations

import asyncio
import contextlib

import websockets
from websockets.frames import PONG

from mirror.config import Settings, _ws_keepalive_seconds
from mirror.upstream import Gate


def test_keepalive_setting_parsing_is_bounded_and_typo_safe():
    assert _ws_keepalive_seconds(None) == 20.0
    assert _ws_keepalive_seconds("") == 20.0
    assert _ws_keepalive_seconds("0") == 0.0
    assert _ws_keepalive_seconds("-3") == 0.0
    assert _ws_keepalive_seconds("7.5") == 7.5
    assert _ws_keepalive_seconds("not-a-number") == 20.0
    assert _ws_keepalive_seconds("999") == 300.0


class _Remote:
    """Only what `_ws_keepalive` touches."""

    def __init__(self, fail: bool = False):
        self.pings: list[bytes] = []
        self.fail = fail

    async def ping(self, payload):
        self.pings.append(payload)
        if self.fail:
            raise RuntimeError("synthetic send failure")


async def test_keepalive_pings_periodically_and_stops_on_cancel():
    remote = _Remote()
    task = asyncio.create_task(Gate._ws_keepalive(remote, 0.01))
    for _ in range(100):
        if len(remote.pings) >= 3:
            break
        await asyncio.sleep(0.01)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert len(remote.pings) >= 3
    assert all(payload == b"" for payload in remote.pings)


async def test_keepalive_send_failure_is_bounded():
    remote = _Remote(fail=True)
    await asyncio.wait_for(Gate._ws_keepalive(remote, 0.01), 0.5)
    assert len(remote.pings) == 1


@contextlib.asynccontextmanager
async def _pong_demanding_upstream(state, idle=0.4):
    """Closes when no protocol-level PONG arrives within `idle` seconds."""
    async def handler(websocket):
        protocol = websocket.protocol
        original = protocol.send_frame

        def counting(frame):
            if frame.opcode == PONG:
                state["pongs"] += 1
            return original(frame)

        protocol.send_frame = counting
        last = 0
        try:
            while True:
                await asyncio.sleep(idle)
                if state["pongs"] == last:
                    state["closed"] = True
                    await websocket.close(code=1001)
                    return
                last = state["pongs"]
        except asyncio.CancelledError:
            raise

    server = await websockets.serve(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield f"ws://127.0.0.1:{port}/"
    finally:
        server.close()
        await server.wait_closed()


def _keepalive_tasks():
    return [task for task in asyncio.all_tasks()
            if "_ws_keepalive" in getattr(task.get_coro(), "__qualname__", "")]


async def test_real_ping_keeps_an_idle_upstream_socket_open():
    state = {"pongs": 0, "closed": False}
    origin = "http://127.0.0.1:1"
    async with _pong_demanding_upstream(state) as url:
        gate = Gate(Settings(upstream_origin=origin, proxy=None, cookies={},
                             user_agent="synthetic-test", originator="",
                             ws_keepalive_seconds=0.1))
        try:
            async with gate.ws_connect(url, {}):
                await asyncio.sleep(1.0)
            assert not state["closed"], "idle upstream reclaimed a kept-alive socket"
            assert state["pongs"] >= 3, "no protocol-level pong reached the upstream"
        finally:
            await gate.aclose()
    assert gate._leases == 0


async def test_disabled_keepalive_leaves_the_socket_to_idle_reclaim():
    state = {"pongs": 0, "closed": False}
    origin = "http://127.0.0.1:1"
    async with _pong_demanding_upstream(state, idle=0.3) as url:
        gate = Gate(Settings(upstream_origin=origin, proxy=None, cookies={},
                             user_agent="synthetic-test", originator="",
                             ws_keepalive_seconds=0))
        try:
            async with gate.ws_connect(url, {}):
                await asyncio.sleep(0.8)
            assert state["closed"], "disabled keepalive still pinged upstream"
            assert state["pongs"] == 0
        finally:
            await gate.aclose()


async def test_keepalive_task_is_gone_after_context_exit():
    state = {"pongs": 0, "closed": False}
    origin = "http://127.0.0.1:1"
    async with _pong_demanding_upstream(state) as url:
        gate = Gate(Settings(upstream_origin=origin, proxy=None, cookies={},
                             user_agent="synthetic-test", originator="",
                             ws_keepalive_seconds=0.05))
        try:
            async with gate.ws_connect(url, {}):
                await asyncio.sleep(0.02)
                assert _keepalive_tasks(), "keepalive did not start"
            await asyncio.sleep(0.02)
            assert not _keepalive_tasks(), "keepalive outlived its connection"
        finally:
            await gate.aclose()
