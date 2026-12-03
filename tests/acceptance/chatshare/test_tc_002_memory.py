"""Legacy settings adapter coverage. Since 2026-09-24 it is not scheduled or an admission gate."""
"""TC-002: account preparation must prove memory off; mirror users cannot undo it.

All credentials are synthetic; Client is replaced and the database is temporary.
The legacy fixture only claims the sunshine/moonshine settings surface evidenced
by official JS. Modern m3m is backed by the observed PATCH plus read-back
protocol; merely finding false m3m fields is not proof that this control works.
This is an automated policy slice, not evidence that every real account supports
either adapter. Token-rotation coverage and real-account checks remain separate.
"""
import asyncio
import copy
import json
import sqlite3
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse

from utils import configs, fleet_health, globals, store
from chatgpt import authorization

TOKEN = "synthetic-memory-policy-account"
ACCOUNT_ID = "synthetic-memory-workspace"
USER_ID = "synthetic-memory-owner"
OFF = {"settings": {"sunshine": False, "moonshine": False}}
ON = {"settings": {"sunshine": True, "moonshine": True}}
MODERN_OFF = {"settings": {"sunshine": False, "moonshine": False, "m3m": False,
                           "m3m_opted_out": False,
                           "hive_referenced_in_internal_knowledge": False}}


class Response:
    def __init__(self, body, status=200, content_type="application/json"):
        self.status_code = status
        self.headers = {"Content-Type": content_type}
        self.body = copy.deepcopy(body)
        self.text = json.dumps(body)

    def json(self):
        return copy.deepcopy(self.body)


class Upstream:
    def __init__(self):
        self.calls = []
        self.settings = copy.deepcopy(ON)
        self.read_response = None
        self.read_responses = []
        self.patch_status = 200
        self.ignore_patch = False
        self.read_error = None
        self.modern_supported = False

    async def send(self, method, url, **kwargs):
        parsed = urlsplit(str(url))
        query = parse_qs(parsed.query)
        for key, value in (kwargs.get("params") or {}).items():
            query[key] = [str(value).lower() if isinstance(value, bool) else str(value)]
        self.calls.append({"method": method, "path": parsed.path,
                           "query": query, "headers": kwargs.get("headers", {}),
                           "json": kwargs.get("json")})
        if method == "GET" and parsed.path == "/backend-api/me":
            return Response({"id": USER_ID})
        if method == "POST" and parsed.path == "/backend-api/conversation/init":
            return Response({"limits_progress": []})
        if method == "GET" and parsed.path == "/backend-api/settings/user":
            if self.read_error:
                raise self.read_error
            if self.read_responses:
                return self.read_responses.pop(0)
            return self.read_response or Response(self.settings)
        if method == "PATCH" and parsed.path == "/backend-api/settings/account_user_setting":
            feature = query.get("feature", [None])[0]
            value = query.get("value", [None])[0]
            if self.patch_status != 200:
                return Response({"detail": {"code": "immutable-setting"}}, self.patch_status)
            if self.modern_supported:
                if feature in {"sunshine", "moonshine"}:
                    return Response({"detail": {"code": "immutable-setting"}}, 403)
                supported = {"m3m"}
            else:
                supported = {"sunshine", "moonshine"}
            if feature not in supported or value != "false":
                return Response({"detail": "unsupported synthetic mutation"}, 422)
            if not self.ignore_patch:
                self.settings["settings"][feature] = False
            return Response({"ok": True})
        raise AssertionError(f"Unexpected fake upstream call: {method} {parsed.path}")

    def memory_calls(self):
        return [call for call in self.calls if "/settings/" in call["path"]]


