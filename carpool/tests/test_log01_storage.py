"""LOG-01 integration and fault evidence; all data is synthetic."""

import json
import sqlite3
import subprocess
import sys
import time
from dataclasses import asdict

import httpx
import pytest
from fastapi import FastAPI

from carpool.logging import Event, write_on
from carpool.observability import internal_router, TraceMiddleware
from carpool.observability.storage import DurableWriter, LogDb, store_for
from carpool.observability.rollup import execute
from carpool.console import logs
from tests.test_web import client as _web_client_fixture

client = _web_client_fixture


def count(db, table="log_events"):
    return db.read_now(
        lambda c: c.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
    )


def test_restart_write_failure_and_lost_ack(db, monkeypatch):
    writer = store_for(db)
    row = Event("worker", "ingress", "http.response", request_id="restart")
    assert writer.accept([row], identities=["worker:stable"])
    original = writer.db.write_now
    monkeypatch.setattr(
        writer.db,
        "write_now",
        lambda fn: (_ for _ in ()).throw(sqlite3.OperationalError("synthetic full")),
    )
    with pytest.raises(sqlite3.OperationalError):
        writer.flush()
    assert writer.status()["backlog"] == 1
    monkeypatch.setattr(writer.db, "write_now", original)
    replacement = DurableWriter(writer.db)
    replacement.flush()
    assert count(writer.db) == 1
    # Receiver has committed but sender lost the acknowledgement and retries
    # in a differently sized envelope. Individual identity still deduplicates.
    assert replacement.accept([row, row], identities=["worker:stable", "worker:new"])
    replacement.flush()
    assert count(writer.db) == 2
    assert replacement.status()["backlog"] == 0
    assert count(db) == 0


def test_commit_then_local_ack_failure(db, monkeypatch):
    writer = store_for(db)
    assert writer.submit(Event("site", "ingress", "http.request"))
    original = writer.spool.write_now
    monkeypatch.setattr(
        writer.spool,
        "write_now",
        lambda fn: (_ for _ in ()).throw(OSError("ack failed")),
    )
    with pytest.raises(OSError):
        writer.flush()
    assert count(writer.db) == 1
    monkeypatch.setattr(writer.spool, "write_now", original)
    DurableWriter(writer.db).flush()
    assert count(writer.db) == 1


def test_abrupt_process_exit_retains_acknowledged_buffer(tmp_path):
    path = tmp_path / "crash.telemetry"
    code = """
import os, sys
from carpool.observability.storage import LogDb, DurableWriter
from carpool.logging import Event
db = LogDb(sys.argv[1])
db.initialize()
assert DurableWriter(db).submit(Event('worker', 'ingress', 'http.response'))
os._exit(0)
"""
    subprocess.run([sys.executable, "-c", code, str(path)], check=True, timeout=10)
    db = LogDb(path)
    writer = DurableWriter(db)
    assert writer.status()["backlog"] == 1
    writer.flush()
    assert count(db) == 1


def test_mid_transaction_failure_rolls_back_receipt_and_bucket(db, monkeypatch):
    writer = store_for(db)
    assert writer.submit(Event("worker", "ingress", "http.response"))
    original = writer.db.write_now

    def fail_after_insert(operation):
        def wrapped(c):
            operation(c)
            raise RuntimeError("synthetic failure before commit")

        return original(wrapped)

    monkeypatch.setattr(writer.db, "write_now", fail_after_insert)
    with pytest.raises(RuntimeError):
        writer.flush()
    assert (
        count(writer.db)
        == count(writer.db, "receipts")
        == count(writer.db, "log_rollup_1h")
        == 0
    )
    monkeypatch.setattr(writer.db, "write_now", original)
    writer.flush()
    assert count(writer.db) == count(writer.db, "receipts") == 1


