"""Maintenance, persistence and ambiguous write regressions beyond TC-002."""
import json
import time

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from gateway.memory_policy import enforce_memory_settings, prepare_memory_policy
from utils import fleet_health, store


class Response:
    status_code = 200
    headers = {"Content-Type": "application/json"}

    def __init__(self, settings):
        self.settings = dict(settings)

    def json(self):
        return {"settings": self.settings}


class Transport:
    def __init__(self):
        self.settings = {"m3m": True, "hive_referenced_in_internal_knowledge": True}
        self.features = []

    async def get(self, impersonate, url, **kwargs):
        return Response(self.settings)

    async def patch(self, impersonate, url, **kwargs):
        feature = url.split("feature=")[1].split("&")[0]
        self.features.append(feature)
        self.settings[feature] = False
        return Response({})


async def test_record_history_disabled_and_verified():
    transport = Transport()
    result = await prepare_memory_policy(transport, "https://example.invalid", {}, "safari")
    assert set(transport.features) == {"m3m", "hive_referenced_in_internal_knowledge"}
    assert result["status"] == "ok"
    assert result["settings"]["hive_referenced_in_internal_knowledge"] is False


def test_policy_expiration_and_unknown_revoke_supply(db):
    store.upsert_account("test-token", status="healthy")
    policy = {"status": "ok", "settings": {"sunshine": False, "moonshine": False}}
    assert store.set_memory_policy("test-token", policy, 100)
    assert store.account_memory_ready("test-token", now=101)
    assert not store.account_memory_ready("test-token", now=1901)
    assert store.set_memory_policy("test-token", {"status": "unknown"}, 102)
    assert not store.account_memory_ready("test-token", now=103)


def test_failed_persistence_cannot_reuse_old_ok(db, monkeypatch):
    now = int(time.time())
    store.upsert_account("test-token", status="healthy")
    store.set_memory_policy("test-token", {"status": "ok", "settings": {"m3m": False}}, now)
    original = store._connect
    def fail():
        raise OSError("synthetic disk failure")
    monkeypatch.setattr(store, "_connect", fail)
    with pytest.raises(store.StoreError):
        store.set_memory_policy("test-token", {"status": "unknown"}, now)
    monkeypatch.setattr(store, "_connect", original)
    assert not store.account_memory_ready("test-token")
    store.set_memory_policy("test-token", {"status": "ok", "settings": {"m3m": False}}, now)
    assert store.account_memory_ready("test-token")


async def test_periodic_maintenance_only_settings_and_retains_health(db, monkeypatch, make_access_token):
    from utils import configs, globals
    transport = Transport()
    class Client:
        async def get(self, url, **kwargs):
            assert url.endswith("/backend-api/settings/user")
            return await transport.get(None, url, **kwargs)
        async def request(self, method, url, **kwargs):
            assert method == "PATCH"
            return await transport.patch(None, url, **kwargs)
        async def close(self):
            pass
        async def discard(self):
            pass
    monkeypatch.setattr(fleet_health, "Client", lambda **kw: Client())
    async def verify(token):
        return make_access_token()
    monkeypatch.setattr(fleet_health, "verify_token", verify)
    monkeypatch.setattr(fleet_health, "_resolve_proxy", lambda _: None)
    monkeypatch.setattr(fleet_health, "_PACING_SECONDS", 0)
    monkeypatch.setattr(configs, "chatgpt_base_url_list", ["https://example.invalid"])
    monkeypatch.setattr(globals, "error_token_list", [])
    monkeypatch.setattr(globals, "antiban_dead_tokens", set())
    store.upsert_account("test-token", status="healthy")
    store.upsert_account("disabled-token", status="disabled")
    result = await fleet_health.check_memory_policies()
    assert result == {"total": 1, "ok": 1, "failed": 0, "unknown": 0}
    assert store.get_account("test-token")["status"] == "healthy"
    assert store.account_memory_ready("test-token")


@pytest.mark.parametrize("query,body", [
    ("feature=m3m&feature=theme&value=false", b""),
    ("feature=m3m&value=true&value=false", b""),
    ("", b'{"feature":"m3m","feature":"theme","value":false}'),
    ("", b'{"feature":"hive_referenced_in_internal_knowledge","value":true}'),
    ("feature=theme&value=dark", b'{"m3m":true}'),
    ("", b'{"feature":["m3m"],"value":true}'),
])
async def test_ambiguous_memory_write_denied(query, body):
    async def receive():
        return {"type": "http.request", "body": body, "more_body": False}
    request = Request({"type": "http", "method": "PATCH", "path": "/backend-api/settings/account_user_setting",
                       "headers": [(b"content-type", b"application/json")], "query_string": query.encode()}, receive)
    with pytest.raises(HTTPException) as exc:
        await enforce_memory_settings(request, "backend-api/settings/account_user_setting")
    assert exc.value.status_code == 403


def test_stale_policy_compare_and_swap_does_not_block_newer_success(db):
    token = "policy-version-token"
    store.upsert_account(token, status="healthy")
    original = store.get_account(token)
    assert store.rename_account(token, "policy-rotated-token")
    assert store.rename_account("policy-rotated-token", token)
    now = int(time.time())
    assert store.set_memory_policy(token, {"status": "ok", "settings": {"m3m": False}}, now)
    assert not store.set_memory_policy(
        token, {"status": "failed", "reason": "stale_result"}, now,
        expected_account_id=original["account_id"],
        expected_credential_version=original["credential_version"],
    )
    assert store.account_memory_ready(token, now=now)
    assert store.get_probe_dimensions(token)["dimensions"]["memory_policy"]["status"] == "ok"


def test_deleted_identity_policy_cannot_change_reimported_proof(db):
    token = "policy-reimport-token"
    store.upsert_account(token, status="healthy")
    original = store.get_account(token)
    store.delete_account(token)
    store.upsert_account(token, status="healthy")
    now = int(time.time())
    assert store.set_memory_policy(token, {"status": "ok", "settings": {"m3m": False}}, now)
    assert not store.set_memory_policy(
        token, {"status": "unknown"}, now,
        expected_account_id=original["account_id"],
        expected_credential_version=original["credential_version"],
    )
    assert store.account_memory_ready(token, now=now)


def test_policy_identity_check_holds_sqlite_write_lock(db, monkeypatch):
    """Another connection cannot rotate between the predicate and proof write."""
    import sqlite3
    from contextlib import nullcontext

    token = "policy-atomic-token"
    store.upsert_account(token, status="healthy")
    account = store.get_account(token)
    original_connect = store._connect
    attempts = []

    def connect():
        conn = original_connect()

        def trace(statement):
            if not statement.startswith("SELECT account_id,credential_version FROM accounts"):
                return
            with sqlite3.connect(store._db_path(), timeout=0) as competitor:
                try:
                    competitor.execute("UPDATE accounts SET token=? WHERE token=?", ("raced-token", token))
                except sqlite3.OperationalError as exc:
                    attempts.append("locked" if "locked" in str(exc) else str(exc))
                else:
                    attempts.append("unexpected_write")

        conn.set_trace_callback(trace)
        return conn

    # The guarantee must come from SQLite, not the process-local mutex.
    monkeypatch.setattr(store, "_WRITE_LOCK", nullcontext())
    monkeypatch.setattr(store, "_connect", connect)
    assert store.set_memory_policy(
        token, {"status": "ok", "settings": {"m3m": False}}, int(time.time()),
        expected_account_id=account["account_id"],
        expected_credential_version=account["credential_version"],
    )
    assert attempts == ["locked"]
    assert store.account_memory_ready(token)
