"""Synthetic acceptance evidence for the isolated console."""

import asyncio
import json
import re
import time
from dataclasses import replace

import httpx
import pytest
from carpool.console import batch, candy, health2, queries, settings
from carpool.logging import Event, Span, classify, log_safe, write_on
from carpool.observability import internal_router
from carpool.observability.rollup import aggregate_on, percentile, purge_on

from carpool import admins, clock
from tests.conftest import add_account


def test_migration_additive(db):
    db.migrate()
    assert (
        db.read_now(lambda c: c.execute("PRAGMA integrity_check").fetchone()[0]) == "ok"
    )
    assert not db.read_now(lambda c: c.execute("PRAGMA foreign_key_check").fetchall())
    assert (
        db.read_now(lambda c: c.execute("SELECT count(*) FROM slot_jobs").fetchone()[0])
        == 0
    )


@pytest.mark.parametrize(
    "value",
    [
        "sk-test",
        "Bearer test",
        "__Secure-next-auth.any=synthetic",
        "oai-did=synthetic",
        "seat=synthetic",
        "cookie=synthetic",
        "ST=synthetic",
        "prompt: private",
        "answer: private",
        "token%3Dsynthetic",
        "Bea\nrer synthetic",
        "\\u0073k-test",
        "x" * 301 + "sk-test",
    ],
)
def test_log_safe_secrets(value):
    assert log_safe(value) == "[redacted]"


def test_log_safe_controls_and_contract(db):
    assert log_safe("a\n\x00b") == "ab" and len(log_safe("x" * 400)) == 300
    with pytest.raises(TypeError):
        Event("site", "ingress", "http.request", prompt="secret")
    with pytest.raises(ValueError):
        Event("site", "ingress", "arbitrary")
    db.write_now(
        lambda c: write_on(
            c, [Event("site", "ingress", "http.request", detail="Bearer synthetic")]
        )
    )
    rows = db.read_now(
        lambda c: [dict(r) for r in c.execute("SELECT * FROM log_events")]
    )
    assert (
        rows[0]["detail"] == "[redacted]"
        and rows[1]["event"] == "security.secret_leak_blocked"
    )
    assert "synthetic" not in json.dumps(rows)


@pytest.mark.parametrize(
    "args,expected",
    [
        ({"network": True}, "network_proxy"),
        ({"status": 401}, "auth_session"),
        ({"status": 403, "challenge": True}, "cf_challenge"),
        ({"status": 429}, "rate_limit"),
        ({"status": 500}, "upstream_5xx"),
        ({"timeout": True}, "timeout"),
    ],
)
def test_six_failure_classes(args, expected):
    assert classify(**args) == expected


def test_rollup_retention(db, at):
    db.write_now(
        lambda c: write_on(
            c,
            [
                Event(
                    "site",
                    "ingress",
                    "http.response",
                    duration_ms=ms,
                    at=at,
                    ok=ms < 2000,
                )
                for ms in (30, 100, 2500)
            ]
            + [Event("site", "security", "security.deny", at=at - 100 * 86400)],
        )
    )
    for _ in range(2):
        db.write_now(lambda c: aggregate_on(c, at, 60))
    row = db.read_now(lambda c: c.execute("SELECT * FROM log_rollup_1m").fetchone())
    assert (
        row["n"] == 3
        and row["fail_n"] == 1
        and percentile(json.loads(row["histogram"])) == 5000
    )
    db.write_now(lambda c: purge_on(c, at + 15 * 86400))
    assert (
        db.read_now(
            lambda c: c.execute("SELECT count(*) FROM log_events").fetchone()[0]
        )
        == 1
    )


@pytest.mark.parametrize(
    "state,expected",
    [
        ("ok", "healthy"),
        ("rate_limited", "busy"),
        ("degraded", "fault"),
        ("identity_mismatch", "fault"),
        ("plan_mismatch", "fault"),
        ("unchecked", "unknown"),
        ("absent", "unknown"),
    ],
)
def test_business(state, expected):
    assert health2.business(state) == expected


@pytest.mark.parametrize("status", [0, 302, 404, 500])
def test_non200_api_not_healthy(status):
    assert health2.classify({"page": 200, "api": status, "signed_in": True})[0] != "ok"


