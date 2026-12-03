"""Proxy failover contract for account qualification and health checks."""
from __future__ import annotations

import base64
import json
import time
from types import SimpleNamespace

import pytest

from utils import configs, fleet_health


TOKEN = "failover-token"
USER_ID = "failover-user"
ACCOUNT_ID = "failover-account"
BAD = "http://proxy-bad.test:8080"
GOOD = "http://proxy-good.test:8080"


def _token():
    claims = {
        "exp": int(time.time()) + 3600,
        "https://api.openai.com/auth": {
            "chatgpt_user_id": USER_ID,
            "chatgpt_account_id": ACCOUNT_ID,
        },
    }
    enc = lambda value: base64.urlsafe_b64encode(
        json.dumps(value, separators=(",", ":")).encode()
    ).rstrip(b"=").decode()
    return f"{enc({'alg': 'HS256'})}.{enc(claims)}.sig"


class _Response:
    def __init__(self, status=200, body=None, content_type="application/json", text=""):
        self.status_code = status
        self.headers = {"Content-Type": content_type}
        self._body = body
        self.text = text

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class _Client:
    instances = []

    def __init__(self, proxy=None, **_kwargs):
        self.proxy = proxy
        self.closed = 0
        self.discarded = 0
        type(self).instances.append(self)

    async def get(self, url, **_kwargs):
        if self.proxy == BAD:
            raise ConnectionResetError("synthetic proxy failure")
        if "/backend-api/me" in url:
            return _Response(body={"id": USER_ID})
        return _Response(body={"ok": True})

    async def post(self, url, **_kwargs):
        if self.proxy == BAD:
            raise ConnectionResetError("synthetic proxy failure")
        return _Response(body={"limits_progress": []})

    async def close(self):
        self.closed += 1

    async def discard(self):
        self.discarded += 1


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(fleet_health, "Client", _Client)
    async def verify(_token_value):
        return _token()

    monkeypatch.setattr(fleet_health, "verify_token", verify)
    monkeypatch.setattr(fleet_health, "get_bound_proxy", lambda token: BAD)
    monkeypatch.setattr(configs, "chatgpt_base_url_list", ["https://upstream.test"])
    monkeypatch.setattr(configs, "proxy_url_list", [BAD, GOOD])
    monkeypatch.setattr(fleet_health.store, "get_account", lambda token: {"status": "healthy"})
    monkeypatch.setattr(fleet_health, "_PACING_SECONDS", 0)
    fleet_health.reset_recovery_state()
    _Client.instances = []
    yield
    fleet_health.reset_recovery_state()


async def test_network_error_retries_healthy_exit(monkeypatch):
    persisted = []

    async def remember(token, proxy):
        persisted.append((token, proxy))

    monkeypatch.setattr(fleet_health, "_persist_successful_proxy", remember)
    status, reason = await fleet_health.check_account_detail(TOKEN)

    assert (status, reason) == ("healthy", fleet_health.REASON_OK)
    assert [client.proxy for client in _Client.instances] == [BAD, GOOD]
    assert persisted == [(TOKEN, GOOD)]
    assert _Client.instances[0].discarded == 1


async def test_all_exit_failures_remain_network_error(monkeypatch):
    class _AlwaysBad(_Client):
        async def get(self, url, **kwargs):
            raise ConnectionResetError("synthetic proxy failure")

        async def post(self, url, **kwargs):
            raise ConnectionResetError("synthetic proxy failure")

    monkeypatch.setattr(fleet_health, "Client", _AlwaysBad)
    status, reason = await fleet_health.check_account_detail(TOKEN)
    assert (status, reason) == ("unhealthy", fleet_health.REASON_NETWORK_ERROR)


async def test_credential_auth_failure_does_not_fail_over(monkeypatch):
    class _Unauthorized(_Client):
        async def get(self, url, **kwargs):
            return _Response(status=401, body={"detail": "unauthorized"})

    monkeypatch.setattr(fleet_health, "Client", _Unauthorized)
    status, reason = await fleet_health.check_account_detail(TOKEN)
    assert (status, reason) == ("unhealthy", fleet_health.REASON_UNAUTHORIZED)
    assert [client.proxy for client in _Unauthorized.instances] == [BAD]


async def test_challenge_on_one_exit_retries_another(monkeypatch):
    class _Challenge(_Client):
        async def get(self, url, **kwargs):
            if self.proxy == BAD and "/backend-api/me" in url:
                return _Response(status=403, content_type="text/html", text="challenge")
            return await super().get(url, **kwargs)

    monkeypatch.setattr(fleet_health, "Client", _Challenge)
    status, reason = await fleet_health.check_account_detail(TOKEN)
    assert (status, reason) == ("healthy", fleet_health.REASON_OK)
    assert [client.proxy for client in _Challenge.instances] == [BAD, GOOD]


async def test_all_exits_challenged_remain_challenge_evidence(monkeypatch):
    class _AllChallenge(_Client):
        async def get(self, url, **kwargs):
            if "/backend-api/me" in url:
                return _Response(status=403, content_type="text/html", text="challenge")
            return await super().get(url, **kwargs)

    monkeypatch.setattr(fleet_health, "Client", _AllChallenge)
    status, reason = await fleet_health.check_account_detail(TOKEN)
    assert (status, reason) == ("unhealthy", fleet_health.REASON_UPSTREAM_CHALLENGE)
    assert [client.proxy for client in _AllChallenge.instances] == [BAD, GOOD]


async def test_import_qualification_retries_network_and_challenge(monkeypatch):
    from utils import credential_maintenance as maintenance

    lease = SimpleNamespace(token=TOKEN, bundle={"session_token": "sess-test"})
    monkeypatch.setattr(maintenance, "submitted", lambda _lease: None)
    monkeypatch.setattr(fleet_health, "_proxy_candidates", lambda _token: [BAD, GOOD])
    selected = []

    async def once(_lease, _expected, transport, _base):
        selected.append(transport._proxy_url)
        if transport._proxy_url == BAD:
            return {"state": "retry_wait", "reason": fleet_health.REASON_UPSTREAM_CHALLENGE}
        return {"state": "qualified", "reason": "ok", "patch": {"access_token": _token()},
                "tier": "plus", "dimensions": {}}

    async def remember(_token_value, proxy):
        selected.append(("persist", proxy))

    monkeypatch.setattr(fleet_health, "_qualify_import_once", once)
    monkeypatch.setattr(fleet_health, "_persist_successful_proxy", remember)
    result = await fleet_health.qualify_import(lease, {})

    assert result["state"] == "qualified"
    assert selected == [BAD, GOOD, ("persist", GOOD)]


def test_prolite_uses_the_managed_pro_routing_family():
    from utils.antiban import bucket

    assert bucket._plan_family("prolite") == "pro"
    assert bucket._plan_family("pro") == "pro"
    assert bucket._plan_family("plus") == "plus"
