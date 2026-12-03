"""TC-016: a temporarily unsafe adopted binding may recover only in place."""
from __future__ import annotations

import importlib

import pytest

from test_memory_fixture_support import prepared_memory_off
from utils import store
from gateway.memory_policy import MEMORY_PROOF_SECONDS


NOW = 1_800_000_000
EMAIL = "ledger-recovery@example.test"
SEED = "ledger-recovery-seed"
TOKEN = "sess-ledger-recovery-account"


def ledger():
    return importlib.import_module("utils.entitlement_store")


def row(result):
    rows = result["entitlements"]
    assert len(rows) == 1
    return rows[0]


@pytest.fixture(autouse=True)
def adopted_binding(db):
    db.create_user_with_trial(EMAIL, password_hash="synthetic", seed=SEED, status="active",
                              trial_tier="plus", trial_total=3)
    db.upsert_account(TOKEN, plan_type="plus", status="healthy")
    prepared_memory_off(TOKEN, now=NOW)
    db.upsert_user(SEED, current_account=TOKEN, plan_type="plus", status="active")
    db.create_order("recovery-order", EMAIL, "plus-shared-1m", "10", status="pending")
    assert db.activate_order("recovery-order", NOW + 86400)


def _adopted():
    first = row(ledger().sync_user_entitlements(EMAIL, now=NOW))
    assert first["status"] == "active" and first["account_id"]
    return first


def test_tc_016_expired_memory_evidence_does_not_block_the_same_adopted_account():
    first = _adopted()
    api = ledger()

    unavailable = row(api.sync_user_entitlements(EMAIL, now=NOW + MEMORY_PROOF_SECONDS + 1))
    assert unavailable["status"] == "active" and unavailable["account_id"] == first["account_id"]
    assert row(api.list_user_entitlements(EMAIL, now=NOW + MEMORY_PROOF_SECONDS + 1)) == unavailable

    prepared_memory_off(TOKEN, now=NOW + MEMORY_PROOF_SECONDS + 2)
    restored = row(api.sync_user_entitlements(EMAIL, now=NOW + MEMORY_PROOF_SECONDS + 2))
    assert restored["entitlement_id"] == first["entitlement_id"]
    assert restored["account_id"] == first["account_id"] and restored["status"] == "active"


def test_tc_016_temporary_unhealthy_state_recovers_in_place_after_a_healthy_probe():
    first = _adopted()
    api = ledger()
    assert store.set_account_status(TOKEN, "unhealthy")

    unavailable = row(api.sync_user_entitlements(EMAIL, now=NOW))
    assert unavailable["status"] == "pending_activation" and unavailable["account_id"] is None
    assert row(api.list_user_entitlements(EMAIL, now=NOW)) == unavailable

    assert store.set_account_status(TOKEN, "healthy")
    restored = row(api.sync_user_entitlements(EMAIL, now=NOW + 1))
    assert restored["entitlement_id"] == first["entitlement_id"]
    assert restored["account_id"] == first["account_id"] and restored["status"] == "active"


def test_tc_016_recreated_account_never_reclaims_an_adopted_binding():
    _adopted()
    store.delete_account(TOKEN)
    store.upsert_account(TOKEN, plan_type="plus", status="healthy")
    prepared_memory_off(TOKEN, now=NOW + 1)

    projected = row(ledger().sync_user_entitlements(EMAIL, now=NOW + 1))
    assert projected["status"] == "pending_activation" and projected["account_id"] is None


def test_tc_016_tier_mismatch_or_shared_seed_owner_never_recovers_a_binding():
    _adopted()
    store.upsert_user(SEED, plan_type="pro")
    tier_mismatch = row(ledger().sync_user_entitlements(EMAIL, now=NOW + 1))
    assert tier_mismatch["status"] == "pending_activation" and tier_mismatch["account_id"] is None

    store.upsert_user(SEED, plan_type="plus")
    store.upsert_user_auth("other-owner@example.test", password_hash="synthetic", seed=SEED,
                           status="active")
    shared_owner = row(ledger().sync_user_entitlements(EMAIL, now=NOW + 2))
    assert shared_owner["status"] == "pending_activation" and shared_owner["account_id"] is None
    assert {item["code"] for item in ledger().list_user_entitlements(EMAIL, now=NOW + 2)["conflicts"]} \
        >= {"ambiguous_seed_owner"}


def test_tc_016_refunded_order_never_reactivates_after_memory_and_health_recover():
    _adopted()
    store.update_order_status("recovery-order", "refunded")
    prepared_memory_off(TOKEN, now=NOW + 1)
    assert store.set_account_status(TOKEN, "healthy")

    projected = row(ledger().sync_user_entitlements(EMAIL, now=NOW + 1))
    assert projected["status"] == "revoked" and projected["account_id"] is None
