"""Actual sender/receiver envelopes with synthetic storage and transport faults."""

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import curl_cffi.requests

from mirror.observability import Reporter, Context, CURRENT, emit
from mirror.logbuffer import Buffer


def settings(tmp_path):
    return SimpleNamespace(
        control_key="synthetic",
        control_origin="http://fixture",
        state_dir=str(tmp_path),
    )


def test_literal_mirror_events_have_receiver_contract():
    import ast
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "control"))
    from mirror_control.logging import Event

    for path in (Path(__file__).resolve().parents[1] / "mirror").glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "emit" and len(node.args) >= 2
                    and all(isinstance(n, ast.Constant) and isinstance(n.value, str)
                            for n in node.args[:2])):
                continue
            category, name = (n.value for n in node.args[:2])
            if category == "boundary":
                category, name = "ingress", "http.response"
            Event("mirror", category, name)


def test_buffer_restart_limit_and_permissions(tmp_path):
    queue = Buffer(tmp_path / "queue", limit=1)
    queue.append(({"event": "send.complete"}, False))
    assert queue.path.stat().st_mode & 0o777 == 0o600
    with pytest.raises(BufferError):
        queue.append(({"event": "send.complete"}, False))
    restored = Buffer(queue.path)
    assert queue.batch() == restored.batch()
    restored.ack([queue.batch()[0][0]])
    assert len(queue) == 0


async def test_real_envelope_receiver_dedupe_restart_and_redaction(
    tmp_path, monkeypatch
):
    # Import the sibling receiver from this checkout, never the main workspace.
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "control"))
    from mirror_control.db import Db
    from mirror_control.observability.storage import store_for
    from mirror_control.observability import internal_router
    from fastapi import FastAPI
    import httpx

    db = Db(tmp_path / "business.db")
    db.migrate()
    writer = store_for(db)
    app = FastAPI()
    app.include_router(internal_router(lambda: db, "synthetic", lambda: writer))
    sender = Reporter(settings(tmp_path))
    token = CURRENT.set(Context(sink=sender))
    try:
        emit(
            "boundary",
            "client.complete",
            status=403,
            ok=False,
            error="authorization",
            detail="Bearer synthetic",
        )
        emit("send", "send.complete", status=200)
        emit("response", "response.decode_failed", status=200, ok=False,
             error="decode", detail="response plan decode")
        emit("transport", "transport.open_timing", status=200, ms=2100)
        emit("transport", "transport.pool_holder", status=200)
        emit("ws", "ws.close", status=101, detail="close 1000")
        for local in ('policy', 'seat', 'capacity', 'origin', 'decode', 'request'):
            emit('boundary', 'client.complete', status=403, ok=False,
                 error=local, detail=f'phase {local}; reason fixture_refused')
    finally:
        CURRENT.reset(token)
    ids = [i for i, _, _ in sender.queue.batch()]
    lost = True
    accepted = []

    class Session:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, **kwargs):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app), base_url="http://fixture"
            ) as client:
                response = await client.post("/internal/log", **kwargs)
            assert response.status_code == 200, response.text
            accepted.append(response.json()["accepted"])
            if lost:
                raise OSError("synthetic acknowledgement loss")
            return response

    async def no_delay(_):
        pass

    monkeypatch.setattr(curl_cffi.requests, "AsyncSession", Session)
    monkeypatch.setattr(asyncio, "sleep", no_delay)
    await sender.flush()
    assert len(sender.queue) == len(ids)
    writer.flush()
    before = writer.db.read_now(
        lambda c: c.execute("SELECT count(*) FROM log_events").fetchone()[0]
    )
    replacement = Reporter(settings(tmp_path))
    assert [i for i, _, _ in replacement.queue.batch()] == ids
    lost = False
    await replacement.flush()
    assert not replacement.queue
    writer.flush()
    rows = writer.db.read_now(
        lambda c: [dict(r) for r in c.execute("SELECT * FROM log_events")]
    )
    assert len(rows) == before
    assert "Bearer synthetic" not in json.dumps(rows)
    assert any(r["event"] == "send.complete" for r in rows)
    assert any(r["event"] == "response.decode_failed" and r["ok"] == 0 for r in rows)
    assert any(r["event"] == "transport.open_timing" for r in rows)
    assert any(r["event"] == "transport.pool_holder" for r in rows)
    assert any(r["event"] == "security.secret_leak_blocked" for r in rows)
    assert {r['error_class'] for r in rows if 'reason fixture_refused' in r['detail']} == {
        'policy', 'seat', 'capacity', 'origin', 'decode', 'request'}
    assert len(accepted) == 5
    assert (
        db.read_now(
            lambda c: c.execute("SELECT count(*) FROM log_events").fetchone()[0]
        )
        == 0
    )
    db.close()
