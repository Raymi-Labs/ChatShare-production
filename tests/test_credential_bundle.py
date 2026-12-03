"""Credential parsing scopes, partial reimports and runtime publication."""
import json

import pytest
from starlette.requests import Request

import app  # noqa: F401
from gateway import admin, admin_pool
from utils import audit, globals, pool_import, store, user_csrf


def test_nested_tokens_use_priority_and_identity_without_metadata_recursion():
    data = {"tokens": {"access_token": "fk-synthetic-access", "sessionToken": "synthetic-session",
                       "refresh_token": "rt_" + "x" * 80, "id_token": "private-id", "client_id": "client",
                       "expires_at": 1900000000},
            "user": {"id": "user", "email": "owner@example.test", "token": "sess-wrong-user-token"},
            "account": {"id": "workspace", "planType": "plus"},
            "metadata": {"token": "sess-wrong-metadata-token"}}
    parsed = pool_import.parse_import_text(json.dumps(data))
    assert len(parsed["items"]) == 1
    item = parsed["items"][0]
    assert item["_token"] == "sess-synthetic-session"
    assert item["_user_id"] == "user" and item["_account_id"] == "workspace"
    assert len(item["_credential_set"]) == 6
    assert not any("wrong" in value for value in item["_credential_set"].values() if isinstance(value, str))


@pytest.mark.parametrize("field", ["metadata", "user", "account", "unrecognized"])
def test_arbitrary_nested_tokens_are_not_imported(field):
    parsed = pool_import.parse_import_text(json.dumps({field: {"token": "sess-metadata-credential"}}))
    assert all(item["action"] == "failed" for item in parsed["items"])
    assert all("_token" not in item for item in parsed["items"])


def test_conflicting_aliases_fail_instead_of_picking_field_order():
    for content in (
        {"sessionToken": "one", "session_token": "two"},
        {"sessionToken": "one", "tokens": {"session_token": "two"}},
    ):
        parsed = pool_import.parse_import_text(json.dumps(content))
        assert parsed["items"][0]["action"] == "failed"


def test_invalid_json_report_omits_short_secondary_secrets():
    parsed = pool_import.parse_import_text('{"id_token":"shortsecret","client_id":"secretclient"}')
    assert "shortsecret" not in json.dumps(parsed)
    assert "secretclient" not in json.dumps(parsed)


@pytest.fixture
def imports(db, monkeypatch):
    monkeypatch.setattr(admin, "require_admin_auth", lambda request: None)
    monkeypatch.setattr(user_csrf, "verify", lambda request, token: None)
    monkeypatch.setattr(audit, "record", lambda *a, **kw: None)
    for name in ("_previews", "_idempotency", "_tasks", "_refresh_locks"):
        monkeypatch.setattr(admin_pool, name, {})
    for name in ("token_list", "error_token_list"):
        monkeypatch.setattr(globals, name, [])
    for name in ("refresh_map", "fp_map", "seed_map", "routing_config", "antiban_dead_tokens", "antiban_bucket"):
        monkeypatch.setattr(globals, name, {})
    request = Request({"type": "http", "method": "POST", "path": "/admin/api/pool/accounts/import",
                       "query_string": b"", "headers": [], "scheme": "http",
                       "client": ("127.0.0.1", 1), "server": ("testserver", 80)})
    counter = 0
    async def run(payload, between=None):
        nonlocal counter
        counter += 1
        preview = await admin_pool.import_accounts(request, phase="preview", content=json.dumps(payload),
                                                    file=None, csrf_token="synthetic")
        prepared = json.loads(preview.body)
        if between is not None:
            between()
        commit = await admin_pool.import_accounts(request, phase="commit", preview_id=prepared["preview_id"],
                                                   idempotency_key=str(counter), csrf_token="synthetic")
        return json.loads(commit.body)
    return run


async def test_partial_reimport_keeps_preferred_session_and_stable_identity(imports):
    payload = {"sessionToken": "sess-original", "accessToken": "fk-old-access", "refresh_token": "rt_" + "a" * 80,
               "account": {"id": "workspace"}, "user": {"id": "user"}}
    await imports(payload)
    original = store.get_account("sess-original")
    await imports({"access_token": "fk-new-access", "account": {"id": "workspace"}, "user": {"id": "user"}})
    current = store.get_account("sess-original")
    assert current["account_id"] == original["account_id"]
    assert current["credential_version"] == original["credential_version"] + 1
    bundle = json.loads(current["refresh_info"])["credential_set"]
    assert bundle == {"session_token": "sess-original", "refresh_token": "rt_" + "a" * 80,
                      "access_token": "fk-new-access"}
    assert globals.refresh_map["sess-original"]["credential_set"] == bundle
    globals.persist_refresh_map()
    assert json.loads(store.get_account("sess-original")["refresh_info"])["credential_set"] == bundle


