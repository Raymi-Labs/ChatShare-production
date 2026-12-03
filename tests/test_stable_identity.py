"""Stable-ID regressions for SQL import paths and atomic rotation conflicts."""
import sqlite3

import pytest

from utils import store
from utils.stable_identity import initialize


def test_direct_sql_import_and_rotation_keep_one_stable_identity(db):
    with store._connect() as conn:
        conn.execute("INSERT INTO accounts(token,plan_type) VALUES ('direct-old','plus')")
        conn.execute("INSERT INTO user_auth(email,seed) VALUES ('direct@example.test','direct-seed')")
    before = store.get_account("direct-old")
    uid = store.get_user_auth("direct@example.test")["user_id"]
    assert len(before["account_id"]) == len(uid) == 32
    with store._connect() as conn:
        conn.execute("UPDATE accounts SET token='direct-new' WHERE token='direct-old'")
        conn.execute("UPDATE accounts SET token='direct-new',nickname='label' WHERE token='direct-new'")
        conn.execute("UPDATE user_auth SET email='renamed@example.test' WHERE email='direct@example.test'")
    after = store.get_account("direct-new")
    assert after["account_id"] == before["account_id"]
    assert after["credential_version"] == before["credential_version"] + 1
    assert store.get_user_auth_by_seed("direct-seed")["user_id"] == uid
    assert store.list_user_auth()[0]["user_id"] == uid


def test_identity_fields_cannot_be_overwritten_by_partial_public_mutations(db):
    store.upsert_account("old", plan_type="plus")
    before = store.get_account("old")
    store.upsert_account("old", nickname="changed", account_id="attacker", credential_version=70)
    store.annotate_account("old", account_id="another", credential_version=0)
    store.upsert_user_auth("owner@example.test", seed="owner", user_id="attacker")
    uid = store.get_user_auth("owner@example.test")["user_id"]
    store.upsert_user_auth("owner@example.test", status="active", user_id="another")
    assert store.get_account("old")["account_id"] == before["account_id"]
    assert store.get_account("old")["credential_version"] == before["credential_version"]
    assert store.get_user_auth("owner@example.test")["user_id"] == uid
    assert uid not in {"attacker", "another"}


def test_bare_refresh_target_does_not_replace_source_stable_id(db):
    store.upsert_account("old", plan_type="pro", status="unhealthy", refresh_info='{"token":"stale"}')
    store.upsert_account("new", refresh_info='{"token":"fresh"}')
    before, target = store.get_account("old"), store.get_account("new")
    assert store.rename_account("old", "new")
    after = store.get_account("new")
    assert after["account_id"] == before["account_id"] != target["account_id"]
    assert after["credential_version"] == before["credential_version"] + 1
    assert after["refresh_info"] == '{"token":"fresh"}'
    assert after["status"] == "unhealthy"


@pytest.mark.parametrize("kind", ["complete", "bound", "history", "different_workspace"])
def test_conflicting_target_is_never_merged(db, kind):
    store.upsert_account("old", plan_type="plus", refresh_info='{"account_id":"workspace-a"}')
    store.upsert_account("new", refresh_info='{"token":"fresh"}')
    if kind == "complete":
        store.annotate_account("new", plan_type="plus", real_email="same@example.test")
    elif kind == "bound":
        store.upsert_user("other", current_account="new")
    elif kind == "history":
        store.upsert_conversation("other-conv", "other", "new", "Keep", "1", "2")
    else:
        store.annotate_account("new", refresh_info='{"account_id":"workspace-b"}')
    before = store.list_accounts()
    assert not store.rename_account("old", "new")
    assert store.list_accounts() == before


def test_rotation_rolls_back_deleted_placeholder_and_source_when_reference_write_fails(db):
    store.upsert_account("old", plan_type="plus")
    store.upsert_account("new", refresh_info='{"token":"fresh"}')
    store.upsert_user("owner", current_account="old")
    store.upsert_conversation("owned", "owner", "old", "Keep", "1", "2")
    before = store.list_accounts()
    with store._connect() as conn:
        conn.execute("CREATE TRIGGER fail_history BEFORE UPDATE ON conversations "
                     "BEGIN SELECT RAISE(ABORT,'synthetic failure'); END")
    assert not store.rename_account("old", "new")
    assert store.list_accounts() == before
    assert store.get_user("owner")["current_account"] == "old"
    assert store.list_seed_conversations("owner")[0]["account"] == "old"


def test_schema_backfill_rollback_on_install_failure(tmp_path):
    path = tmp_path / "broken.db"
    with sqlite3.connect(path, isolation_level=None) as conn:
        conn.execute("CREATE TABLE accounts(token TEXT PRIMARY KEY)")
        conn.execute("INSERT INTO accounts VALUES ('synthetic')")
        # Missing user_auth fails after accounts ALTERs; those must roll back too.
        with pytest.raises(sqlite3.OperationalError):
            initialize(conn)
        assert [row[1] for row in conn.execute("PRAGMA table_info(accounts)")] == ["token"]
        assert conn.execute("SELECT token FROM accounts").fetchall() == [("synthetic",)]
        assert not conn.in_transaction