@pytest.mark.parametrize(
    "text,state,answer",
    [
        ("21", "healthy", "21"),
        ("29", "degraded", "29"),
        ("２１，２９", "healthy", "both"),
        ("二十一颗", "healthy", "21"),
        ("二十九颗", "degraded", "29"),
        ("121", "unknown", "unknown"),
        ("2,100", "unknown", "unknown"),
        ("21.5", "unknown", "unknown"),
        ("42", "unknown", "unknown"),
    ],
)
def test_candy_parse(text, state, answer):
    assert (candy.parse(text).state, candy.parse(text).answer) == (state, answer)


async def test_candy_retry_skip():
    calls = []

    async def send(prompt):
        calls.append(prompt)
        return "42"

    assert (await candy.run(send, state="ok", tier="plus")).state == "unknown" and len(
        calls
    ) == 2
    calls.clear()
    assert (
        await candy.run(send, state="cf_challenge", tier="pro")
    ).state == "skipped" and not calls

    async def refuse(prompt):
        calls.append(prompt)
        return candy.Result("skipped", detail="quota")

    assert (await candy.run(refuse, state="ok", tier="pro")).state == "skipped" and len(
        calls
    ) == 1


def test_session_idle_absolute(db, at):
    aid = db.write_now(
        lambda c: admins.create_on(c, "local", "local-only-password", at)
    )
    sid = db.write_now(
        lambda c: settings.create_session_on(c, aid, "test", "127.0.0.1", at)
    )
    assert db.write_now(lambda c: settings.resolve_on(c, sid, at + 43199))
    assert (
        db.write_now(lambda c: settings.resolve_on(c, sid, at + 43199 + 43200)) is None
    )
    sid = db.write_now(
        lambda c: settings.create_session_on(c, aid, "test", "127.0.0.1", at)
    )
    for elapsed in range(3600, 7 * 86400, 3600):
        assert db.write_now(lambda c: settings.resolve_on(c, sid, at + elapsed))
    assert db.write_now(lambda c: settings.resolve_on(c, sid, at + 7 * 86400)) is None


def test_csrf_exact_origin():
    assert settings.csrf_valid("https://site.test", "https://site.test", "a", "a")
    for origin, token in [
        ("https://sibling.site.test", "a"),
        ("https://site.test.evil", "a"),
        ("", "a"),
        ("https://site.test", ""),
        ("https://site.test", "b"),
    ]:
        assert not settings.csrf_valid(origin, "https://site.test", token, "a")


def seed(db, n=3):
    for i in range(n):
        add_account(db, f"acc-{i}")
    return [{"account_id": f"acc-{i}", "revision": 0} for i in range(n)]


def test_batch_conflict_and_audit(db, at):
    rows = seed(db)
    job = db.write_now(
        lambda c: batch.enqueue_on(c, "admin:local", "pause", rows, "", at)
    )
    db.write_now(
        lambda c: c.execute("UPDATE accounts SET revision=1 WHERE account_id='acc-1'")
    )
    assert db.write_now(lambda c: batch.claim_on(c, "w", at))["job_id"] == job
    assert db.write_now(lambda c: batch.claim_on(c, "other", at)) is None
    for i in range(3):
        db.write_now(lambda c: batch.item_on(c, job, "w", i, at))
    db.write_now(lambda c: batch.finish_on(c, job, "w", at))
    assert db.read_now(
        lambda c: [
            tuple(r)
            for r in c.execute(
                "SELECT status,revision FROM accounts ORDER BY account_id"
            )
        ]
    ) == [("paused", 1), ("active", 1), ("paused", 1)]
    assert (
        db.read_now(
            lambda c: c.execute("SELECT count(*) FROM audit_events").fetchone()[0]
        )
        == 3
    )
    new = db.write_now(lambda c: batch.retry_on(c, job, "admin:local", "", at + 1))
    assert tuple(
        db.read_now(
            lambda c: c.execute(
                "SELECT total,retry_of FROM jobs WHERE job_id=?", (new,)
            ).fetchone()
        )
    ) == (1, job)