@pytest.fixture
def policy_env(db, monkeypatch, make_access_token):
    upstream = Upstream()

    class Client:
        def __init__(self, **kwargs):
            pass

        async def get(self, url, **kwargs):
            return await upstream.send("GET", url, **kwargs)

        async def post(self, url, **kwargs):
            return await upstream.send("POST", url, **kwargs)

        async def patch(self, url, **kwargs):
            return await upstream.send("PATCH", url, **kwargs)

        async def close(self):
            pass

        async def discard(self):
            pass

    async def verify(_):
        return make_access_token(account_id=ACCOUNT_ID, user_id=USER_ID)

    monkeypatch.setattr(fleet_health, "Client", Client)
    monkeypatch.setattr(fleet_health, "verify_token", verify)
    monkeypatch.setattr(fleet_health, "get_bound_proxy", lambda _: None)
    monkeypatch.setattr(fleet_health, "_PACING_SECONDS", 0)
    monkeypatch.setattr(configs, "chatgpt_base_url_list", ["https://memory.test.invalid"])
    monkeypatch.setattr(configs, "proxy_url_list", [])
    monkeypatch.setattr(globals, "token_list", [TOKEN])
    monkeypatch.setattr(globals, "error_token_list", [])
    monkeypatch.setattr(globals, "antiban_dead_tokens", set())
    monkeypatch.setattr(globals, "seed_map", {"existing-user": {"token": TOKEN, "conversations": []}})
    store.upsert_account(TOKEN, status="healthy", plan_type="plus", token_type="access_token")
    fleet_health.reset_recovery_state()
    yield upstream
    fleet_health.reset_recovery_state()


def persisted_policy():
    # New connection, no use of process-local health caches as persistence proof.
    with sqlite3.connect(store._DB_PATH) as connection:
        row = connection.execute(
            "SELECT payload FROM account_probe_dimensions WHERE token=?", (TOKEN,)).fetchone()
    payload = json.loads(row[0]) if row else {}
    return payload, payload.get("dimensions", {}).get("memory_policy", {})


async def test_tc_002_preparation_closes_both_legacy_controls_then_reads_back(policy_env):
    await fleet_health._maintain_memory_policy(TOKEN)
    calls = policy_env.memory_calls()
    assert calls, "healthy identity alone must not qualify shared memory policy"
    assert calls[0]["method"] == "GET"
    assert calls[-1]["method"] == "GET", "PATCH acknowledgment is not read-back proof"
    patches = [call for call in calls if call["method"] == "PATCH"]
    assert {call["query"].get("feature", [None])[0] for call in patches} == {"sunshine", "moonshine"}
    assert all(call["query"].get("value") == ["false"] and call["json"] is None for call in patches)
    assert policy_env.settings == OFF


async def test_tc_002_policy_readback_uses_workspace_scope_and_no_cache(policy_env):
    await fleet_health._maintain_memory_policy(TOKEN)
    calls = policy_env.memory_calls()
    assert len([call for call in calls if call["method"] == "GET"]) >= 2
    for call in calls:
        headers = {key.lower(): value for key, value in call["headers"].items()}
        assert headers.get("chatgpt-account-id") == ACCOUNT_ID
        assert headers.get("authorization", "").startswith("Bearer ")
    headers = {key.lower(): value for key, value in calls[-1]["headers"].items()}
    assert "no-cache" in headers.get("cache-control", "") or "no-store" in headers.get("cache-control", "")


async def test_tc_002_verified_off_and_timestamp_survive_new_connection(policy_env):
    await fleet_health._maintain_memory_policy(TOKEN)
    fleet_health.reset_recovery_state()
    payload, policy = persisted_policy()
    assert policy.get("status") == "ok"
    assert policy.get("settings") == OFF["settings"]
    assert isinstance(payload.get("checked_at"), int) and payload["checked_at"] > 0
    assert authorization._pick_healthy_account(plan_types=["plus"]) == TOKEN


async def test_tc_002_already_off_is_verified_without_redundant_patch(policy_env):
    policy_env.settings = copy.deepcopy(OFF)
    await fleet_health._maintain_memory_policy(TOKEN)
    assert policy_env.memory_calls(), "must read actual settings, not synthesize off"
    assert not any(call["method"] == "PATCH" for call in policy_env.calls)
    assert persisted_policy()[1].get("status") == "ok"


