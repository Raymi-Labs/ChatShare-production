"""TC-016/007 additive, persistent per-user/tier entitlement ledger.

API: sync_user_entitlements(email, now=...) and read-only
list_user_entitlements(email, now=...) -> {entitlements: [...], conflicts: [...]}.
Orders remain the authority for paid windows. No production migration, full
routing cutover, payment callback rewrite or ambiguous seat assignment is claimed.
"""
import importlib
import json
import sqlite3

import pytest

from utils import globals, store

NOW = 1800000000
EMAIL = "ledger-private-user@example.test"
SEED = "ledger-private-seed"
TOKEN = "sess-ledger-private-account"


@pytest.fixture(autouse=True)
def isolated(db, monkeypatch):
    monkeypatch.setattr(globals, "seed_map", {})
    monkeypatch.setattr(globals, "error_token_list", [])
    monkeypatch.setattr(globals, "antiban_dead_tokens", {})
    monkeypatch.setattr(store.time, "time", lambda: NOW)


def ledger():
    # Lazy import keeps every independently meaningful behavior collected RED
    # while the additive module is not yet implemented.
    return importlib.import_module("utils.entitlement_store")


def customer(email=EMAIL, seed=SEED):
    store.create_user_with_trial(email, password_hash="synthetic", seed=seed,
                                 status="active", trial_tier="plus", trial_total=3)
    with store._connect() as connection:
        connection.execute("UPDATE trial_grants SET used=2 WHERE email=?", (email,))


def paid(order_id, tier="plus", expiry=NOW + 86400, *, email=EMAIL):
    store.create_order(order_id, email, f"{tier}-shared-1m", "19.90", currency="CNY")
    assert store.activate_order(order_id, expiry)


def binding(*, user_tier="plus", account_tier="plus", status="healthy"):
    store.upsert_account(TOKEN, plan_type=account_tier, status=status)
    store.set_memory_policy(TOKEN, {"status": "ok", "reason": "fixture", "settings": {
        "sunshine": False, "moonshine": False}}, NOW)
    store.upsert_user(SEED, current_account=TOKEN, plan_type=user_tier, status="active")
    return store.get_account(TOKEN)["account_id"]


def by_tier(result):
    assert isinstance(result, dict)
    rows = result["entitlements"]
    assert isinstance(rows, list) and isinstance(result["conflicts"], list)
    assert len(rows) == len({row["tier"] for row in rows}), "one user/tier must have one entitlement"
    return {row["tier"]: row for row in rows}


def business_snapshot():
    with sqlite3.connect(store._db_path()) as connection:
        return {
            "orders": connection.execute("SELECT * FROM orders ORDER BY order_id").fetchall(),
            "trials": connection.execute("SELECT * FROM trial_grants ORDER BY email").fetchall(),
            "users": connection.execute("SELECT * FROM users ORDER BY seed").fetchall(),
        }


def assert_redacted_conflicts(result):
    assert result["conflicts"], "ambiguous source data must be visible to reconciliation"
    assert all(isinstance(item, dict) and item.get("code") for item in result["conflicts"])
    rendered = json.dumps(result["conflicts"])
    for private in (EMAIL, SEED, TOKEN, "second-private-user@example.test"):
        assert private not in rendered


def test_tc_016_two_paid_tiers_get_distinct_persistent_entitlement_ids():
    customer()
    paid("plus-order")
    paid("pro-order", "pro", NOW + 172800)
    api = ledger()
    first = api.sync_user_entitlements(EMAIL, now=NOW)
    rows = by_tier(first)
    assert set(rows) == {"plus", "pro"} and first["conflicts"] == []
    assert len({row["entitlement_id"] for row in rows.values()}) == 2
    for tier, row in rows.items():
        assert isinstance(row["entitlement_id"], str) and len(row["entitlement_id"]) >= 16
        assert row["user_id"] == store.get_user_auth(EMAIL)["user_id"]
        assert row["source_order_id"] == f"{tier}-order"
        assert row["status"] == "pending_activation" and row["account_id"] is None
    # A fresh module and new DB connections must read the same persisted IDs.
    api = importlib.reload(api)
    assert by_tier(api.list_user_entitlements(EMAIL, now=NOW)) == rows


def test_tc_016_repeated_sync_preserves_ids_money_deadlines_and_trial_counts():
    customer()
    paid("plus-order")
    before = business_snapshot()
    api = ledger()
    first = api.sync_user_entitlements(EMAIL, now=NOW)
    second = api.sync_user_entitlements(EMAIL, now=NOW + 60)
    assert by_tier(second) == by_tier(first)
    assert business_snapshot() == before
    assert store.get_trial_grant(EMAIL)["used"] == 2