async def test_import_keeps_legacy_session_even_without_previous_bundle(imports):
    store.upsert_account("sess-existing", plan_type="plus")
    await imports({"sessionToken": "sess-existing", "accessToken": "fk-first"})
    await imports({"accessToken": "fk-first", "refresh_token": "rt_" + "b" * 80})
    assert [row["token"] for row in store.list_accounts()] == ["sess-existing"]


async def test_same_primary_with_different_workspace_is_rejected(imports):
    await imports({"sessionToken": "sess-one", "account": {"id": "workspace-a"}, "user": {"id": "user"}})
    before = store.list_accounts()
    response = await imports({"sessionToken": "sess-one", "account": {"id": "workspace-b"}, "user": {"id": "user"}})
    assert response["counts"]["failed"] == 1
    assert store.list_accounts() == before


async def test_partial_secondary_reimport_keeps_saved_workspace_identity(imports):
    await imports({"sessionToken": "sess-owner", "accessToken": "fk-secondary",
                   "account": {"id": "workspace"}, "user": {"id": "user"}})
    await imports({"accessToken": "fk-secondary", "refresh_token": "rt_" + "c" * 80})
    identities = json.loads(store.get_meta(admin_pool.IDENTITY_META_KEY))
    assert list(identities.values()) == [{"user_id": "user", "account_id": "workspace"}]


async def test_reimport_does_not_restore_session_value_stale_since_rotation(imports):
    await imports({"sessionToken": "sess-before", "accessToken": "fk-secondary"})
    before = store.get_account("sess-before")
    assert store.rename_account("sess-before", "sess-after")
    await imports({"accessToken": "fk-secondary"})
    current = store.get_account("sess-after")
    assert current["account_id"] == before["account_id"]
    assert current["credential_version"] == before["credential_version"] + 1
    assert store.get_account("sess-before") is None
    assert json.loads(current["refresh_info"])["credential_set"]["session_token"] == "sess-after"


async def test_preview_does_not_turn_saved_refresh_into_explicit_input(imports):
    identity = {"account": {"id": "workspace"}, "user": {"id": "user"}}
    await imports({**identity, "sessionToken": "sess-owner", "accessToken": "fk-old", "refresh_token": "rt_" + "0" * 80})
    def rotate_refresh():
        current = json.loads(store.get_account("sess-owner")["refresh_info"])
        current["credential_set"]["refresh_token"] = "rt_" + "1" * 80
        store.annotate_account("sess-owner", refresh_info=json.dumps(current))
    result = await imports({**identity, "accessToken": "fk-new"}, between=rotate_refresh)
    assert result["counts"]["failed"] == 0
    bundle = json.loads(store.get_account("sess-owner")["refresh_info"])["credential_set"]
    assert bundle["refresh_token"] == "rt_" + "1" * 80
    assert bundle["access_token"] == "fk-new"


async def test_preview_follows_stable_identity_when_primary_rotates(imports):
    identity = {"account": {"id": "workspace"}, "user": {"id": "user"}}
    await imports({**identity, "sessionToken": "sess-before", "accessToken": "fk-old"})
    before = store.get_account("sess-before")
    result = await imports({**identity, "accessToken": "fk-new"},
                           between=lambda: store.rename_account("sess-before", "sess-after"))
    assert result["counts"]["failed"] == 0
    current = store.get_account("sess-after")
    assert current is not None and store.get_account("sess-before") is None
    assert current["account_id"] == before["account_id"]
    assert current["credential_version"] == before["credential_version"] + 2
    assert json.loads(current["refresh_info"])["credential_set"]["access_token"] == "fk-new"


async def test_explicit_stale_primary_preview_does_not_restore_rotated_token(imports):
    await imports({"sessionToken": "sess-before", "accessToken": "fk-old"})
    before = store.get_account("sess-before")
    result = await imports({"sessionToken": "sess-before", "accessToken": "fk-new"},
                           between=lambda: store.rename_account("sess-before", "sess-after"))
    assert result["counts"]["failed"] == 1
    current = store.get_account("sess-after")
    assert current is not None and store.get_account("sess-before") is None
    assert current["account_id"] == before["account_id"]
    assert current["credential_version"] == before["credential_version"] + 1


