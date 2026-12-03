"""Refresh cache persistence never demotes imported credential authority."""
import json
import sqlite3

import pytest

from utils import globals, store

TOKEN = "sess-synthetic-refresh-bundle"


@pytest.fixture(autouse=True)
def isolated(db, monkeypatch):
    monkeypatch.setattr(globals, "refresh_map", {})


def seed(refresh_info):
    store.upsert_account(TOKEN, plan_type="plus", status="healthy", refresh_info=refresh_info)


def read():
    return json.loads(store.get_account(TOKEN)["refresh_info"])


@pytest.mark.parametrize("snapshot", [
    {"refresh_token": "rt-synthetic-old"},
    {"refresh_token": "rt-synthetic-old", "session_token": TOKEN, "id_token": "id-synthetic-old"},
])
def test_stale_runtime_bundle_never_replaces_new_imported_credentials(snapshot):
    latest = {"refresh_token": "rt-synthetic-latest", "session_token": TOKEN, "id_token": "id-synthetic-latest"}
    seed(json.dumps({"credential_set": latest}))
    globals.refresh_map[TOKEN] = {"token": "cached-fresh-at", "timestamp": 123, "credential_set": snapshot}
    globals.persist_refresh_map()
    assert read() == {"token": "cached-fresh-at", "timestamp": 123, "credential_set": latest}


def test_explicit_patch_preserves_other_imported_credentials():
    seed(json.dumps({"credential_set": {"refresh_token": "old", "session_token": TOKEN}}))
    globals.refresh_map[TOKEN] = {"token": "cached-fresh-at", "timestamp": 123}
    globals.persist_refresh_map(credential_updates={TOKEN: {"refresh_token": "new"}})
    assert read()["credential_set"] == {"refresh_token": "new", "session_token": TOKEN}


@pytest.mark.parametrize("raw", ["not-json", "[]", '{"credential_set":null}', '{"credential_set":[]}'])
def test_invalid_durable_metadata_is_not_replaced_with_an_empty_bundle(raw, caplog):
    seed(raw)
    globals.refresh_map[TOKEN] = {"token": "cached-secret-never-log", "timestamp": 123}
    with pytest.raises(store.StoreError, match="refresh cache persistence unavailable"):
        globals.persist_refresh_map()
    assert store.get_account(TOKEN)["refresh_info"] == raw
    assert TOKEN not in caplog.text and "cached-secret-never-log" not in caplog.text


def test_no_imported_bundle_is_synthesized_from_a_runtime_snapshot():
    seed(json.dumps({"token": "old-cache"}))
    globals.refresh_map[TOKEN] = {"token": "new-cache", "credential_set": {"refresh_token": "unverified-runtime"}}
    globals.persist_refresh_map()
    assert read() == {"token": "new-cache"}


def test_read_merge_and_write_hold_one_database_write_transaction(monkeypatch):
    seed(json.dumps({"credential_set": {"refresh_token": "imported"}}))
    globals.refresh_map[TOKEN] = {"token": "new-cache"}
    original_connect = store._connect
    observed = []

    class ObservedConnection:
        def __init__(self):
            self.connection = original_connect()

        def __getattr__(self, name):
            return getattr(self.connection, name)

        def execute(self, statement, parameters=()):
            result = self.connection.execute(statement, parameters)
            if statement.startswith("SELECT refresh_info FROM accounts"):
                # A second process cannot import between our authoritative read
                # and subsequent merge. This uses SQLite's real writer lock.
                competing = sqlite3.connect(store._db_path(), timeout=0, isolation_level=None)
                try:
                    with pytest.raises(sqlite3.OperationalError, match="locked"):
                        competing.execute("BEGIN IMMEDIATE")
                    observed.append(True)
                finally:
                    competing.close()
            return result

    monkeypatch.setattr(store, "_connect", ObservedConnection)
    globals.persist_refresh_map()
    assert observed == [True]
    monkeypatch.setattr(store, "_connect", original_connect)
    assert read() == {"token": "new-cache", "credential_set": {"refresh_token": "imported"}}


def test_explicit_patch_without_runtime_entry_keeps_existing_cache():
    seed(json.dumps({"token": "cached-at", "timestamp": 123,
                     "credential_set": {"refresh_token": "old", "session_token": TOKEN}}))
    globals.persist_refresh_map(credential_updates={TOKEN: {"refresh_token": "new"}})
    assert read() == {"token": "cached-at", "timestamp": 123,
                      "credential_set": {"refresh_token": "new", "session_token": TOKEN}}