def test_batch_three_pause_enable_and_lease(db, at):
    rows = seed(db)
    job = db.write_now(
        lambda c: batch.enqueue_on(c, "admin:local", "pause", rows, "", at)
    )
    db.write_now(lambda c: batch.claim_on(c, "dead", at))
    assert db.write_now(lambda c: batch.claim_on(c, "new", at + 61))
    assert not db.write_now(lambda c: batch.item_on(c, job, "dead", 0, at + 61))
    for i in range(3):
        db.write_now(lambda c: batch.item_on(c, job, "new", i, at + 61))
    db.write_now(lambda c: batch.finish_on(c, job, "new", at + 61))
    assert (
        db.read_now(
            lambda c: c.execute("SELECT count(*) FROM audit_events").fetchone()[0]
        )
        == 4
    )
    job = db.write_now(
        lambda c: batch.enqueue_on(
            c,
            "admin:local",
            "enable",
            [{**r, "revision": 1} for r in rows],
            "",
            at + 62,
        )
    )
    db.write_now(lambda c: batch.claim_on(c, "new", at + 62))
    for i in range(3):
        db.write_now(lambda c: batch.item_on(c, job, "new", i, at + 62))
    db.write_now(lambda c: batch.finish_on(c, job, "new", at + 62))
    assert (
        db.read_now(
            lambda c: c.execute(
                "SELECT count(*) FROM accounts WHERE status='active'"
            ).fetchone()[0]
        )
        == 3
    )


def test_cancel_pending(db, at):
    rows = seed(db)
    job = db.write_now(
        lambda c: batch.enqueue_on(c, "admin:local", "pause", rows, "", at)
    )
    db.write_now(lambda c: batch.claim_on(c, "w", at))
    db.write_now(lambda c: batch.item_on(c, job, "w", 0, at))
    db.write_now(lambda c: batch.cancel_on(c, job, "admin:local", at))
    db.write_now(lambda c: batch.item_on(c, job, "w", 1, at))
    db.write_now(lambda c: batch.finish_on(c, job, "w", at))
    assert (
        db.read_now(
            lambda c: c.execute(
                "SELECT count(*) FROM job_items WHERE state='cancelled'"
            ).fetchone()[0]
        )
        == 2
    )
    with pytest.raises(ValueError):
        settings.validate("arbitrary", True)


def test_400_accounts_two_queries_subsecond(db, at):
    db.write_now(
        lambda c: c.executemany(
            "INSERT INTO accounts(account_id,tier,purpose,status,created_at) VALUES (?,'plus','paid','active',?)",
            [(f"perf-{i:03}", at) for i in range(400)],
        )
    )
    sql = []
    conn = db._connect()
    conn.set_trace_callback(sql.append)
    start = time.perf_counter()
    data = queries.fleet_on(conn, {}, at)
    elapsed = time.perf_counter() - start
    conn.set_trace_callback(None)
    assert (
        len(sql) == 2
        and data["total"] == 400
        and len(data["rows"]) == 50
        and elapsed < 0.5
    )
    assert (
        not {"codex_rt", "client_profile", "session_token", "access_token", "jar"}
        & data["rows"][0].keys()
    )


@pytest.fixture
async def client(db, monkeypatch):
    from carpool.console import views
    from fastapi import FastAPI

    from carpool import config, console, observability

    cfg = replace(
        config.settings, public_origin="http://test", secure_cookies=False, entry_key=""
    )
    monkeypatch.setattr(views, "database", lambda: db)
    monkeypatch.setattr(views, "config", cfg)
    db.write_now(lambda c: admins.create_on(c, "local", "local-only-password"))
    app = FastAPI()
    observability.install(app, lambda: db, cfg)
    console.install(app)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test",
        follow_redirects=False,
    ) as c:
        r = await c.get("/console/login")
        token = re.search(r'name="_csrf" value="([^"]+)"', r.text)[1]
        r = await c.post(
            "/console/login",
            data={
                "username": "local",
                "password": "local-only-password",
                "_csrf": token,
            },
            headers={"Origin": "http://test"},
        )
        assert r.status_code == 303
        yield c, app


