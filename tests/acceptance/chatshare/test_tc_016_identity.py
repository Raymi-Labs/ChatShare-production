"""TC-016 additive identity foundation, driven through existing store entrypoints.

Synthetic records and temporary SQLite only. This slice does not claim complete
migration reconciliation, production rollout, entitlement remapping or ambiguous
account merging. Legacy routing keys remain valid during additive rollout.
"""
import json
import sqlite3

import pytest

from utils import store

EMAIL = "identity-owner@example.test"
TOKEN = "sess-synthetic-identity-old"
ROTATED = "sess-synthetic-identity-new"
SEED = "synthetic-identity-seed"


def opaque_id(value, *private_values):
    assert isinstance(value, str) and len(value) >= 16, "persisted opaque identity is missing"
    assert all(part not in value for part in private_values if part)
    return value


def account_id(row):
    return opaque_id(row.get("account_id"), TOKEN, ROTATED, EMAIL, "workspace-a", "workspace-b")


def user_id(row):
    return opaque_id(row.get("user_id"), EMAIL, SEED)


def _account(token=TOKEN, workspace="workspace-a"):
    store.upsert_account(token, token_type="session", plan_type="plus", status="healthy",
                         real_email=EMAIL, refresh_info=json.dumps({"account_id": workspace}))


def _user(email=EMAIL, seed=SEED):
    store.upsert_user_auth(email, seed=seed, password_hash="synthetic-hash", status="active")


def test_tc_016_account_identity_is_persisted_and_exposed_by_existing_reads(db):
    _account()
    row = store.get_account(TOKEN)
    identity = account_id(row)
    assert type(row.get("credential_version")) is int and row["credential_version"] >= 1
    assert account_id(store.list_accounts()[0]) == identity
    with sqlite3.connect(store._db_path()) as connection:
        stored = connection.execute(
            "SELECT account_id,credential_version FROM accounts WHERE token=?", (TOKEN,)).fetchone()
    assert stored == (identity, row["credential_version"])


def test_tc_016_metadata_updates_do_not_rotate_identity_or_credentials(db):
    _account()
    before = store.get_account(TOKEN)
    identity = account_id(before)
    store.upsert_account(TOKEN, nickname="Changed label", note="operator annotation")
    assert store.annotate_account(TOKEN, group_name="new-group")
    after = store.get_account(TOKEN)
    assert account_id(after) == identity
    assert after["credential_version"] == before["credential_version"]
    assert after["nickname"] == "Changed label" and after["group_name"] == "new-group"


def test_tc_016_session_rotation_keeps_account_and_existing_history_identity(db):
    _account()
    before = store.get_account(TOKEN)
    identity = account_id(before)
    store.upsert_user(SEED, current_account=TOKEN, plan_type="plus", status="active")
    store.upsert_conversation("synthetic-conversation", SEED, TOKEN, "Keep history", "1", "2")
    assert store.rename_account(TOKEN, ROTATED)
    after = store.get_account(ROTATED)
    assert account_id(after) == identity
    assert after["credential_version"] == before["credential_version"] + 1
    assert store.get_account(TOKEN) is None
    assert len(store.list_accounts()) == 1
    bound = store.get_user(SEED)["current_account"]
    history = store.list_seed_conversations(SEED)
    assert account_id(store.get_account(bound)) == identity
    assert len(history) == 1 and history[0]["title"] == "Keep history"
    assert account_id(store.get_account(history[0]["account"])) == identity


def test_tc_016_repeated_rotation_request_does_not_bump_version_again(db):
    _account()
    identity = account_id(store.get_account(TOKEN))
    assert store.rename_account(TOKEN, ROTATED)
    version = store.get_account(ROTATED)["credential_version"]
    assert not store.rename_account(TOKEN, ROTATED)
    assert not store.rename_account(ROTATED, ROTATED)
    assert account_id(store.get_account(ROTATED)) == identity
    assert store.get_account(ROTATED)["credential_version"] == version


def test_tc_016_equal_email_different_workspaces_keep_distinct_stable_accounts(db):
    _account(TOKEN, "workspace-a")
    _account(ROTATED, "workspace-b")
    rows = store.list_accounts()
    assert len(rows) == 2
    assert len({account_id(row) for row in rows}) == 2, "email is not a stable workspace identity"
    # This increment adds stable keys; it does not replace legacy selection logic.
    assert {json.loads(row["refresh_info"])["account_id"] for row in rows} == {"workspace-a", "workspace-b"}


def test_tc_016_user_identity_agrees_across_email_and_seed_reads(db):
    _user()
    identity = user_id(store.get_user_auth(EMAIL))
    assert user_id(store.get_user_auth_by_seed(SEED)) == identity
    with sqlite3.connect(store._db_path()) as connection:
        stored = connection.execute("SELECT user_id FROM user_auth WHERE email=?", (EMAIL,)).fetchone()
    assert stored == (identity,)


def test_tc_016_registration_creates_stable_user_without_changing_trial_allowance(db):
    store.create_user_with_trial(EMAIL, password_hash="synthetic-hash", seed=SEED,
                                 status="active", trial_tier="plus", trial_total=3)
    identity = user_id(store.get_user_auth(EMAIL))
    assert user_id(store.get_user_auth_by_seed(SEED)) == identity
    grant = store.get_trial_grant(EMAIL)
    assert grant["total"] == 3 and grant["used"] == 0


