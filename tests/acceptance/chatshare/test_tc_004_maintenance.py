"""TC-004 / Solution 6.2: durable maintenance through real refresh entrypoints.

Only synthetic transports and the clock are replaced. Leases, version checks,
credential bundles and seat/history rows use the real temporary SQLite store.
The scheduler seam was agreed with the integration Leader before writing RED.
"""
from __future__ import annotations

import asyncio
import copy
import importlib
import json
import os
from pathlib import Path
import selectors
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from urllib.parse import parse_qs

import pytest

from chatgpt import authorization, refreshToken
from gateway import frontend_sync
from utils import globals, store


NOW = 1_800_000_000
ST = "sess-synthetic-maintenance-session"
RT = "rt-synthetic-maintenance-refresh"
CLIENT = "synthetic-imported-oauth-client"
ROOT = Path(__file__).resolve().parents[3]


class Response:
    def __init__(self, payload=None, *, status=200, cookies=None, headers=None, text=None):
        self.status_code = status
        self.payload = payload or {}
        self.text = json.dumps(self.payload) if text is None else text
        self.headers = {"content-type": "application/json", **(headers or {})}
        self.cookies = cookies or {}

    def json(self):
        return self.payload


@pytest.fixture
def env(db, monkeypatch, make_access_token):
    state = SimpleNamespace(now=NOW, calls=[], callback=None, response=None,
                            error=None, closed=0, delays=[])
    state.old_at = make_access_token(exp=NOW + 60)
    state.new_at = make_access_token(exp=NOW + 7200, iat=NOW)
    state.response = Response({"access_token": state.new_at, "accessToken": state.new_at,
                               "expires_in": 7200})
    monkeypatch.setattr(refreshToken.time, "time", lambda: state.now)
    monkeypatch.setattr(globals, "refresh_map", {})
    monkeypatch.setattr(globals, "error_token_list", [])
    monkeypatch.setattr(globals, "token_list", [])
    monkeypatch.setattr(globals, "seed_map", {})
    monkeypatch.setattr(globals, "fp_map", {})
    monkeypatch.setattr(globals, "routing_config", {"bindings": {}, "account_meta": {}})
    frontend_sync.invalidate_frontend_cache()

    class Client:
        def __init__(self, **kwargs):
            pass

        async def request(self, method, url, **kwargs):
            state.calls.append((method, url, kwargs))
            if state.callback:
                state.callback()
            if state.error:
                raise state.error
            return state.response

        async def get(self, url, **kwargs):
            return await self.request("GET", url, **kwargs)

        async def post(self, url, **kwargs):
            return await self.request("POST", url, **kwargs)

        async def close(self):
            state.closed += 1

    monkeypatch.setattr(refreshToken, "Client", Client)
    yield state
    frontend_sync.invalidate_frontend_cache()


def seed(env, token=RT, *, client=CLIENT, access=None, expiry=None):
    access = access or env.old_at
    bundle = {"access_token": access, "expires_at": expiry or NOW + 60,
              "id_token": "synthetic-imported-id", "client_id": client,
              "refresh_token": RT if token in (RT, ST) else "rt-" + token}
    if token.startswith("sess-"):
        bundle["session_token"] = token
    meta = {"token": access, "timestamp": NOW - 10, "credential_set": bundle,
            "jwt_exp": expiry or NOW + 60}
    store.upsert_account(token, plan_type="plus", status="healthy", refresh_info=json.dumps(meta))
    globals.refresh_map[token] = copy.deepcopy(meta)
    globals.token_list.append(token)
    return store.get_account(token)["account_id"]


def saved(account_id):
    row = store.get_account_snapshot(account_id=account_id)
    assert row, "Maintenance must preserve the stable account row"
    return row, json.loads(row["refresh_info"] or "{}")


def maintenance(account_id):
    return saved(account_id)[1].get("maintenance", {})


def refresh(token, *, force=True):
    entry = refreshToken.sess2ac if token.startswith("sess-") else refreshToken.rt2ac
    return asyncio.run(entry(token, force_refresh=force))


def attempt(token, *, force=True):
    try:
        return refresh(token, force=force), None
    except Exception as exc:
        return None, exc


def due_runner():
    try:
        module = importlib.import_module("utils.credential_maintenance")
    except ModuleNotFoundError as exc:
        if exc.name != "utils.credential_maintenance":
            raise
        pytest.fail("Automatic credential maintenance runner is not implemented")
    return module.run_due_maintenance