@pytest.mark.parametrize("initially_enabled", [True, False])
async def test_tc_002_modern_control_requires_accepted_patch_and_off_readback(policy_env, initially_enabled):
    policy_env.modern_supported = True
    policy_env.settings = copy.deepcopy(MODERN_OFF)
    policy_env.settings["settings"]["m3m"] = initially_enabled
    await fleet_health._maintain_memory_policy(TOKEN)
    calls = policy_env.memory_calls()
    assert calls and calls[0]["method"] == "GET" and calls[-1]["method"] == "GET"
    patches = [call for call in calls if call["method"] == "PATCH"]
    assert any(call["query"].get("feature") == ["m3m"] and
               call["query"].get("value") == ["false"] and call["json"] is None
               for call in patches), "even false modern fields need a working verified control"
    assert not any(call["query"].get("feature") in (["sunshine"], ["moonshine"])
                   for call in patches), "modern controls must not use immutable legacy switches"
    for call in calls:
        headers = {key.lower(): value for key, value in call["headers"].items()}
        assert headers.get("chatgpt-account-id") == ACCOUNT_ID
    headers = {key.lower(): value for key, value in calls[-1]["headers"].items()}
    assert "no-cache" in headers.get("cache-control", "") or "no-store" in headers.get("cache-control", "")
    assert policy_env.settings["settings"]["m3m"] is False
    fleet_health.reset_recovery_state()
    payload, policy = persisted_policy()
    assert policy.get("status") == "ok"
    assert policy.get("settings", {}).get("m3m") is False
    assert isinstance(payload.get("checked_at"), int) and payload["checked_at"] > 0
    assert authorization._pick_healthy_account(plan_types=["plus"]) == TOKEN


@pytest.mark.parametrize("failure", ["write_rejected", "readback_on", "readback_missing", "readback_string"])
async def test_tc_002_modern_policy_cannot_qualify_without_proven_off(policy_env, failure):
    policy_env.modern_supported = True
    policy_env.settings = copy.deepcopy(MODERN_OFF)
    policy_env.settings["settings"]["m3m"] = True
    if failure == "write_rejected":
        policy_env.patch_status = 403
    elif failure == "readback_on":
        policy_env.ignore_patch = True
    else:
        readback = copy.deepcopy(MODERN_OFF)
        if failure == "readback_missing":
            readback["settings"].pop("m3m")
        else:
            readback["settings"]["m3m"] = "false"
        policy_env.read_responses = [Response(policy_env.settings), Response(readback)]
    await fleet_health._maintain_memory_policy(TOKEN)
    assert authorization._pick_healthy_account(plan_types=["plus"]) == TOKEN
    assert persisted_policy()[1].get("status") in {"unknown", "failed"}
    assert store.get_account(TOKEN)["status"] == "healthy"
    assert globals.seed_map["existing-user"]["token"] == TOKEN


@pytest.mark.parametrize("failure", ["immutable", "still_on", "html", "timeout", "unknown_modern", "missing", "string_false"])
async def test_tc_002_unverified_legacy_policy_does_not_gate_supply(policy_env, failure):
    if failure == "immutable":
        policy_env.patch_status = 403
    elif failure == "still_on":
        policy_env.ignore_patch = True
    elif failure == "html":
        policy_env.read_response = Response("<html>challenge</html>", content_type="text/html")
    elif failure == "timeout":
        policy_env.read_error = TimeoutError("synthetic timeout")
    elif failure == "unknown_modern":
        policy_env.settings = {"settings": {"sunshine": False, "moonshine": False, "m3m": False, "m3m_opted_out": False}}
    elif failure == "missing":
        policy_env.settings = {"settings": {"sunshine": False}}
    else:
        policy_env.settings = {"settings": {"sunshine": "false", "moonshine": "false"}}
    await fleet_health._maintain_memory_policy(TOKEN)
    assert authorization._pick_healthy_account(plan_types=["plus"]) == TOKEN, failure
    assert authorization._pick_healthy_account() == TOKEN, "unscoped fallback cannot bypass the policy"
    assert store.get_account(TOKEN)["status"] == "healthy", "memory policy is separate from credential health"
    assert persisted_policy()[1].get("status") in {"unknown", "failed"}
    assert globals.seed_map["existing-user"]["token"] == TOKEN, "failure is not permission to swap a user's account"


def test_tc_002_no_policy_evidence_still_allows_healthy_supply(policy_env):
    assert authorization._pick_healthy_account(plan_types=["plus"]) == TOKEN