async def test_pages_csrf_batch_password(client, db):
    c, app = client
    seed(db)
    for path in [
        "",
        "/fleet",
        "/fleet?view=egress",
        "/fleet/acc-0",
        "/fleet/acc-0/config",
        "/health",
        "/jobs",
        "/trade",
        "/trade?tab=users",
        "/trade?tab=entitlements",
        "/logs",
        "/logs?tab=audit",
        "/settings",
    ]:
        r = await c.get("/console" + path)
        assert r.status_code == 200, path
        assert r.headers["x-cs-trace"]
    r = await c.get("/console/fleet")
    csrf = re.search(r'data-csrf="([^"]+)"', r.text)[1]
    for origin, token in [
        ("http://sibling.test", csrf),
        ("http://test", ""),
        ("http://test", "wrong"),
    ]:
        assert (
            await c.post(
                "/console/settings",
                json={"_csrf": token, "key": "tail", "value": "false"},
                headers={"Origin": origin},
            )
        ).status_code == 403
    r = await c.post(
        "/console/fleet/batch",
        json={
            "_csrf": csrf,
            "action": "pause",
            "rows": [{"account_id": f"acc-{i}", "revision": 0} for i in range(3)],
            "confirmed_count": 3,
        },
        headers={"Origin": "http://test"},
    )
    assert r.status_code == 303 and "/jobs/job_" in r.headers["location"]
    await batch.once(db, "test-worker")
    r = await c.get(r.headers["location"])
    assert "3 / 3 完成" in r.text
    r = await c.post(
        "/console/settings/password",
        data={
            "_csrf": csrf,
            "current_password": "local-only-password",
            "password": "changed-local-password",
        },
        headers={"Origin": "http://test"},
    )
    assert r.status_code == 303 and (await c.get("/console")).status_code == 303
    await asyncio.to_thread(app.state.event_writer.flush)
    assert (
        db.read_now(
            lambda c: c.execute(
                "SELECT count(*) FROM log_events WHERE event='security.csrf'"
            ).fetchone()[0]
        )
        == 3
    )


async def test_logs_filters_csv_trace(client, db):
    c, app = client
    now = clock.now()
    trace = "0123456789abcdef"
    db.write_now(
        lambda conn: write_on(
            conn,
            [
                Event(
                    "mirror",
                    "upstream",
                    "upstream.response",
                    trace_id=trace,
                    ok=0,
                    error_class="timeout",
                    account_id="acc-log",
                    at=now,
                ),
                Span(
                    now,
                    trace,
                    1,
                    "upstream",
                    "connect",
                    duration_ms=2500,
                    error_class="timeout",
                ),
            ],
        )
    )
    r = await c.get("/console/logs.csv?account_id=acc-log")
    assert r.status_code == 200 and "timeout" in r.text
    r = await c.get("/console/logs/" + trace)
    assert r.status_code == 200 and "timeout" in r.text and "未上报" in r.text
    r = await c.get("/console/logs?account_id=missing")
    assert "acc-log" not in r.text


async def test_internal_batch_and_legacy(db):
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(internal_router(lambda: db, "synthetic-key"))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://local"
    ) as c:
        assert (await c.post("/internal/log", json={})).status_code == 403
        headers = {"x-carpool-key": "synthetic-key"}
        assert (
            await c.post(
                "/internal/log",
                json={"action": "chat.send", "ok": True},
                headers=headers,
            )
        ).status_code == 200
        payload = {
            "events": [
                {
                    "category": "send",
                    "event": "send.fail",
                    "ok": 0,
                    "trace_id": "0123456789abcdef",
                    "error_class": "timeout",
                }
            ]
        }
        assert (
            await c.post("/internal/log", json=payload, headers=headers)
        ).status_code == 200
        assert (
            await c.post("/internal/log", json={"events": [{}] * 101}, headers=headers)
        ).status_code == 400
        payload["events"][0]["prompt"] = "forbidden"
        assert (
            await c.post("/internal/log", json=payload, headers=headers)
        ).status_code == 400
    assert (
        db.read_now(
            lambda c: c.execute("SELECT count(*) FROM request_log").fetchone()[0]
        )
        == 2
    )