def attach_formal_user(account_id, token):
    store.upsert_user("formal-maintenance-user", plan_type="plus", current_account=token, status="active")
    store.upsert_conversation("synthetic-private-history", "formal-maintenance-user", token,
                              "Private history", "1", "1")
    with store._connect() as conn:
        conn.execute("INSERT INTO user_entitlements VALUES(?,?,'plus',?,'adopted')",
                     ("synthetic-entitlement", "synthetic-user-id", account_id))
        conn.execute("INSERT INTO entitlement_seats VALUES(?,?,?,'shared',1,0)",
                     ("synthetic-entitlement", account_id, "synthetic-paid-order"))


def assert_formal_user_preserved(account_id):
    row, _ = saved(account_id)
    assert store.get_user("formal-maintenance-user")["current_account"] == row["token"]
    history = store.list_seed_conversations("formal-maintenance-user")
    assert len(history) == 1 and history[0]["account"] == row["token"]
    with store._connect() as conn:
        assert conn.execute("SELECT account_id,generation,released FROM entitlement_seats").fetchall() == [
            (account_id, 1, 0)]


def test_rt_uses_imported_oauth_client_provenance(env):
    seed(env)
    refresh(RT)
    posted = env.calls[0][2]["data"]
    form = parse_qs(posted) if isinstance(posted, str) else {key: [value] for key, value in posted.items()}
    assert form["client_id"] == [CLIENT], "Imported RT must not be sent under a global Codex client"
    assert form["refresh_token"] == [RT]


def test_rt_rotation_persists_complete_bundle_and_version_before_restart(env):
    account_id = seed(env)
    before = saved(account_id)[0]["credential_version"]
    env.response.payload.update(refresh_token="rt-synthetic-rotated", id_token="synthetic-new-id")
    env.response.text = json.dumps(env.response.payload)
    assert refresh(RT) == env.new_at
    globals.refresh_map.clear()  # Cold state must come from SQLite, not runtime.
    row, meta = saved(account_id)
    bundle = meta["credential_set"]
    assert bundle["refresh_token"] == "rt-synthetic-rotated"
    assert bundle["access_token"] == env.new_at and bundle["id_token"] == "synthetic-new-id"
    assert bundle["expires_at"] == NOW + 7200
    assert row["credential_version"] > before


def test_rt_omitted_refresh_token_preserves_existing_bundle(env):
    account_id = seed(env)
    assert refresh(RT) == env.new_at
    _, meta = saved(account_id)
    assert meta["credential_set"]["refresh_token"] == RT
    assert meta["credential_set"]["access_token"] == env.new_at
    assert meta["credential_set"]["client_id"] == CLIENT


def test_unknown_rt_client_never_submits_to_global_client(env):
    account_id = seed(env, client="")
    value, error = attempt(RT)
    assert not env.calls, "Unattributed refresh tokens must not be blindly submitted"
    assert value is None and error is not None
    assert maintenance(account_id).get("state") == "reauth_required"


@pytest.mark.parametrize("remaining", [-1, 120])
def test_rt_cache_obeys_actual_jwt_expiry_not_five_day_timestamp(env, make_access_token, remaining):
    stale = make_access_token(exp=NOW + remaining)
    seed(env, access=stale, expiry=NOW + remaining)
    assert refresh(RT, force=False) == env.new_at
    assert len(env.calls) == 1


def test_st_chunk_rotation_persists_bundle_at_and_st_as_one_version(env):
    account_id = seed(env, ST)
    attach_formal_user(account_id, ST)
    before = saved(account_id)[0]["credential_version"]
    env.response.cookies = {refreshToken.NEXTAUTH_COOKIE_NAME + ".1": "synthetic-chunk-b",
                            refreshToken.NEXTAUTH_COOKIE_NAME + ".0": "synthetic-chunk-a"}
    assert refresh(ST) == env.new_at
    row, meta = saved(account_id)
    rotated = "sess-synthetic-chunk-a|||synthetic-chunk-b"
    assert row["token"] == rotated
    assert meta["credential_set"]["session_token"] == rotated
    assert meta["credential_set"]["access_token"] == env.new_at
    assert meta["credential_set"]["expires_at"] == NOW + 7200
    assert row["credential_version"] == before + 1
    assert_formal_user_preserved(account_id)


def test_st_at_only_renewal_increments_credential_version(env):
    account_id = seed(env, ST)
    before = saved(account_id)[0]["credential_version"]
    assert refresh(ST) == env.new_at
    row, meta = saved(account_id)
    assert row["credential_version"] == before + 1
    assert meta["credential_set"]["access_token"] == env.new_at
    assert meta["credential_set"]["session_token"] == ST


