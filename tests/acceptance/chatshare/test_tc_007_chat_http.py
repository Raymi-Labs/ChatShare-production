"""TC-007 four-hop HTTP exchange using real handlers, auth and SQLite core.

Production /chat routes are mounted without background lifespan or the unrelated
upstream proxy. No chat_sessions function or website-auth predicate is mocked.
This proves HTTP exchange behavior, not browser cookie enforcement, gateway
bootstrap/Origin checks, connector authorization or WS revocation.
"""
from __future__ import annotations

import importlib
from http.cookies import SimpleCookie
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.parse import parse_qs, urlencode, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from test_memory_fixture_support import prepared_memory_off

import app
from gateway import user
from utils import chat_sessions, configs, entitlement_store, store

NOW = 1_800_000_000
WEBSITE = "https://chatshare.test"
ORIGINS = {"plus": "https://plus.chatshare.test", "pro": "https://pro.chatshare.test"}
HOSTS = {tier: urlsplit(origin).netloc for tier, origin in ORIGINS.items()}
EMAIL, SID = "http-owner@example.test", "http-device-one"
FLOW, CHAT = "__Host-chatshare-flow", "__Host-chatshare-session"
ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def isolated(db, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW)
    monkeypatch.setattr(configs, "chat_website_origin", WEBSITE, raising=False)
    monkeypatch.setattr(configs, "chat_origins", dict(ORIGINS), raising=False)
    monkeypatch.setattr(configs, "chat_hosts", dict(HOSTS), raising=False)
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 3)
    store.create_user_with_trial(EMAIL, password_hash="synthetic", seed="http-owner-seed",
                                 status="active", trial_tier="plus", trial_total=3)
    assert store.create_user_session(SID, EMAIL, now=NOW, expires_at=NOW + 3600)


@pytest.fixture
def client():
    # Existing conftest disables the upstream gateway. Import the entry module
    # if implemented, then use its actual production-registered HTTP handlers.
    if importlib.util.find_spec("gateway.chat_entry") is not None:
        importlib.import_module("gateway.chat_entry")
    surface = FastAPI()
    surface.router.routes.extend(route for route in app.app.routes
                                 if isinstance(route, APIRoute) and route.path.startswith("/chat/"))
    with TestClient(surface, base_url=WEBSITE, raise_server_exceptions=False,
                    follow_redirects=False) as browser:
        browser.cookies.set(configs.user_session_cookie, user._issue_session(EMAIL, sid=SID),
                            domain="chatshare.test", path="/")
        yield browser


def paid(tier="plus"):
    token = "synthetic-http-upstream-" + tier
    store.upsert_account(token, status="healthy", plan_type=tier)
    prepared_memory_off(token, now=NOW)
    store.create_order("http-paid-" + tier, EMAIL, tier + "-shared-1m", "100")
    assert store.activate_order("http-paid-" + tier, NOW + 1800)
    rows = entitlement_store.sync_user_entitlements(EMAIL, now=NOW)["entitlements"]
    return next(row for row in rows if row["tier"] == tier)


def private_response(response):
    assert "no-store" in response.headers.get("cache-control", "").lower()
    assert response.headers.get("referrer-policy", "").lower() == "no-referrer"


def redirect(response, origin, path):
    assert response.status_code == 303, response.text[:300]
    private_response(response)
    location = response.headers["location"]
    parsed = urlsplit(location)
    assert f"{parsed.scheme}://{parsed.netloc}" == origin
    assert parsed.path == path
    assert not parsed.fragment
    return location


def response_cookie(response, name):
    for raw in response.headers.get_list("set-cookie"):
        values = SimpleCookie()
        values.load(raw)
        if name in values:
            return values[name]
    pytest.fail(f"Missing {name} cookie")


def secure_host_cookie(cookie):
    assert cookie["secure"] and cookie["httponly"]
    assert cookie["samesite"].lower() == "lax"
    assert cookie["path"] == "/"
    assert not cookie["domain"], "chat/flow cookies must be host-only"