def test_health_todo_double_threshold_manual_close_and_mute(db, at):
    from tests.conftest import make_user
    from tests.test_admin import _buy

    add_account(db, "acc-1")
    user = make_user(db)
    _buy(db, user, at=at)
    probe = {"page": 403, "api": 403, "challenge": True}
    for i in range(2):
        db.write_now(lambda c: health2.record_on(c, "acc-1", probe, at + i))
    assert (
        db.read_now(lambda c: c.execute("SELECT count(*) FROM ops_queue").fetchone()[0])
        == 0
    )
    db.write_now(lambda c: health2.record_on(c, "acc-1", probe, at + 2))
    row = db.read_now(lambda c: c.execute("SELECT * FROM ops_queue").fetchone())
    assert row["impact_seats"] == 1 and row["priority"] == 3
    db.write_now(lambda c: health2.record_on(c, "acc-1", probe, at + 3))
    assert (
        db.read_now(
            lambda c: c.execute("SELECT occurrences FROM ops_queue").fetchone()[0]
        )
        == 2
    )
    db.write_now(
        lambda c: health2.record_on(
            c, "acc-1", {"page": 200, "api": 200, "signed_in": True}, at + 4
        )
    )
    assert (
        db.read_now(lambda c: c.execute("SELECT state FROM ops_queue").fetchone()[0])
        == "open"
    )
    db.write_now(
        lambda c: c.execute(
            "UPDATE ops_queue SET state='ignored',ignored_until=?", (at + 7 * 86400,)
        )
    )
    for i in range(3):
        db.write_now(lambda c: health2.record_on(c, "acc-1", probe, at + 5 + i))
    assert (
        db.read_now(
            lambda c: c.execute(
                "SELECT count(*) FROM ops_queue WHERE state='open'"
            ).fetchone()[0]
        )
        == 0
    )
    db.write_now(lambda c: health2.record_on(c, "acc-1", probe, at + 7 * 86400 + 1))
    assert (
        db.read_now(
            lambda c: c.execute(
                "SELECT count(*) FROM ops_queue WHERE state='open'"
            ).fetchone()[0]
        )
        == 1
    )
    assert (
        db.read_now(lambda c: c.execute("SELECT status FROM accounts").fetchone()[0])
        == "active"
    )


async def test_aliases_and_csv_formula_protection(client):
    from carpool.console.logs import csv_line

    c, _ = client
    expected = {
        "/pool": "/fleet",
        "/pool?acc=acc-1": "/fleet?open=acc-1",
        "/egress": "/fleet?view=egress",
        "/orders": "/trade?tab=orders",
        "/users": "/trade?tab=users",
        "/audit": "/logs?tab=audit",
        "/ops": "",
    }
    for old, new in expected.items():
        r = await c.get("/console" + old)
        assert r.status_code == 303 and r.headers["location"] == "/console" + new
    assert csv_line(["=1+1"]).startswith("'=1+1")


def test_fleet_effective_state_never_green_when_paused_or_missing_credential(db, at):
    from carpool import accounts

    seed(db, 4)
    # Shared serviceability fixtures now seed credentials. This case deliberately
    # exercises the missing-credential branch, so make that state explicit.
    db.write_now(lambda c:c.execute("UPDATE account_credentials SET session_token='',jar='{}' WHERE account_id='acc-3'"))
    for i in range(4):
        db.write_now(
            lambda c: health2.record_on(
                c, f"acc-{i}", {"page": 200, "api": 200, "signed_in": True}, at
            )
        )
    for i in range(3):
        db.write_now(
            lambda c: accounts.put_credentials_on(
                c, f"acc-{i}", session_token="synthetic-local-only", at=at
            )
        )
    db.write_now(
        lambda c: c.execute(
            "UPDATE accounts SET status='paused' WHERE account_id='acc-0'"
        )
    )
    db.write_now(
        lambda c: c.execute(
            "UPDATE accounts SET purpose='off' WHERE account_id='acc-1'"
        )
    )
    data = db.read_now(lambda c: queries.fleet_on(c, {"sort": "account"}, at))
    assert [(r["health_state"], r["business_state"]) for r in data["rows"]] == [
        ("paused", "unknown"),
        ("off", "unknown"),
        ("ok", "healthy"),
        ("no_credential", "fault"),
    ]
    assert db.read_now(lambda c: queries.overview_on(c, at))["healthy"] == 1
    assert (
        db.read_now(lambda c: queries.fleet_on(c, {"credential": "no"}, at))["total"]
        == 1
    )


def test_idle_session_not_extended_by_tail(db, at):
    aid = db.write_now(lambda c: admins.create_on(c, "tail", "local-only-password", at))
    sid = db.write_now(
        lambda c: settings.create_session_on(c, aid, "test", "127.0.0.1", at)
    )
    assert db.read_now(lambda c: settings.resolve_on(c, sid, at + 40000, touch=False))
    assert (
        db.read_now(lambda c: settings.resolve_on(c, sid, at + 43200, touch=False))
        is None
    )