def _codex_export(client='app_EMoamEEZ73f0CkXaXp7hrann', issuer='https://auth.openai.com'):
    import base64
    claims = {'iss': issuer, 'client_id': client, 'exp': 1990000000,
              'https://api.openai.com/auth': {'chatgpt_account_id': 'test-workspace',
                                            'chatgpt_user_id': 'test-user', 'chatgpt_plan_type': 'pro'}}
    encoded = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=')
    return {'type': 'codex', 'access_token': 'eyJhbGciOiJSUzI1NiJ9.' + encoded + '.test',
            'refresh_token': 'rt_' + 'x' * 80}


def test_codex_export_infers_only_recognized_oauth_client():
    item = pool_import.parse_import_text(json.dumps(_codex_export()))['items'][0]
    assert item['_credential_set']['client_id'] == 'app_EMoamEEZ73f0CkXaXp7hrann'
    assert 'session_token' not in item['_credential_set']


@pytest.mark.parametrize('change', [
    {'type': 'other'}, {'type': None},
    {'access_token': 'not-a-jwt'},
])
def test_unrecognized_export_does_not_guess_oauth_client(change):
    item = pool_import.parse_import_text(json.dumps({**_codex_export(), **change}))['items'][0]
    assert 'client_id' not in item['_credential_set']


@pytest.mark.parametrize('client,issuer', [
    ('unknown-client', 'https://auth.openai.com'),
    ('app_EMoamEEZ73f0CkXaXp7hrann', 'https://example.test'),
])
def test_codex_export_unknown_source_does_not_guess_oauth_client(client, issuer):
    item = pool_import.parse_import_text(json.dumps(_codex_export(client, issuer)))['items'][0]
    assert 'client_id' not in item['_credential_set']


def test_codex_export_conflicting_explicit_client_is_rejected():
    parsed = pool_import.parse_import_text(json.dumps({**_codex_export(), 'client_id': 'another-client'}))
    assert parsed['items'][0]['action'] == 'failed'


def test_codex_export_nested_client_conflict_is_rejected():
    parsed = pool_import.parse_import_text(json.dumps({**_codex_export(), 'tokens': {'client_id': 'another-client'}}))
    assert parsed['items'][0]['action'] == 'failed'


async def test_refresh_rotation_preserves_import_identity_without_shared_tokens(imports):
    identity = {'account': {'id': 'workspace-rotation'}, 'user': {'id': 'user-rotation'}}
    await imports({**identity, 'refresh_token': 'rt_' + 'o' * 80, 'access_token': 'fk-before'})
    old = store.list_accounts()[0]
    rotated = {'credential_set': {'refresh_token': 'rt_' + 'n' * 80, 'access_token': 'fk-after'}}
    assert store.rename_account(old['token'], rotated['credential_set']['refresh_token'],
                                refresh_info=json.dumps(rotated))
    result = await imports({**identity, 'refresh_token': 'rt_' + 'f' * 80, 'access_token': 'fk-fresh'})
    assert result['counts']['updated'] == 1
    assert result['counts']['created'] == 0
    assert len(store.list_accounts()) == 1
    assert store.list_accounts()[0]['account_id'] == old['account_id']


async def test_import_recovers_rotated_bundle_identity_when_legacy_index_is_missing(imports):
    payload = _codex_export()
    await imports(payload)
    old = store.list_accounts()[0]
    # Older rotation code left the digest index behind. All current credential
    # strings differ, so only the bundle's account/member identity can match.
    bundle = dict(payload, refresh_token='rt_' + 'r' * 80)
    bundle['access_token'] = bundle['access_token'].rsplit('.', 1)[0] + '.rotated'
    assert store.rename_account(old['token'], bundle['refresh_token'],
                                refresh_info=json.dumps({'credential_set': bundle}))
    store.set_meta(admin_pool.IDENTITY_META_KEY, '{}')
    result = await imports(payload)
    assert result['counts']['created'] == 0
    assert result['counts']['updated'] == 1
    assert len(store.list_accounts()) == 1
    assert store.list_accounts()[0]['account_id'] == old['account_id']