def to_authorize(client, entitlement, *, headers=None):
    eid, tier = entitlement["entitlement_id"], entitlement["tier"]
    entered = client.get(WEBSITE + "/chat/enter/" + eid, headers=headers or {})
    start_url = redirect(entered, ORIGINS[tier], "/chat/start")
    assert parse_qs(urlsplit(start_url).query)["entitlement_id"] == [eid]
    started = client.get(start_url)
    authorize_url = redirect(started, WEBSITE, "/chat/authorize")
    flow = response_cookie(started, FLOW)
    secure_host_cookie(flow)
    assert int(flow["max-age"]) == 60
    assert len(flow.value) >= 32
    values = parse_qs(urlsplit(authorize_url).query)
    assert values["entitlement_id"] == [eid]
    assert values["target_host"] == [HOSTS[tier]]
    assert values["nonce"] == [flow.value]
    return authorize_url, flow.value


def to_consume(client, entitlement):
    url, nonce = to_authorize(client, entitlement)
    authorized = client.get(url)
    consume_url = redirect(authorized, ORIGINS[entitlement["tier"]], "/chat/consume")
    query = parse_qs(urlsplit(consume_url).query)
    assert set(query) == {"code"}
    assert len(query["code"][0]) >= 32
    return consume_url, nonce


def finish(client, entitlement):
    consume_url, _ = to_consume(client, entitlement)
    consumed = client.get(consume_url)
    clean = redirect(consumed, ORIGINS[entitlement["tier"]], "/")
    assert not urlsplit(clean).query
    session_cookie = response_cookie(consumed, CHAT)
    secure_host_cookie(session_cookie)
    assert len(session_cookie.value) >= 32
    assert response_cookie(consumed, FLOW)["max-age"] == "0"
    return session_cookie.value, consume_url


def rejected(response):
    assert response.status_code in {400, 401, 403, 404, 409}, response.text[:300]
    private_response(response)
    assert all(CHAT + "=" not in value for value in response.headers.get_list("set-cookie"))


def test_tc_007_four_http_hops_activate_and_exchange_without_seed_or_upstream_secret(client):
    entitlement = paid()
    assert entitlement["status"] == "pending_activation"
    before = store.get_trial_grant(EMAIL)
    secret, consume_url = finish(client, entitlement)
    context = chat_sessions.authorize_session(secret, HOSTS["plus"], now=NOW)
    assert context["entitlement_id"] == entitlement["entitlement_id"]
    assert context["account_id"] == store.get_account("synthetic-http-upstream-plus")["account_id"]
    assert "http-owner-seed" not in consume_url and "synthetic-http-upstream" not in consume_url
    assert store.get_trial_grant(EMAIL) == before
    assert store.count_open_trial_reservations(EMAIL) == 0


def test_tc_007_two_tiers_set_distinct_host_only_chat_cookies(client):
    plus, pro = paid(), paid("pro")
    plus_secret, _ = finish(client, plus)
    pro_secret, _ = finish(client, pro)
    assert plus_secret != pro_secret
    jar = [cookie for cookie in client.cookies.jar if cookie.name == CHAT]
    assert {cookie.domain for cookie in jar} == set(HOSTS.values())
    assert all(not cookie.domain_specified for cookie in jar)
    assert chat_sessions.authorize_session(plus_secret, HOSTS["plus"], now=NOW)["entitlement_id"] == plus["entitlement_id"]
    assert chat_sessions.authorize_session(pro_secret, HOSTS["pro"], now=NOW)["entitlement_id"] == pro["entitlement_id"]


def test_tc_007_consumed_http_code_cannot_be_replayed(client):
    _, url = finish(client, paid())
    rejected(client.get(url))


@pytest.mark.parametrize("tampering", ["missing", "wrong", "other_host"])
def test_tc_007_http_consume_requires_matching_target_flow(client, tampering):
    url, nonce = to_consume(client, paid())
    if tampering == "other_host":
        url = url.replace(ORIGINS["plus"], ORIGINS["pro"])
        cookie = FLOW + "=" + nonce
    else:
        cookie = "" if tampering == "missing" else FLOW + "=another-browser-flow"
    rejected(client.get(url, headers={"cookie": cookie}))


def test_tc_007_registered_sid_revoked_before_http_consume_is_rejected(client):
    url, _ = to_consume(client, paid())
    assert store.revoke_user_session(SID, email=EMAIL, now=NOW)
    rejected(client.get(url))