@pytest.mark.parametrize("legacy_tier", ["plus", "pro"])
def test_tc_016_single_old_binding_is_never_cloned_across_two_entitlements(legacy_tier):
    customer()
    paid("plus-order")
    paid("pro-order", "pro")
    aid = binding(user_tier=legacy_tier, account_tier=legacy_tier)
    rows = by_tier(ledger().sync_user_entitlements(EMAIL, now=NOW))
    assert rows[legacy_tier]["account_id"] == aid
    assert rows[legacy_tier]["status"] == "active"
    other = "pro" if legacy_tier == "plus" else "plus"
    assert rows[other]["account_id"] is None and rows[other]["status"] == "pending_activation"
    assert sum(row["account_id"] is not None for row in rows.values()) == 1


@pytest.mark.parametrize("user_tier,account_tier,status", [
    ("unknown", "plus", "healthy"), ("plus", "pro", "healthy"),
    ("plus", "plus", "disabled"), ("plus", "plus", "unhealthy"),
])
def test_tc_016_uncertain_or_unusable_binding_is_not_declared_delivered(user_tier, account_tier, status):
    customer()
    paid("plus-order")
    binding(user_tier=user_tier, account_tier=account_tier, status=status)
    result = ledger().sync_user_entitlements(EMAIL, now=NOW)
    row = by_tier(result)["plus"]
    assert row["account_id"] is None and row["status"] == "pending_activation"
    if user_tier == "unknown" or user_tier != account_tier:
        assert_redacted_conflicts(result)


def test_tc_016_same_seed_owned_by_two_users_never_duplicates_the_old_binding():
    customer()
    store.upsert_user_auth("second-private-user@example.test", seed=SEED,
                           password_hash="synthetic", status="active")
    paid("first-order")
    paid("second-order", email="second-private-user@example.test")
    binding()
    api = ledger()
    for email in (EMAIL, "second-private-user@example.test"):
        result = api.sync_user_entitlements(email, now=NOW)
        assert_redacted_conflicts(result)
        assert all(row["account_id"] is None and row["status"] != "active"
                   for row in by_tier(result).values())


def test_tc_016_same_tier_orders_map_to_one_identity_without_summing_deadlines():
    customer()
    paid("short-order", expiry=NOW + 86400)
    paid("long-order", expiry=NOW + 172800)
    api = ledger()
    result = api.sync_user_entitlements(EMAIL, now=NOW)
    row = by_tier(result)["plus"]
    identity = row["entitlement_id"]
    assert row["expires_at"] == NOW + 172800 and row["source_order_id"] == "long-order"
    store.update_order_status("long-order", "refunded")
    projected = by_tier(api.list_user_entitlements(EMAIL, now=NOW))["plus"]
    assert projected["entitlement_id"] == identity
    assert projected["source_order_id"] == "short-order" and projected["expires_at"] == NOW + 86400
    assert projected["status"] == "pending_activation"


def test_tc_016_expiry_and_refund_are_reprojected_without_a_sync_job():
    customer()
    paid("plus-order", expiry=NOW + 60)
    binding()
    api = ledger()
    row = by_tier(api.sync_user_entitlements(EMAIL, now=NOW))["plus"]
    assert row["status"] == "active"
    assert by_tier(api.list_user_entitlements(EMAIL, now=NOW + 60))["plus"]["status"] == "expired"
    store.update_order_status("plus-order", "refunded")
    assert by_tier(api.list_user_entitlements(EMAIL, now=NOW))["plus"]["status"] == "revoked"


def test_tc_016_unknown_paid_plan_is_reported_without_fabricating_a_tier():
    customer()
    store.create_order("unknown-plan", EMAIL, "legacy-unknown-plan", "39.90")
    store.activate_order("unknown-plan", NOW + 86400)
    before = business_snapshot()
    result = ledger().sync_user_entitlements(EMAIL, now=NOW)
    assert by_tier(result) == {}
    assert_redacted_conflicts(result)
    assert business_snapshot() == before


def test_tc_016_list_is_read_only_and_does_not_create_unsynced_entitlements():
    customer()
    paid("plus-order")
    api = ledger()
    with sqlite3.connect(store._db_path()) as connection:
        before = connection.iterdump()
        snapshot = list(before)
    assert by_tier(api.list_user_entitlements(EMAIL, now=NOW)) == {}
    with sqlite3.connect(store._db_path()) as connection:
        assert list(connection.iterdump()) == snapshot


def test_tc_016_credential_rotation_keeps_entitlement_account_identity():
    customer()
    paid("plus-order")
    aid = binding()
    api = ledger()
    before = by_tier(api.sync_user_entitlements(EMAIL, now=NOW))["plus"]
    assert store.rename_account(TOKEN, "sess-ledger-rotated-account")
    after = by_tier(api.list_user_entitlements(EMAIL, now=NOW))["plus"]
    assert after["entitlement_id"] == before["entitlement_id"]
    assert after["account_id"] == aid and after["status"] == "active"