def test_stdout_includes_only_committed_synchronous_metadata(db, at, capsys):
    from carpool.logging import Writer

    writer = Writer(db)
    with pytest.raises(ValueError):

        def rollback(c):
            write_on(
                c, [Event("site", "admin", "admin.action", detail="rolled-back", at=at)]
            )
            raise ValueError("rollback")

        db.write_now(rollback)
    db.write_now(
        lambda c: write_on(
            c, [Event("site", "security", "security.deny", detail="committed", at=at)]
        )
    )
    writer.emit_committed()
    out = capsys.readouterr().out
    assert "committed" in out and "rolled-back" not in out
    writer.emit_committed()
    assert not capsys.readouterr().out


def test_rollup_send_success_uses_terminal_outcomes(db, at):
    from carpool.console.logs import chart_on

    rows = [
        Event("mirror", "send", name, at=at, ok=ok)
        for name, ok in [
            ("send.start", 1),
            ("send.first_byte", 1),
            ("send.fail", 0),
            ("send.complete", 1),
        ]
    ]
    db.write_now(lambda c: write_on(c, rows))
    db.write_now(lambda c: aggregate_on(c, at, 60))
    chart = db.read_now(lambda c: chart_on(c, at + 60, "24h"))
    assert chart[0]["send_n"] == 2 and chart[0]["send_rate"] == 0.5


async def test_trace_trust_boundary_and_response_correlation():
    from carpool.observability import TraceMiddleware
    from fastapi import FastAPI

    class Capture:
        rows = []

        def submit(self, row):
            self.rows.append(row)

    capture = Capture()
    app = FastAPI()
    app.add_middleware(TraceMiddleware, writer=capture, key="synthetic-key")

    @app.get("/internal/check")
    async def check():
        return {"ok": True}

    @app.get("/public")
    async def public():
        return {"ok": True}

    # Logging v2: the request number is 32 hex, carried as X-Request-ID /
    # traceparent; X-CS-Trace is derived (first 16) and no longer an input.
    # Trust is the caller (shared key or ingress flag), on any path: the public
    # mirror calls /internal/*, the ingress vouches for every path.
    supplied = "0123456789abcdef" * 2
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://fixture"
    ) as c:
        for path, headers, preserve in [
            ("/public", {"x-request-id": supplied}, False),
            ("/internal/check", {"x-request-id": supplied, "x-cs-trace": supplied[:16]}, False),
            ("/internal/check", {"x-request-id": supplied, "x-carpool-key": "wrong"}, False),
            (
                "/internal/check",
                {
                    "x-request-id": supplied,
                    "x-carpool-key": "synthetic-key",
                    "x-cs-hop": "19",
                },
                True,
            ),
            ("/public", {"traceparent": f"00-{supplied}-{'5'*16}-01", "x-cs-edge-trusted": "1"}, True),
        ]:
            r = await c.get(path, headers=headers)
            assert (r.headers["x-request-id"] == supplied) is preserve
            assert r.headers["x-cs-trace"] == r.headers["x-request-id"][:16]
            first, last = capture.rows[-2:]
            assert first.trace_id == last.trace_id == r.headers["x-cs-trace"]
            assert first.request_id == last.request_id == r.headers["x-request-id"]
            assert first.seq < last.seq
            if preserve and "x-cs-hop" in headers:
                assert first.seq == 20