@pytest.mark.parametrize("token", [ST, RT])
def test_database_failure_after_upstream_success_never_publishes_new_cache(env, token):
    account_id = seed(env, token)
    # A real SQLite failure, installed only after transport submitted. Failure
    # markers may still persist; any attempted publication of the new AT fails.
    def fail_commit():
        with store._connect() as conn:
            conn.execute("CREATE TRIGGER reject_rotated_at BEFORE UPDATE ON accounts "
                         "WHEN instr(NEW.refresh_info, '" + env.new_at + "') > 0 "
                         "BEGIN SELECT RAISE(ABORT, 'synthetic durable failure'); END")
    env.callback = fail_commit
    value, error = attempt(token)
    assert value is None and error is not None
    assert saved(account_id)[1]["credential_set"]["access_token"] == env.old_at
    assert all(meta.get("token") != env.new_at for meta in globals.refresh_map.values()), (
        "A rotated credential must not enter runtime before the SQLite commit succeeds")


@pytest.mark.parametrize("token", [ST, RT])
def test_late_refresh_cannot_overwrite_newer_same_key_reimport(env, make_access_token, token):
    account_id = seed(env, token)
    imported_at = make_access_token(exp=NOW + 18000, iat=NOW + 1)
    def reimport():
        row, meta = saved(account_id)
        meta["token"] = imported_at
        meta["credential_set"].update(access_token=imported_at, id_token="synthetic-reimport-id",
                                      expires_at=NOW + 18000)
        with store._connect() as conn:
            conn.execute("UPDATE accounts SET refresh_info=?,credential_version=credential_version+1 "
                         "WHERE account_id=?", (json.dumps(meta), account_id))
        globals.refresh_map[row["token"]] = copy.deepcopy(meta)
    env.callback = reimport
    attempt(token)
    _, meta = saved(account_id)
    assert meta["token"] == imported_at, "Late network response overwrote a newer import"
    assert meta["credential_set"]["access_token"] == imported_at
    assert meta["credential_set"]["id_token"] == "synthetic-reimport-id"
    assert globals.refresh_map[token]["token"] != env.new_at


def test_rt_unknown_submission_result_is_durable_and_never_blindly_replayed(env):
    account_id = seed(env)
    env.error = TimeoutError("synthetic response lost after submission")
    attempt(RT)
    assert len(env.calls) == 1
    globals.refresh_map.clear()
    env.now += 86400
    attempt(RT)
    assert len(env.calls) == 1, "A possibly consumed RT was replayed after a cold cache"
    assert maintenance(account_id).get("state") == "refresh_uncertain"


@pytest.mark.parametrize("code", ["invalid_grant", "refresh_token_reused", "revoked"])
def test_permanent_rt_rejection_stops_retry_without_migrating_formal_seat(env, code):
    account_id = seed(env)
    attach_formal_user(account_id, RT)
    env.response = Response({"error": code}, status=400)
    attempt(RT)
    globals.refresh_map.clear()
    env.now += 86400
    attempt(RT)
    assert len(env.calls) == 1, "Permanently rejected credentials must not refresh again"
    assert maintenance(account_id).get("state") == "reauth_required"
    assert not authorization._account_is_usable(saved(account_id)[0]["token"])
    assert_formal_user_preserved(account_id)


@pytest.mark.parametrize("failure", ["network", "challenge", "rate_limit"])
def test_st_transient_failure_has_durable_bounded_backoff_and_keeps_existing_seats(env, monkeypatch, failure):
    account_id = seed(env, ST)
    attach_formal_user(account_id, ST)
    if failure == "network":
        env.error = TimeoutError("synthetic connection timeout")
    elif failure == "challenge":
        env.response = Response(status=403, text="<html>Just a moment...</html>",
                                headers={"content-type": "text/html", "cf-mitigated": "challenge"})
    else:
        env.response = Response(status=429, headers={"retry-after": "120"})
    real_sleep = asyncio.sleep
    async def clock_sleep(delay):
        env.delays.append(delay)
        await real_sleep(0)
    monkeypatch.setattr(asyncio, "sleep", clock_sleep)
    attempt(ST)
    calls = len(env.calls)
    assert 1 <= calls <= refreshToken.CHALLENGE_RETRIES
    attempt(ST)
    assert len(env.calls) == calls, "Backoff must also protect force-refresh callers"
    state = maintenance(account_id)
    assert state.get("state") == "retry_wait"
    assert NOW < state.get("next_retry_at", 0) <= NOW + 600
    if failure == "rate_limit":
        assert state["next_retry_at"] >= NOW + 120
    assert_formal_user_preserved(account_id)


