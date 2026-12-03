"""TC-003: import one account's complete credential bundle without exposing it.

Drives the existing admin preview -> commit path with synthetic Session JSON,
not an isolated new parser API. No upstream verification or real credentials;
readiness, refresh leases and asynchronous import tasks are separate slices.
"""
import io
import json
import sqlite3
import time

import pytest
from starlette.datastructures import UploadFile
from starlette.requests import Request

import app  # noqa: F401 -- register app before standalone gateway imports
from gateway import admin, admin_pool
from utils import audit, globals, store, user_csrf

EMAIL = "bundle-owner@example.test"


@pytest.fixture(autouse=True)
def isolated(db, monkeypatch):
    monkeypatch.setattr(admin, "require_admin_auth", lambda request: None)
    monkeypatch.setattr(user_csrf, "verify", lambda request, token: None)
    monkeypatch.setattr(audit, "record", lambda *args, **kwargs: None)
    for name in ("_previews", "_idempotency", "_tasks", "_refresh_locks"):
        monkeypatch.setattr(admin_pool, name, {})
    for name in ("token_list", "error_token_list"):
        monkeypatch.setattr(globals, name, [])
    for name in ("seed_map", "refresh_map", "fp_map", "routing_config", "antiban_dead_tokens", "antiban_bucket"):
        monkeypatch.setattr(globals, name, {})


def session(make_access_token, *, suffix="a", workspace="workspace-a", user="user-a", snake=False):
    access = make_access_token(email=EMAIL, account_id=workspace, user_id=user,
                               exp=int(time.time()) + 7200)
    values = {
        "access_token": access,
        "session_token": "sess-synthetic-session-bundle-" + suffix,
        "refresh_token": "rt_" + ("synthetic-refresh-bundle-" + suffix) * 3,
        "id_token": "synthetic-id-token-private-" + suffix,
        "client_id": "synthetic-oauth-client-" + suffix,
        "expires_at": 1900000123,
    }
    if snake:
        payload = dict(values)
    else:
        payload = {"accessToken": access, "sessionToken": values["session_token"],
                   "refresh_token": values["refresh_token"], "id_token": values["id_token"],
                   "client_id": values["client_id"], "expires_at": values["expires_at"]}
    payload.update(user={"id": user, "email": EMAIL}, account={"id": workspace, "planType": "plus"})
    return payload, values


def request():
    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}
    return Request({"type": "http", "http_version": "1.1", "method": "POST",
                    "path": "/admin/api/pool/accounts/import", "query_string": b"",
                    "headers": [], "scheme": "http", "client": ("127.0.0.1", 1),
                    "server": ("testserver", 80)}, receive)


async def preview(payload, *, uploaded=False):
    text = json.dumps(payload)
    file = UploadFile(file=io.BytesIO(text.encode()), filename="synthetic-session.json") if uploaded else None
    result = await admin_pool.import_accounts(request(), phase="preview",
                                               content="" if uploaded else text, file=file,
                                               csrf_token="synthetic-csrf")
    assert result.status_code == 200
    return json.loads(result.body)


async def commit(prepared, key):
    result = await admin_pool.import_accounts(request(), phase="commit",
                                               preview_id=prepared["preview_id"],
                                               idempotency_key=key, csrf_token="synthetic-csrf")
    assert result.status_code == 200
    return json.loads(result.body)


def private_bundle(token):
    # A new connection proves bundle persistence, independently of runtime caches.
    with sqlite3.connect(store._db_path()) as connection:
        row = connection.execute("SELECT refresh_info FROM accounts WHERE token=?", (token,)).fetchone()
    assert row is not None, "ST -> RT -> AT primary selection must ignore field insertion order"
    payload = json.loads(row[0] or "{}")
    return payload.get("credential_set", {})


def no_secrets(public_payload, bundle):
    rendered = json.dumps(public_payload)
    for field in ("access_token", "session_token", "refresh_token", "id_token", "client_id"):
        assert bundle[field] not in rendered, f"public import response leaked {field}"


@pytest.mark.parametrize("snake", [False, True])
@pytest.mark.parametrize("reverse", [False, True])
async def test_tc_003_complete_bundle_survives_import_independent_of_field_order(make_access_token, snake, reverse):
    payload, bundle = session(make_access_token, snake=snake)
    if reverse:
        payload = dict(reversed(list(payload.items())))
    prepared = await preview(payload)
    assert store.list_accounts() == [], "preview must remain read-only"
    result = await commit(prepared, "complete-bundle")
    assert result["counts"]["failed"] == 0
    rows = store.list_accounts()
    assert len(rows) == 1 and rows[0]["token"] == bundle["session_token"]
    assert private_bundle(bundle["session_token"]) == bundle
    no_secrets(prepared, bundle)
    no_secrets(result, bundle)