def test_tc_007_legacy_website_cookie_without_sid_cannot_issue_exchange(client):
    entitlement = paid()
    client.cookies.set(configs.user_session_cookie, user._issue_session(EMAIL),
                       domain="chatshare.test", path="/")
    response = client.get(WEBSITE + "/chat/enter/" + entitlement["entitlement_id"])
    if response.status_code == 303:
        private_response(response)
        target = urlsplit(response.headers["location"])
        assert target.path == "/signin"
        assert not target.netloc or target.netloc == "chatshare.test"
    else:
        rejected(response)


def test_tc_007_other_user_cannot_enter_owned_entitlement(client):
    entitlement = paid()
    store.create_user_with_trial("other@example.test", password_hash="synthetic", seed="other-http-seed",
                                 status="active", trial_tier="plus", trial_total=3)
    assert store.create_user_session("other-device", "other@example.test", now=NOW, expires_at=NOW + 3600)
    client.cookies.set(configs.user_session_cookie, user._issue_session("other@example.test", sid="other-device"),
                       domain="chatshare.test", path="/")
    rejected(client.get(WEBSITE + "/chat/enter/" + entitlement["entitlement_id"]))


def test_tc_007_forwarded_headers_cannot_control_exchange_destination(client):
    url, _ = to_authorize(client, paid(), headers={
        "x-forwarded-host": "attacker.test", "x-forwarded-proto": "http",
        "forwarded": "host=attacker.test;proto=http",
    })
    response = client.get(url, headers={"x-forwarded-host": "attacker.test"})
    redirect(response, ORIGINS["plus"], "/chat/consume")


@pytest.mark.parametrize("host", ["plus.chatshare.test.attacker.test", HOSTS["pro"], "plus.chatshare.test:8443"])
def test_tc_007_authorize_does_not_trust_arbitrary_target_host(client, host):
    entitlement = paid()
    url, _ = to_authorize(client, entitlement)
    parsed = urlsplit(url)
    values = {key: entries[0] for key, entries in parse_qs(parsed.query).items()}
    values["target_host"] = host
    rejected(client.get(WEBSITE + "/chat/authorize?" + urlencode(values)))


def test_tc_007_http_code_expires_at_sixty_seconds(client, monkeypatch):
    url, _ = to_consume(client, paid())
    monkeypatch.setattr(time, "time", lambda: NOW + 60)
    rejected(client.get(url))


def test_tc_007_chat_start_requires_configured_chat_host(client):
    entitlement = paid()
    rejected(client.get(WEBSITE + "/chat/start?" + urlencode({"entitlement_id": entitlement["entitlement_id"]})))


def test_tc_007_website_authorize_is_not_served_on_chat_host(client):
    url, _ = to_authorize(client, paid())
    rejected(client.get(url.replace(WEBSITE, ORIGINS["plus"])))


def test_tc_007_gateway_enabled_app_registers_all_exchange_routes(tmp_path):
    # Import only the actual entry point in a fresh process. Importing a dead
    # module manually in the HTTP surface must not hide missing production wiring.
    script = """
import json
import app
paths = [route.path for route in app.app.routes if 'GET' in getattr(route, 'methods', set())]
print(json.dumps(paths), flush=True)
"""
    runtime = tmp_path / "runtime"
    runtime.mkdir()
    (runtime / "templates").symlink_to(ROOT / "templates", target_is_directory=True)
    (runtime / "static").symlink_to(ROOT / "static", target_is_directory=True)
    (runtime / "version.txt").write_text("1.8.8-test\n")
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=30, cwd=runtime,
        env={**os.environ, "ENABLE_GATEWAY": "true", "PYTHON_DOTENV_DISABLED": "1",
             "FLEET_DB_PATH": store._db_path(), "PYTHONPATH": str(ROOT)},
    )
    assert result.returncode == 0, result.stderr[-2000:]
    paths = json.loads(result.stdout.strip().splitlines()[-1])
    assert {"/chat/enter/{entitlement_id}", "/chat/start", "/chat/authorize", "/chat/consume"} <= set(paths)