def test_due_runner_refreshes_expiring_healthy_account_and_skips_fresh(env, make_access_token):
    account_id = seed(env, ST)
    fresh = make_access_token(exp=NOW + 20000, account_id="synthetic-fresh-account")
    seed(env, "sess-synthetic-fresh", access=fresh, expiry=NOW + 20000)
    asyncio.run(due_runner()(now=NOW))
    assert len(env.calls) == 1, "Healthy expiring credentials need background renewal"
    assert saved(account_id)[1]["credential_set"]["access_token"] == env.new_at


def test_real_app_start_schedules_and_executes_automatic_maintenance(env, monkeypatch):
    import app  # noqa: F401 -- register app routes before importing API
    from api import chat2api
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from gateway import admin_config

    account_id = seed(env, ST)
    scheduler = AsyncIOScheduler()
    real_start = scheduler.start
    monkeypatch.setattr(scheduler, "start", lambda: real_start(paused=True))
    monkeypatch.setattr(chat2api, "scheduler", scheduler)
    monkeypatch.setattr(chat2api, "initialize_from_env", lambda: None)
    monkeypatch.setattr(admin_config, "load_persisted_config", lambda: None)
    monkeypatch.setattr(chat2api, "scheduled_refresh", False)
    monkeypatch.setattr(chat2api, "enable_session_sticky", False)
    async def run():
        try:
            await chat2api.app_start()
            jobs = [job for job in scheduler.get_jobs()
                    if getattr(job.func, "__module__", "") == "utils.credential_maintenance"]
            assert len(jobs) == 1, "App startup must install the automatic credential tick"
            job = jobs[0]
            assert job.max_instances == 1 and job.coalesce is True
            assert 0 < job.trigger.interval.total_seconds() <= 300
            await job.func(*job.args, **job.kwargs)
        finally:
            if scheduler.running:
                scheduler.shutdown(wait=False)
    asyncio.run(run())
    assert env.calls and saved(account_id)[1]["credential_set"]["access_token"] == env.new_at


CHILD = r'''
import asyncio, json, os, sys
from chatgpt import refreshToken
from utils import globals, store
token, at, count = sys.argv[1:]
store.init_db()
class Response:
    status_code = 200
    headers = {"content-type": "application/json"}
    cookies = {}
    text = json.dumps({"access_token": at, "expires_in": 7200})
    def json(self): return json.loads(self.text)
class Client:
    def __init__(self, **kwargs): pass
    async def post(self, url, **kwargs):
        fd = os.open(count, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        os.write(fd, b"refresh\n")
        os.close(fd)
        await asyncio.sleep(0.35)
        return Response()
    async def close(self): pass
refreshToken.Client = Client
refreshToken.time.time = lambda: 1800000000
print("READY", flush=True)
sys.stdin.readline()
try:
    result = asyncio.run(refreshToken.rt2ac(token, force_refresh=True))
    print("RESULT " + json.dumps({"ok": result == at}), flush=True)
except Exception as exc:
    print("RESULT " + json.dumps({"error": type(exc).__name__}), flush=True)
'''


def test_two_independent_processes_share_one_database_refresh_lease(env, tmp_path):
    account_id = seed(env)
    count = tmp_path / "network-count"
    child_env = {**os.environ, "FLEET_DB_PATH": store._db_path(),
                 "PYTHONPATH": str(ROOT), "PYTHON_DOTENV_DISABLED": "1"}
    children = []
    try:
        for _ in range(2):
            child = subprocess.Popen([sys.executable, "-u", "-c", CHILD, RT, env.new_at, str(count)],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, env=child_env)
            children.append(child)
            # Wait for import and database initialization before opening the
            # two-process barrier; neither child can refresh before GO.
            with selectors.DefaultSelector() as selector:
                selector.register(child.stdout, selectors.EVENT_READ)
                deadline = time.monotonic() + 15
                while True:
                    assert time.monotonic() < deadline, "Child did not reach the refresh barrier"
                    if not selector.select(timeout=1):
                        continue
                    line = child.stdout.readline()
                    assert line, "Child exited before the refresh barrier"
                    if line.strip() == "READY":
                        break
        for child in children:
            child.stdin.write("GO\n")
            child.stdin.flush()
        outputs = []
        for child in children:
            out, err = child.communicate(timeout=15)
            assert child.returncode == 0, err[-2000:]
            outputs.append(out)
        assert count.read_text().splitlines() == ["refresh"], "Two processes submitted the same credential"
        assert any('"ok": true' in out for out in outputs)
        assert saved(account_id)[1]["credential_set"]["access_token"] == env.new_at
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
            child.wait(timeout=5)