def test_tc_016_user_metadata_change_keeps_stable_identity(db):
    _user()
    identity = user_id(store.get_user_auth(EMAIL))
    store.upsert_user_auth(EMAIL, tier_id="pro", password_hash="another-synthetic-hash")
    after = store.get_user_auth(EMAIL)
    assert user_id(after) == identity
    assert after["tier_id"] == "pro" and after["password_hash"] == "another-synthetic-hash"
    assert user_id(store.get_user_auth_by_seed(SEED)) == identity


def test_tc_016_distinct_users_do_not_share_stable_identity(db):
    _user()
    _user("second@example.test", "second-seed")
    first = user_id(store.get_user_auth(EMAIL))
    second = opaque_id(store.get_user_auth("second@example.test").get("user_id"), "second@example.test", "second-seed")
    assert first != second


@pytest.fixture
def legacy_database(tmp_path, monkeypatch):
    """Pre-stable-ID schema, with money, deadlines and consumed trial attempts."""
    path = tmp_path / "legacy-identity.db"
    with sqlite3.connect(path) as connection:
        connection.executescript("""
            CREATE TABLE accounts (
                token TEXT PRIMARY KEY, token_type TEXT, plan_type TEXT, real_email TEXT,
                nickname TEXT, status TEXT NOT NULL DEFAULT 'healthy', proxy_name TEXT,
                proxy_url TEXT, group_name TEXT, impersonate TEXT, user_agent TEXT,
                note TEXT, refresh_info TEXT, fingerprint TEXT, last_health_check INTEGER,
                created_at INTEGER, updated_at INTEGER);
            CREATE TABLE user_auth (
                email TEXT PRIMARY KEY, password_hash TEXT, seed TEXT, tier_id TEXT,
                status TEXT NOT NULL DEFAULT 'active', pw_version INTEGER NOT NULL DEFAULT 1,
                created_at INTEGER, updated_at INTEGER);
            CREATE TABLE orders (
                order_id TEXT PRIMARY KEY, email TEXT, tier_id TEXT, amount TEXT,
                status TEXT NOT NULL DEFAULT 'pending', expires_at INTEGER,
                created_at INTEGER, updated_at INTEGER);
            CREATE TABLE trial_grants (
                email TEXT PRIMARY KEY, seed TEXT, tier TEXT NOT NULL, total INTEGER NOT NULL,
                used INTEGER NOT NULL DEFAULT 0, created_at INTEGER, updated_at INTEGER);
        """)
        connection.execute("INSERT INTO accounts(token,plan_type,real_email,status,created_at,updated_at) VALUES (?,?,?,'healthy',11,12)",
                           (TOKEN, "plus", EMAIL))
        connection.execute("INSERT INTO user_auth(email,password_hash,seed,tier_id,created_at,updated_at) VALUES (?,?,?,'plus',21,22)",
                           (EMAIL, "synthetic-hash", SEED))
        connection.execute("INSERT INTO orders VALUES (?,?,?,'19.90','paid',1800000123,31,32)",
                           ("legacy-order", EMAIL, "plus-shared-1m"))
        connection.execute("INSERT INTO trial_grants VALUES (?,?,'plus',3,2,41,42)", (EMAIL, SEED))
    monkeypatch.setattr(store, "_DB_PATH", str(path))
    monkeypatch.setattr(store, "_INITIALIZED", False)
    return path


def _business_snapshot(path):
    with sqlite3.connect(path) as connection:
        return {
            "orders": connection.execute("SELECT order_id,email,tier_id,amount,status,expires_at,created_at,updated_at FROM orders").fetchall(),
            "trials": connection.execute("SELECT email,seed,tier,total,used,created_at,updated_at FROM trial_grants").fetchall(),
            "account_meta": connection.execute("SELECT token,plan_type,real_email,status,created_at,updated_at FROM accounts").fetchall(),
            "users": connection.execute("SELECT email,password_hash,seed,tier_id,created_at,updated_at FROM user_auth").fetchall(),
        }


def test_tc_016_legacy_backfill_is_restart_safe_without_reissuing_business_rights(legacy_database):
    before = _business_snapshot(legacy_database)
    store.init_db()
    aid = account_id(store.get_account(TOKEN))
    uid = user_id(store.get_user_auth(EMAIL))
    version = store.get_account(TOKEN).get("credential_version")
    assert type(version) is int and version >= 1
    assert _business_snapshot(legacy_database) == before
    store._INITIALIZED = False
    store.init_db()
    assert account_id(store.get_account(TOKEN)) == aid
    assert user_id(store.get_user_auth_by_seed(SEED)) == uid
    assert store.get_account(TOKEN)["credential_version"] == version
    assert _business_snapshot(legacy_database) == before


def test_tc_016_legacy_business_values_survive_schema_initialization(legacy_database):
    before = _business_snapshot(legacy_database)
    store.init_db()
    assert _business_snapshot(legacy_database) == before
    assert store.get_trial_grant(EMAIL)["used"] == 2
    assert store.get_order("legacy-order")["expires_at"] == 1800000123
