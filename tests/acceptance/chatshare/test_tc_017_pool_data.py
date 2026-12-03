"""TC-017 pool projections expose aggregate state without credential values."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

import app  # noqa: F401 -- production handlers and template globals
from app import templates
from gateway import admin, admin_pool
from utils import audit, globals, store, trials, user_csrf
from utils.antiban.concurrency import anon_id


TEMPLATES_DIR = Path(__file__).resolve().parents[3] / "templates"
SESSION = "sess-synthetic-session-credential"
ACCESS = "fk-synthetic-access-credential"
REFRESH = "rt_synthetic_refresh_credential_value"


@pytest.fixture(autouse=True)
def pool_surface(db, monkeypatch):
    monkeypatch.setattr(templates.env.loader, "searchpath", [str(TEMPLATES_DIR)])
    templates.env.cache.clear()
    monkeypatch.setattr(admin, "require_admin_auth", lambda request: None)
    monkeypatch.setattr(admin, "require_ip_whitelist", lambda request: None)
    monkeypatch.setattr(admin, "check_rate_limit", lambda *args, **kwargs: None)
    monkeypatch.setattr(admin, "get_admin_secrets", lambda: ["synthetic-admin-password"])
    monkeypatch.setattr(admin, "is_admin_authorized", lambda request: True)
    monkeypatch.setattr(user_csrf, "verify", lambda request, token: None)
    monkeypatch.setattr(audit, "record", lambda *args, **kwargs: None)
    for name in ("_previews", "_idempotency", "_tasks", "_refresh_locks"):
        monkeypatch.setattr(admin_pool, name, {})
    for name in ("token_list", "error_token_list"):
        monkeypatch.setattr(globals, name, [])
    for name in ("refresh_map", "fp_map", "seed_map", "routing_config", "antiban_dead_tokens", "antiban_bucket"):
        monkeypatch.setattr(globals, name, {})


@pytest.fixture
def client():
    surface = FastAPI()
    surface.add_api_route("/admin/pool", admin_pool.routing_admin_pool_page, methods=["GET"])
    surface.add_api_route("/admin/pool/data", admin_pool.routing_admin_pool_data, methods=["GET"])
    with TestClient(surface) as browser:
        yield browser


async def _import_bundle():
    request = Request({"type": "http", "method": "POST", "path": "/admin/api/pool/accounts/import",
                       "query_string": b"", "headers": [], "scheme": "http",
                       "client": ("127.0.0.1", 1), "server": ("testserver", 80)})
    preview = await admin_pool.import_accounts(
        request, phase="preview",
        content=json.dumps({"sessionToken": SESSION, "accessToken": ACCESS, "refresh_token": REFRESH,
                            "account": {"id": "workspace"}, "user": {"id": "user"}}),
        file=None, csrf_token="synthetic",
    )
    prepared = json.loads(preview.body)
    commit = await admin_pool.import_accounts(
        request, phase="commit", preview_id=prepared["preview_id"], idempotency_key="one",
        csrf_token="synthetic",
    )
    assert json.loads(commit.body)["counts"]["failed"] == 0


async def test_tc_017_pool_projects_credential_presence_and_trial_counts_without_revealing_values(client, db):
    await _import_bundle()
    now = int(time.time())
    db.create_user_with_trial("paid@example.test", password_hash="synthetic", seed="paid-seed", status="active",
                              trial_tier="plus", trial_total=0)
    db.upsert_user("paid-seed", current_account=SESSION, plan_type="plus", status="active")
    db.create_order("formal-order", "paid@example.test", "plus-shared-1m", "100", status="pending")
    assert db.activate_order("formal-order", now + 86400)
    db.create_user_with_trial("trial@example.test", password_hash="synthetic", seed="trial-seed", status="active",
                              trial_tier="plus", trial_total=3)
    db.upsert_user("trial-seed", current_account=SESSION, plan_type="plus", status="trial")
    assert trials.reserve("trial-seed")

    data = client.get("/admin/pool/data")
    page = client.get(f"/admin/pool?account={anon_id(SESSION)}")

    assert data.status_code == page.status_code == 200
    row = next(item for item in data.json()["rows"] if item["anon_id"] == anon_id(SESSION))
    assert row["seats_used"] == 1
    assert row["trial_bound"] == 1
    assert row["trial_inflight"] == 1
    assert row["credential_presence"] == {"access_token": True, "session_token": True, "refresh_token": True}
    public = data.text + page.text
    for secret in (SESSION, ACCESS, REFRESH):
        assert secret not in public


def test_tc_017_pool_uses_unknown_for_an_unverifiable_credential_instead_of_claiming_it_exists(client, db):
    db.upsert_account("opaque-synthetic-credential", plan_type="plus", status="healthy")

    data = client.get("/admin/pool/data")

    assert data.status_code == 200
    row = next(item for item in data.json()["rows"] if item["anon_id"] == anon_id("opaque-synthetic-credential"))
    assert row["credential_presence"] == {"access_token": None, "session_token": None, "refresh_token": None}