def install_frontend_transport(env, monkeypatch, *, before_response=None):
    session_payload = {"accessToken": env.new_at, "account": {"id": "acc-123", "planType": "plus"},
                       "user": {"id": "u-123"}}
    class Jar(dict):
        def set(self, name, value, **kwargs):
            self[name] = value
    class Session:
        def __init__(self, **kwargs):
            self.cookies = Jar()
        def get(self, url, **kwargs):
            env.calls.append(("GET", url, kwargs))
            if url.endswith("/api/auth/session"):
                if before_response:
                    before_response()
                self.cookies.clear()
                self.cookies.set(refreshToken.NEXTAUTH_COOKIE_NAME, "synthetic-frontend-rotated")
                return Response(session_payload, cookies=dict(self.cookies))
            bootstrap = {"authStatus": "logged_in", "session": session_payload}
            return Response(text='<script type="application/json" id="client-bootstrap">'
                            + json.dumps(bootstrap) + '</script>')
        def close(self):
            pass
    monkeypatch.setattr(frontend_sync.cffi_requests, "Session", Session)


def test_real_frontend_refresh_persists_rotated_st_and_at(env, monkeypatch):
    account_id = seed(env, ST)
    install_frontend_transport(env, monkeypatch)
    asyncio.run(frontend_sync.get_frontend_template(ST, env.old_at, {}, refresh=True))
    row, meta = saved(account_id)
    assert row["token"] == "sess-synthetic-frontend-rotated", "SSR refresh bypassed durable ST rotation"
    assert meta["credential_set"]["session_token"] == row["token"]
    assert meta["credential_set"]["access_token"] == env.new_at


def test_frontend_late_result_cannot_publish_after_newer_reimport(env, monkeypatch, make_access_token):
    account_id = seed(env, ST)
    imported_at = make_access_token(exp=NOW + 18000, iat=NOW + 1)
    def reimport():
        _, meta = saved(account_id)
        meta["token"] = imported_at
        meta["credential_set"]["access_token"] = imported_at
        with store._connect() as conn:
            conn.execute("UPDATE accounts SET refresh_info=?,credential_version=credential_version+1 "
                         "WHERE account_id=?", (json.dumps(meta), account_id))
    install_frontend_transport(env, monkeypatch, before_response=reimport)
    try:
        asyncio.run(frontend_sync.get_frontend_template(ST, env.old_at, {}, refresh=True))
    except frontend_sync.FrontendSessionError:
        pass
    assert saved(account_id)[1]["credential_set"]["access_token"] == imported_at
    cached = frontend_sync.get_cached_frontend(ST, env.old_at)
    assert cached is None or cached.get("session", {}).get("accessToken") != env.new_at, (
        "Frontend published a stale result after credential version advanced")


def test_frontend_and_st_entrypoint_share_one_maintenance_lease(env, monkeypatch):
    account_id = seed(env, ST)
    entered, release = threading.Event(), threading.Event()
    def hold_response():
        entered.set()
        assert release.wait(timeout=5), "Test transport response was not released"
    install_frontend_transport(env, monkeypatch, before_response=hold_response)
    async def run():
        front = asyncio.create_task(frontend_sync.get_frontend_template(ST, env.old_at, {}, refresh=True))
        tasks = [front]
        try:
            assert await asyncio.to_thread(entered.wait, 3), "Frontend never submitted session maintenance"
            tasks.append(asyncio.create_task(refreshToken.sess2ac(ST, force_refresh=True)))
            # Keep the first network response in flight while the second real
            # entrypoint checks its durable lease. No clock/lease is mocked.
            await asyncio.sleep(0.1)
        finally:
            release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
        assert not isinstance(results[0], BaseException), results[0]
    asyncio.run(run())
    session_calls = [call for call in env.calls if call[1].endswith("/api/auth/session")]
    assert len(session_calls) == 1, "Frontend and ST refresh used independent maintenance locks"
    assert saved(account_id)[1]["credential_set"]["access_token"] == env.new_at