def test_bounded_capacity_and_no_early_deletion(db, monkeypatch, tmp_path):
    writer = store_for(db)
    writer.limit = 1
    assert writer.submit(Event("site", "ingress", "http.request"))
    assert not writer.submit(Event("site", "ingress", "http.request"))
    writer.flush()
    before = count(writer.db)
    rotated = tmp_path / "rotated.jsonl"
    rotated.write_bytes(b"x" * 4096)
    monkeypatch.setenv("LOG_ACCOUNT_PATHS", str(rotated))
    status = writer.status()
    assert (
        status["bytes"]
        >= 4096 + writer.db.path.stat().st_size + writer.spool.path.stat().st_size
    )
    monkeypatch.setenv("LOG_BUDGET_BYTES", str(status["bytes"] + 1))
    assert writer.status()["capacity"] == "critical"
    assert not writer.submit(Event("site", "ingress", "http.request"))
    assert writer.status()["rejected"] == 2
    assert count(writer.db) == before


def test_export_rollback_and_single_cursor_space(db):
    writer = store_for(db)
    with pytest.raises(RuntimeError):

        def rollback(c):
            write_on(c, [Event("site", "admin", "admin.action", detail="rolled-back")])
            # Query adapters cannot export uncommitted rows.
            logs.events_on(c, {"view": "all", "since": "1"}, int(time.time()))
            raise RuntimeError("rollback")

        db.write_now(rollback)
    db.write_now(
        lambda c: write_on(
            c, [Event("site", "admin", "admin.action", detail="committed")]
        )
    )
    assert writer.submit(Event("site", "ingress", "http.response", detail="telemetry"))
    q = {"view": "all", "since": "1"}
    rows = db.read_now(lambda c: logs.events_on(c, q, int(time.time()), 1))
    assert len(rows) == 1
    earlier = db.read_now(
        lambda c: logs.events_on(
            c, {**q, "before": str(rows[0]["id"])}, int(time.time())
        )
    )
    all_rows = earlier + rows
    assert {r["detail"] for r in all_rows} == {"committed", "telemetry"}
    assert len({r["id"] for r in all_rows}) == 2
    cursor = max(r["id"] for r in all_rows)
    db.write_now(
        lambda c: write_on(
            c, [Event("site", "security", "security.deny", detail="later")]
        )
    )
    tail = db.read_now(
        lambda c: logs.events_on(
            c, {**q, "after": str(cursor)}, int(time.time()), ascending=True
        )
    )
    assert [r["detail"] for r in tail] == ["later"]
    assert count(db) == 2
    assert count(writer.db) == 3


async def test_ingest_isolation_legacy_privacy_auth_and_no_recursion(db):
    writer = store_for(db)
    app = FastAPI()
    app.include_router(internal_router(lambda: db, "synthetic", lambda: writer))
    app.add_middleware(TraceMiddleware, writer=writer, key="synthetic")
    headers = {"x-carpool-key": "synthetic"}
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://fixture"
    ) as client:
        assert (await client.post("/internal/log", json={})).status_code == 403
        assert (
            await client.post(
                "/internal/log", json={"detail": "Bearer synthetic"}, headers=headers
            )
        ).status_code == 200
        payload = {
            "events": [asdict(Event("mirror", "send", "send.complete"))],
            "event_ids": ["a" * 32],
        }
        for _ in range(2):
            result = await client.post("/internal/log", json=payload, headers=headers)
            assert result.json()["accepted"] == 1
        assert (
            await client.post(
                "/internal/log",
                json={"events": [{"prompt": "private"}]},
                headers=headers,
            )
        ).status_code == 400
        assert (
            await client.post("/internal/log", content=b"x" * 256001, headers=headers)
        ).status_code == 413
    writer.flush()
    rows = writer.db.read_now(
        lambda c: [dict(r) for r in c.execute("SELECT * FROM log_events")]
    )
    assert len(rows) == 3  # redacted legacy event + security marker + deduped send
    assert not any(r["category"] == "ingress" for r in rows)
    assert "Bearer synthetic" not in json.dumps(rows)
    assert count(db) == count(db, "request_log") == 0