@pytest.mark.parametrize("uploaded", [False, True])
async def test_tc_003_arrays_and_json_upload_preserve_each_accounts_bundle(make_access_token, uploaded):
    first, a = session(make_access_token)
    second, b = session(make_access_token, suffix="b", workspace="workspace-b", user="user-b")
    prepared = await preview([first, second], uploaded=uploaded)
    result = await commit(prepared, "array-bundle")
    assert result["counts"]["failed"] == 0
    assert len(store.list_accounts()) == 2
    assert private_bundle(a["session_token"]) == a
    assert private_bundle(b["session_token"]) == b
    for bundle in (a, b):
        no_secrets(prepared, bundle)
        no_secrets(result, bundle)


async def test_tc_003_bare_session_json_token_is_normalized_for_primary_routing(make_access_token):
    payload, bundle = session(make_access_token)
    payload["sessionToken"] = bundle["session_token"].removeprefix("sess-")
    prepared = await preview(payload)
    await commit(prepared, "normalize-session")
    assert private_bundle(bundle["session_token"]) == bundle


async def test_tc_003_without_session_primary_is_refresh_before_access(make_access_token):
    payload, bundle = session(make_access_token)
    payload.pop("sessionToken")
    bundle.pop("session_token")
    await commit(await preview(payload), "refresh-primary")
    assert len(store.list_accounts()) == 1
    assert private_bundle(bundle["refresh_token"]) == bundle


async def test_tc_003_reimport_omitted_refresh_does_not_erase_saved_refresh(make_access_token):
    payload, bundle = session(make_access_token, snake=True)
    await commit(await preview(payload), "initial")
    payload.pop("refresh_token")
    await commit(await preview(payload), "without-refresh")
    assert len(store.list_accounts()) == 1
    assert private_bundle(bundle["session_token"]) == bundle


@pytest.mark.parametrize("same_user", [False, True])
async def test_tc_003_same_email_or_user_cannot_merge_different_workspaces(make_access_token, same_user):
    first, a = session(make_access_token)
    second, b = session(make_access_token, suffix="b", workspace="workspace-b",
                        user="user-a" if same_user else "user-b")
    await commit(await preview(first), "workspace-a")
    await commit(await preview(second), "workspace-b")
    rows = store.list_accounts()
    assert len(rows) == 2, "workspace identity must dominate email/user deduplication"
    assert len({row["account_id"] for row in rows}) == 2
    assert private_bundle(a["session_token"]) == a
    assert private_bundle(b["session_token"]) == b


async def test_tc_003_duplicate_batch_and_entries_do_not_create_extra_supply(make_access_token):
    payload, bundle = session(make_access_token)
    prepared = await preview([payload, payload])
    first = await commit(prepared, "one-batch")
    replay = await commit(prepared, "one-batch")
    assert replay["idempotent_replay"] is True
    assert len(store.list_accounts()) == 1
    await commit(await preview(payload), "another-batch")
    assert len(store.list_accounts()) == 1
    assert private_bundle(bundle["session_token"]) == bundle
    no_secrets(first, bundle)
    no_secrets(replay, bundle)


async def test_tc_003_public_preview_and_commit_do_not_reveal_secondary_credentials(make_access_token):
    payload, bundle = session(make_access_token)
    prepared = await preview(payload)
    result = await commit(prepared, "redaction")
    no_secrets(prepared, bundle)
    no_secrets(result, bundle)


async def test_tc_003_bundle_storage_does_not_overwrite_existing_refresh_cache(make_access_token):
    payload, bundle = session(make_access_token)
    cache = {"token": "synthetic-existing-cached-at", "timestamp": 1234567890}
    store.upsert_account(bundle["session_token"], plan_type="plus", status="healthy",
                         refresh_info=json.dumps(cache))
    await commit(await preview(payload), "cache-preservation")
    assert private_bundle(bundle["session_token"]) == bundle
    persisted = json.loads(store.get_account(bundle["session_token"])["refresh_info"])
    assert persisted["token"] == cache["token"]
    assert persisted["timestamp"] == cache["timestamp"]
