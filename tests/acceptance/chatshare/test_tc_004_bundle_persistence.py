"""TC-004: refresh-cache persistence preserves imported credential bundles.

The tests exercise the real ``globals.persist_refresh_map`` boundary and the
``sess2ac`` cache replacement path with a temporary SQLite database. All
credentials below are inert synthetic strings.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from chatgpt import refreshToken
from utils import globals, store


TOKEN = "sess-synthetic-session-cache"
NOW = 1_800_000_000


@pytest.fixture(autouse=True)
def isolated_runtime(db, monkeypatch):
    monkeypatch.setattr(globals, "refresh_map", {})
    monkeypatch.setattr(globals, "error_token_list", [])
    monkeypatch.setattr(refreshToken.time, "time", lambda: NOW)


def imported_bundle(*, refresh_token: str = "rt-synthetic-imported") -> dict:
    return {
        "session_token": TOKEN,
        "refresh_token": refresh_token,
        "id_token": "id-synthetic-imported",
        "client_id": "client-synthetic-imported",
        "access_token": "access-synthetic-imported",
        "expires_at": NOW + 3600,
    }


def seed_account(bundle: dict) -> None:
    store.upsert_account(
        TOKEN,
        plan_type="plus",
        status="healthy",
        refresh_info=json.dumps({
            "token": "access-synthetic-cached-old",
            "timestamp": NOW - 60,
            "credential_set": bundle,
        }),
    )


def persisted() -> dict:
    row = store.get_account(TOKEN)
    assert row is not None
    return json.loads(row["refresh_info"] or "{}")


def test_tc_004_persist_refresh_map_keeps_existing_complete_credential_set():
    bundle = imported_bundle()
    seed_account(bundle)
    globals.refresh_map[TOKEN] = {
        "token": "access-synthetic-cached-new",
        "timestamp": NOW,
        "jwt_exp": NOW + 7200,
        "last_success_at": NOW,
    }

    globals.persist_refresh_map()

    saved = persisted()
    assert saved["credential_set"] == bundle
    assert saved["token"] == "access-synthetic-cached-new"
    assert saved["jwt_exp"] == NOW + 7200


def test_tc_004_partial_credential_bundle_merges_without_erasing_omitted_fields():
    bundle = imported_bundle()
    seed_account(bundle)
    globals.refresh_map[TOKEN] = {
        "token": "access-synthetic-cached-new",
        "timestamp": NOW,
    }

    globals.persist_refresh_map(credential_updates={
        TOKEN: {"refresh_token": "rt-synthetic-rotated"},
    })

    saved = persisted()
    assert saved["credential_set"] == {
        **bundle,
        "refresh_token": "rt-synthetic-rotated",
    }


@pytest.mark.parametrize("runtime_bundle", [
    imported_bundle(refresh_token="rt-synthetic-stale-full"),
    {"refresh_token": "rt-synthetic-stale-partial"},
])
def test_tc_004_runtime_bundle_snapshots_cannot_overwrite_newer_database_refresh_token(
        runtime_bundle):
    bundle = imported_bundle(refresh_token="rt-synthetic-current")
    seed_account(bundle)
    globals.refresh_map[TOKEN] = {
        "token": "access-synthetic-cached-new",
        "timestamp": NOW,
        "credential_set": runtime_bundle,
    }

    globals.persist_refresh_map()

    saved = persisted()
    assert saved["credential_set"] == bundle


def test_tc_004_unknown_refresh_cache_key_never_creates_inventory():
    ghost = "sess-synthetic-unknown"
    globals.refresh_map[ghost] = {
        "token": "access-synthetic-ghost",
        "credential_set": imported_bundle(),
    }

    globals.persist_refresh_map()

    assert store.get_account(ghost) is None


def test_tc_004_session_refresh_replaces_cache_without_losing_imported_bundle(monkeypatch, make_access_token):
    bundle = imported_bundle()
    seed_account(bundle)

    access = make_access_token(exp=NOW + 7200, iat=NOW)
    calls, closed = [], []

    class Response:
        status_code = 200
        headers = {'content-type': 'application/json'}
        cookies = {}  # No replacement ST/RT/id/client was returned.
        text = json.dumps({'accessToken': access})

    class Client:
        def __init__(self, **kwargs):
            pass

        async def get(self, url, **kwargs):
            assert url == 'https://chatgpt.com/api/auth/session'
            assert kwargs['headers']['Cookie'] == (
                '__Secure-next-auth.session-token=' + TOKEN.removeprefix('sess-'))
            calls.append(url)
            return Response()

        async def close(self):
            closed.append(True)

    monkeypatch.setattr(refreshToken, 'Client', Client)

    assert asyncio.run(refreshToken.sess2ac(TOKEN, force_refresh=True)) == access

    saved = persisted()
    assert saved['credential_set'] == {**bundle, 'access_token': access, 'expires_at': NOW + 7200}
    assert saved['token'] == access
    assert saved['jwt_exp'] == NOW + 7200
    assert len(calls) == len(closed) == 1