async def test_tc_002_maintenance_rechecks_after_process_cache_reset(policy_env):
    policy_env.settings = copy.deepcopy(OFF)
    await fleet_health._maintain_memory_policy(TOKEN)
    fleet_health.reset_recovery_state()
    policy_env.calls.clear()
    policy_env.settings = copy.deepcopy(ON)
    await fleet_health._maintain_memory_policy(TOKEN)
    assert policy_env.settings == OFF, "an earlier off verdict is not permanent proof"
    assert persisted_policy()[1].get("status") == "ok"


@pytest.mark.parametrize("readback", [Response({"settings": {}}), Response("challenge", content_type="text/html")])
async def test_tc_002_patch_ack_without_valid_readback_is_not_success(policy_env, readback):
    policy_env.read_responses = [Response(ON), readback]
    await fleet_health._maintain_memory_policy(TOKEN)
    assert authorization._pick_healthy_account(plan_types=["plus"]) == TOKEN
    assert persisted_policy()[1].get("status") in {"unknown", "failed"}


async def test_tc_002_legacy_policy_failure_does_not_change_supply_or_binding(policy_env):
    policy_env.settings = copy.deepcopy(OFF)
    await fleet_health._maintain_memory_policy(TOKEN)
    assert authorization._pick_healthy_account(plan_types=["plus"]) == TOKEN
    policy_env.settings = copy.deepcopy(ON)
    policy_env.patch_status = 403
    await fleet_health._maintain_memory_policy(TOKEN)
    assert authorization._pick_healthy_account(plan_types=["plus"]) == TOKEN
    assert persisted_policy()[1].get("status") in {"unknown", "failed"}
    assert globals.seed_map["existing-user"]["token"] == TOKEN
    assert store.get_account(TOKEN)["status"] == "healthy"


async def test_tc_002_preparation_does_not_delete_history_or_fake_temporary_chat(policy_env):
    store.upsert_conversation("owned-conversation", "existing-user", TOKEN, "keep me", "2026-09-17", "2026-09-17")
    await fleet_health._maintain_memory_policy(TOKEN)
    assert store.list_seed_conversations("existing-user")
    assert not any(call["method"] == "DELETE" or "clear_account_user_memory" in call["path"] for call in policy_env.calls)
    assert not any("history_and_training_disabled" in json.dumps(call) for call in policy_env.calls)


def _saas_customer(seed, *, bound="", status="frozen"):
    now = int(time.time())
    email = f"{seed}@example.test"
    with store._connect() as connection:
        connection.execute(
            "INSERT INTO users(seed, plan_type, current_account, status, created_at, updated_at) "
            "VALUES (?, 'plus', ?, ?, ?, ?)", (seed, bound, status, now, now))
        connection.execute(
            "INSERT INTO user_auth(email, seed, status, created_at, updated_at) "
            "VALUES (?, ?, 'active', ?, ?)", (email, seed, now, now))
        connection.execute(
            "INSERT INTO orders(order_id, email, tier_id, amount, status, expires_at, created_at, updated_at) "
            "VALUES (?, ?, 'plus-shared-1m', '1000', 'paid', ?, ?, ?)",
            (f"order-{seed}", email, now + 86400, now, now))
    return now


@pytest.mark.parametrize("operation", ["route", "activate"])
@pytest.mark.parametrize("evidence", ["missing", "failed"])
async def test_tc_002_saas_new_allocation_does_not_require_memory_evidence(policy_env, operation, evidence):
    from utils.seed_lifecycle import LifecycleDenied, activate_seed, route_seed

    now = _saas_customer("new-saas-customer")
    if evidence == "failed":
        policy_env.patch_status = 403
        await fleet_health._maintain_memory_policy(TOKEN)
    if operation == "route":
        route_seed("new-saas-customer", 3, now=now)
    else:
        activate_seed("new-saas-customer", TOKEN, 3, now=now)
    assert store.get_user("new-saas-customer")["current_account"] == TOKEN