async def test_business_lock_does_not_block_request_capture(db):
    writer = store_for(db)
    app = FastAPI()

    @app.get("/probe")
    def probe():
        return {"ok": True}

    app.add_middleware(TraceMiddleware, writer=writer)
    # A separate connection owns the business write lock throughout the request.
    c = sqlite3.connect(db.path, isolation_level=None)
    c.execute("BEGIN IMMEDIATE")
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app), base_url="http://fixture"
        ) as client:
            import asyncio

            response = await asyncio.wait_for(client.get("/probe"), 1)
            assert response.status_code == 200
    finally:
        c.execute("ROLLBACK")
        c.close()
    writer.flush()
    assert count(writer.db) == 2
    assert count(db) == 0


async def test_late_buckets_restart_and_retention(db, at):
    writer = store_for(db)
    rows = [
        Event("site", "ingress", "http.response", at=at - days * 86400)
        for days in (13, 14, 15)
    ]
    rows += [
        Event("site", cat, name, at=at - days * 86400)
        for cat, name in [
            ("auth", "login.fail"),
            ("security", "security.secret_leak_blocked"),
            ("admin", "admin.action"),
        ]
        for days in (364, 365, 366)
    ]
    assert writer.accept(rows)
    writer.flush()
    await execute(db, {"kind": "log.rollup"}, "test", at)
    old_bucket = (at - 13 * 86400) // 3600 * 3600

    def n():
        return writer.db.read_now(
            lambda c: c.execute(
                "SELECT n FROM log_rollup_1h WHERE bucket=? AND category=?",
                (old_bucket, "ingress"),
            ).fetchone()[0]
        )

    assert n() == 1
    DurableWriter(writer.db).submit(
        Event("site", "ingress", "http.response", at=old_bucket)
    )
    await execute(db, {"kind": "log.rollup"}, "test", at)
    assert n() == 2
    await execute(db, {"kind": "log.purge"}, "test", at)
    data = writer.db.read_now(
        lambda c: [dict(r) for r in c.execute("SELECT * FROM log_events")]
    )
    assert sum(r["category"] == "ingress" for r in data) == 3
    assert all(r["at"] >= at - 365 * 86400 for r in data)
    assert len(data) == 9
    assert count(db) == 0


async def test_full_app_request_and_legacy_route(client):
    db = client.app_module.db
    response = await client.get("/login")
    assert response.status_code == 200
    writer = store_for(db)
    writer.flush()
    assert count(db) == count(db, "request_log") == 0
    assert count(writer.db) == 2
    before = count(writer.db)
    response = await client.post(
        "/internal/log",
        headers={"x-carpool-key": "test-key"},
        json={"request_id": "old-wire", "action": "chat.send", "ok": True},
    )
    assert response.status_code == 200
    writer.flush()
    assert count(writer.db) == before + 1
    assert count(db, "request_log") == 0
    assert (await client.get("/console/logs/status")).status_code in (
        302,
        303,
        401,
        403,
    )


async def test_hour_aggregate_survives_expired_detail_and_late_arrival(db, at):
    writer = store_for(db)
    old = at - 15 * 86400
    for _ in range(2):
        assert writer.submit(Event("mirror", "send", "send.complete", at=old))
    await execute(db, {"kind": "log.purge"}, "test", at)
    assert count(writer.db) == 0
    assert writer.submit(Event("mirror", "send", "send.fail", ok=0, at=old))
    await execute(db, {"kind": "log.purge"}, "test", at)
    row = writer.db.read_now(
        lambda c: c.execute("SELECT n,fail_n FROM log_rollup_1h").fetchone()
    )
    assert tuple(row) == (3, 1)
    await execute(db, {"kind": "log.purge"}, "test", at + 76 * 86400)
    assert count(writer.db, "log_rollup_1h") == 0
