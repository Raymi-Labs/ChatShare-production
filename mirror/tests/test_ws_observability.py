"""Exercise the real ASGI boundary; close codes are not HTTP status codes."""
from types import SimpleNamespace

import pytest
from mirror.observability import Middleware, Reporter


@pytest.mark.parametrize("accepted,code,ok,event", [
    (True, 1000, True, "ws.close"),
    (True, 1001, True, "ws.close"),
    (True, 1006, False, "ws.close"),
    (False, 1008, False, "ws.refuse"),
])
async def test_close_boundary(accepted, code, ok, event):
    sink = Reporter(SimpleNamespace(control_key="", control_origin=""))
    async def app(scope, receive, send):
        if accepted:
            await send({"type": "websocket.accept"})
        await send({"type": "websocket.close", "code": code})
    async def send(message):
        pass
    async def receive():
        return {"type": "websocket.connect"}
    await Middleware(app, sink)({"type": "websocket", "headers": [], "path": "/ws"}, receive, send)
    rows = [r for r, span in sink.queue if not span]
    row = rows[-1]
    assert row["event"] == event
    assert row["category"] == "ws"
    assert row["ok"] == int(ok)
    assert row["status"] == (101 if accepted else 403)
    assert f"close {code}" in row["detail"]


async def test_client_disconnect_is_observed():
    sink = Reporter(SimpleNamespace(control_key="", control_origin=""))
    async def app(scope, receive, send):
        await send({"type": "websocket.accept"})
        await receive()
    async def send(message):
        pass
    async def receive():
        return {"type": "websocket.disconnect", "code": 1006}
    await Middleware(app, sink)({"type": "websocket", "headers": [], "path": "/ws"}, receive, send)
    rows = [r for r, span in sink.queue if not span]
    assert rows[-1]["ok"] == 0
    assert "close 1006" in rows[-1]["detail"]


async def test_http_denial_counts_once_and_keeps_reason():
    from mirror.observability import decision
    sink = Reporter(SimpleNamespace(control_key="", control_origin=""))
    async def app(scope, receive, send):
        decision('seat', 'expired', 403)
        await send({'type': 'http.response.start', 'status': 403, 'headers': []})
        await send({'type': 'http.response.body', 'body': b''})
    async def send(message):
        pass
    await Middleware(app, sink)({'type': 'http', 'headers': [], 'path': '/', 'method': 'GET'}, None, send)
    rows = [r for r, span in sink.queue if not span]
    assert len(rows) == 1
    assert rows[0]['ok'] == 0
    assert rows[0]['error_class'] == 'seat'
    assert 'reason expired' in rows[0]['detail']


@pytest.mark.parametrize('stage,status,expected', [
    ('policy', 403, 'policy'), ('seat', 401, 'seat'),
    ('capacity', 429, 'capacity'), ('upstream', 401, 'auth_session'),
])
async def test_local_denial_is_not_misdiagnosed_as_upstream_login_failure(stage, status, expected):
    from mirror.observability import decision
    sink = Reporter(SimpleNamespace(control_key='', control_origin=''))
    async def app(scope, receive, send):
        decision(stage, 'fixture_reason', status)
        await send({'type': 'http.response.start', 'status': status, 'headers': []})
        await send({'type': 'http.response.body', 'body': b''})
    async def send(message): pass
    await Middleware(app, sink)({'type': 'http', 'headers': [], 'path': '/', 'method': 'GET'}, None, send)
    rows = [r for r, span in sink.queue if not span]
    assert len(rows) == 1
    assert rows[0]['error_class'] == expected


async def test_terminal_boundary_records_elapsed_time():
    import asyncio
    sink = Reporter(SimpleNamespace(control_key='', control_origin=''))
    async def app(scope, receive, send):
        await asyncio.sleep(0.02)
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await send({'type': 'http.response.body', 'body': b''})
    async def send(message): pass
    await Middleware(app, sink)({'type': 'http', 'headers': [], 'path': '/', 'method': 'GET'}, None, send)
    rows = [r for r, span in sink.queue if not span]
    assert len(rows) == 1
    assert rows[0]['duration_ms'] >= 10


def test_instrumented_send_does_not_duplicate_legacy_outcome():
    from unittest.mock import Mock

    from mirror.observability import CURRENT, Context
    from mirror.pool import Pool
    pool = SimpleNamespace(_sync=Mock())
    token = CURRENT.set(Context(sink=Mock()))
    try:
        Pool.outcome(pool, 'fixture', 'seat', True)
        pool._sync.outcome.assert_not_called()
    finally:
        CURRENT.reset(token)
    Pool.outcome(pool, 'fixture', 'seat', True)
    pool._sync.outcome.assert_called_once()