def test_candy_degraded_todo_threshold_does_not_pause_account(db, at):
    from tests.conftest import make_user
    from tests.test_admin import _buy

    add_account(db, "acc-1")
    _buy(db, make_user(db), at=at)
    db.write_now(
        lambda c: health2.record_on(
            c, "acc-1", {"page": 200, "api": 200, "signed_in": True}, at
        )
    )
    for i in range(2):
        db.write_now(
            lambda c: health2.record_candy_on(
                c, "acc-1", candy.Result("degraded", "29"), at + i + 1
            )
        )
    assert (
        db.read_now(lambda c: c.execute("SELECT COUNT(*) FROM ops_queue").fetchone()[0])
        == 0
    )
    db.write_now(
        lambda c: health2.record_candy_on(
            c, "acc-1", candy.Result("degraded", "29"), at + 3
        )
    )
    assert (
        db.read_now(lambda c: c.execute("SELECT priority FROM ops_queue").fetchone()[0])
        == 3
    )
    assert (
        db.read_now(lambda c: c.execute("SELECT status FROM accounts").fetchone()[0])
        == "active"
    )
    db.write_now(
        lambda c: health2.record_candy_on(
            c, "acc-1", candy.Result("healthy", "21"), at + 4
        )
    )
    assert (
        db.read_now(
            lambda c: c.execute("SELECT state FROM account_health").fetchone()[0]
        )
        == "ok"
    )
    assert (
        db.read_now(lambda c: c.execute("SELECT state FROM ops_queue").fetchone()[0])
        == "open"
    )


def test_health_device_and_plan_mismatch(db, at):
    add_account(db, "acc-1")
    assert (
        db.write_now(
            lambda c: health2.record_on(
                c,
                "acc-1",
                {"page": 200, "api": 200, "signed_in": True, "device_match": False},
                at,
            )
        )
        == "identity_mismatch"
    )
    assert (
        db.write_now(
            lambda c: health2.record_on(
                c,
                "acc-1",
                {"page": 200, "api": 200, "signed_in": True, "plan_type": "pro"},
                at + 1,
            )
        )
        == "plan_mismatch"
    )


async def test_trade_settings_and_fail_closed_actions(client, db):
    from tests.conftest import make_user
    from tests.test_admin import _buy

    c, app = client
    add_account(db, "acc-1")
    uid = make_user(db)
    _buy(db, uid, at=clock.now())
    oid, eid = db.read_now(
        lambda conn: tuple(
            conn.execute("SELECT order_id,entitlement_id FROM orders").fetchone()
        )
    )
    for path in [
        "/trade/users/" + uid,
        "/trade/orders/" + oid,
        "/trade?tab=entitlements&view=lanes",
        "/trade?unhealthy=yes",
    ]:
        assert (await c.get("/console" + path)).status_code == 200
    r = await c.get("/console/settings")
    csrf = re.search(r'data-csrf="([^"]+)"', r.text)[1]

    async def post(path, values):
        return await c.post(
            "/console" + path,
            json={"_csrf": csrf, **values},
            headers={"Origin": "http://test"},
        )

    assert (
        await post("/settings", {"key": "page_size", "value": 25})
    ).status_code == 303
    assert "data-query=" in (await c.get("/console/fleet")).text
    assert (
        await post(
            "/trade/entitlements/" + eid + "/compensate",
            {"hours": 2, "reason": "local test"},
        )
    ).status_code == 303
    assert (await post("/trade/users/" + uid + "/ban", {})).status_code == 303
    assert db.read_now(lambda conn:conn.execute('SELECT status FROM users WHERE user_id=?',(uid,)).fetchone()[0]) == 'banned'
    assert (
        await post("/trade/orders/" + oid + "/refund", {"channel_refunded": "yes"})
    ).status_code == 303
    assert (await c.get("/console/trade?since=invalid")).status_code == 400
    assert (await c.get("/console/jobs?since=invalid")).status_code == 400
    assert (
        await post("/settings", {"key": "columns", "value": ["token"]})
    ).status_code == 400


async def test_saved_window_applies_to_csv_and_historical_tail_is_off(client, db):
    import html

    c, _ = client
    aid = db.read_now(
        lambda conn: conn.execute(
            "SELECT admin_id FROM admins WHERE username='local'"
        ).fetchone()[0]
    )
    db.write_now(
        lambda conn: settings.save_on(
            conn, aid, "log_window", "24h", "admin:local", clock.now()
        )
    )
    response = await c.get("/console/logs")
    assert "window=24h" in html.unescape(response.text)
    control = re.search(r'<input[^>]+id="tail-toggle"[^>]*>', response.text)[0]
    assert "checked" not in control
    response = await c.get("/console/logs?window=15m&since=100&until=200")
    control = re.search(r'<input[^>]+id="tail-toggle"[^>]*>', response.text)[0]
    assert "checked" not in control
    response = await c.get("/console/fleet")
    assert "view=account" in html.unescape(response.text)
    assert "/fleet.csv?" in html.unescape(response.text)