@pytest.mark.parametrize("operation", ["route", "activate"])
async def test_tc_002_saas_verified_modern_account_can_be_allocated(policy_env, operation):
    from utils.seed_lifecycle import activate_seed, route_seed

    now = _saas_customer("qualified-saas-customer")
    policy_env.modern_supported = True
    policy_env.settings = copy.deepcopy(MODERN_OFF)
    await fleet_health._maintain_memory_policy(TOKEN)
    assert persisted_policy()[1].get("status") == "ok"
    if operation == "route":
        assert route_seed("qualified-saas-customer", 3, now=now) == TOKEN
    else:
        assert activate_seed("qualified-saas-customer", TOKEN, 3, now=now) == ("active", "plus")
    assert store.get_user("qualified-saas-customer")["current_account"] == TOKEN


@pytest.mark.parametrize("operation", ["route", "activate"])
async def test_tc_002_saas_policy_failure_never_migrates_existing_healthy_binding(policy_env, operation):
    from utils.seed_lifecycle import LifecycleDenied, activate_seed, route_seed

    seed = "bound-saas-customer"
    now = _saas_customer(seed, bound=TOKEN, status="active")
    globals.seed_map[seed] = {"token": TOKEN, "status": "active", "plan_type": "plus", "conversations": []}
    alternative = "synthetic-alternative-account"
    store.upsert_account(alternative, status="healthy", plan_type="plus")
    store.set_probe_dimensions(alternative, json.dumps({
        "checked_at": now, "dimensions": {"memory_policy": {
            "status": "ok", "reason": "ok", "settings": OFF["settings"]}}}), now)
    policy_env.patch_status = 403
    await fleet_health._maintain_memory_policy(TOKEN)
    try:
        if operation == "route":
            route_seed(seed, 3, now=now)
        else:
            activate_seed(seed, alternative, 3, now=now)
    except LifecycleDenied:
        # Denying use until the policy is repaired is permitted; moving the user
        # to a different account without administrator confirmation is not.
        pass
    assert store.get_account(TOKEN)["status"] == "healthy"
    assert store.get_user(seed)["current_account"] == TOKEN
    assert globals.seed_map[seed]["token"] == TOKEN


@pytest.fixture
def mirror(monkeypatch):
    import gateway.backend as backend
    forwarded = []

    async def proxy(request, path):
        forwarded.append((request.method, path, str(request.url.query)))
        return JSONResponse({"ok": True})

    monkeypatch.setattr(backend, "chatgpt_reverse_proxy", proxy)
    monkeypatch.setattr(globals, "seed_map", {"shared-user": {"token": TOKEN, "conversations": []}})

    async def call(prefix, *, method="PATCH", feature="sunshine", value="true", endpoint="account_user_setting"):
        path = f"{prefix}/settings/{endpoint}"
        query = urlencode({"feature": feature, "value": value}) if method != "GET" else ""
        sent = False

        async def receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await asyncio.Future()

        request = Request({"type": "http", "http_version": "1.1", "method": method,
                           "scheme": "http", "path": "/" + path, "raw_path": ("/" + path).encode(),
                           "query_string": query.encode(), "headers": [(b"cookie", b"token=shared-user")],
                           "client": ("127.0.0.1", 1), "server": ("testserver", 80)}, receive)
        try:
            response = await backend.reverse_proxy(request, path)
            return response.status_code
        except HTTPException as exc:
            return exc.status_code

    return call, forwarded


@pytest.mark.parametrize("prefix", ["backend-api", "backend-alt"])
@pytest.mark.parametrize("feature", ["sunshine", "moonshine", "m3m"])
async def test_tc_002_mirror_cannot_reenable_memory_before_egress(mirror, prefix, feature):
    call, forwarded = mirror
    assert await call(prefix, feature=feature) == 403
    assert forwarded == [], "reject before touching the shared upstream settings"


@pytest.mark.parametrize("prefix", ["backend-api", "backend-alt"])
async def test_tc_002_real_settings_reads_are_not_blanket_blocked(mirror, prefix):
    call, forwarded = mirror
    assert await call(prefix, method="GET", endpoint="user") == 200
    assert len(forwarded) == 1


@pytest.mark.parametrize("prefix", ["backend-api", "backend-alt"])
async def test_tc_002_unrelated_setting_is_not_blanket_blocked(mirror, prefix):
    call, forwarded = mirror
    assert await call(prefix, feature="theme", value="dark") == 200
    assert len(forwarded) == 1
