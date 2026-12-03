"""TC-005/007/016: explicit, durable per-entitlement seat activation.

This increment proves the allocation core, not payment-event reconstruction,
HTTP handoff, or the complete TC-005 vehicle/product-version model. The public
activation seam returns one existing Entitlement projection (None for a foreign
or unknown ID). Unavailable supply leaves a paid entitlement pending; it must
not manufacture a delivery. Readers and capacity queries open fresh connections.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time

import pytest
from test_memory_fixture_support import prepared_memory_off, benefits_account

from utils import configs, entitlement_store as ledger, seed_lifecycle, store

NOW = 1_800_000_000
DAY = 86_400
ROOT = Path(__file__).resolve().parents[3]


@pytest.fixture(autouse=True)
def isolated(db, monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW)
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 3)
    # Load optional state machines before any allocation transaction takes locks.
    seed_lifecycle._fleet_health()


def customer(name, *, trial=0):
    email, seed = name + "@example.test", name + "-seed"
    store.create_user_with_trial(email, password_hash="synthetic", seed=seed,
                                 status="active", trial_tier="plus", trial_total=trial)
    return email, seed


def account(token, tier="plus", *, status="healthy", memory=True):
    store.upsert_account(token, plan_type=tier, status=status)
    if memory:
        prepared_memory_off(token, now=NOW)
    return store.get_account(token)["account_id"]


def paid(email, order, tier="plus", density="shared", *, expires=NOW + 30 * DAY,
         created=NOW, reserve=False):
    store.create_order(order, email, f"{tier}-{density}-1m", "100",
                       reserve_capacity=reserve)
    with store._connect() as conn:
        conn.execute("UPDATE orders SET created_at=? WHERE order_id=?", (created, order))
    assert store.activate_order(order, expires)
    return by_tier(ledger.sync_user_entitlements(email, now=created))[tier]


def by_tier(result):
    return {item["tier"]: item for item in result["entitlements"]}


def read(email, tier="plus", *, now=NOW):
    return by_tier(ledger.list_user_entitlements(email, now=now))[tier]


def activation_api():
    function = getattr(ledger, "activate_entitlement", None)
    assert callable(function), "Missing explicit per-entitlement seat activation"
    return function


def activate(email, entitlement, *, now=NOW):
    result = activation_api()(email, entitlement["entitlement_id"], now=now)
    assert isinstance(result, dict)
    assert result["entitlement_id"] == entitlement["entitlement_id"]
    return result


def capacity(tier="plus", density="shared", *, now=NOW):
    return seed_lifecycle.capacity_check(tier, density, now=now)


def assert_pending(item):
    assert item["status"] == "pending_activation"
    assert item["account_id"] is None


def legacy_member(name, token, *, density="shared"):
    email, seed = customer(name)
    store.upsert_user(seed, current_account=token, plan_type="plus", status="active")
    return email, paid(email, name + "-paid", density=density)


def test_two_paid_tiers_activate_independently_and_survive_reconciliation():
    email, _ = customer("dual")
    plus_id, pro_id = account("plus-account"), account("pro-account", "pro")
    plus = paid(email, "plus-paid")
    pro = paid(email, "pro-paid", "pro")
    assert_pending(plus)
    assert_pending(pro)
    assert activate(email, plus)["account_id"] == plus_id
    assert_pending(read(email, "pro"))
    assert activate(email, pro)["account_id"] == pro_id
    for _ in range(3):
        result = by_tier(ledger.sync_user_entitlements(email, now=NOW))
        assert {tier: item["account_id"] for tier, item in result.items()} == {
            "plus": plus_id, "pro": pro_id,
        }
        assert all(item["status"] == "active" for item in result.values())
    assert capacity()["used"] == capacity("pro")["used"] == 1


def test_repeated_activation_uses_one_formal_seat():
    email, _ = customer("repeat")
    aid = account("pool")
    ent = paid(email, "repeat-paid")
    for _ in range(4):
        assert activate(email, ent)["account_id"] == aid
    assert read(email)["status"] == "active"
    assert capacity()["used"] == 1
    assert capacity()["vacant"] == 2


def test_legacy_adoption_is_not_cloned_into_two_tiers_regression():
    aid = account("legacy")
    email, ent = legacy_member("legacy-owner", "legacy")
    paid(email, "legacy-pro", "pro")
    for _ in range(3):
        rows = by_tier(ledger.sync_user_entitlements(email, now=NOW))
        assert rows["plus"]["entitlement_id"] == ent["entitlement_id"]
        assert rows["plus"]["account_id"] == aid
        assert_pending(rows["pro"])
    assert capacity()["used"] == 1


def test_activating_adopted_legacy_delivery_does_not_count_it_twice():
    aid = account("legacy")
    email, ent = legacy_member("adopted", "legacy")
    assert activate(email, ent)["account_id"] == aid
    assert capacity()["used"] == 1


def test_foreign_and_unknown_entitlement_ids_cannot_allocate():
    owner, _ = customer("owner")
    stranger, _ = customer("stranger")
    account("pool")
    ent = paid(owner, "owner-paid")
    api = activation_api()
    assert api(stranger, ent["entitlement_id"], now=NOW) is None
    assert api(owner, "missing-entitlement", now=NOW) is None
    assert_pending(read(owner))
    assert capacity()["used"] == 0


@pytest.mark.parametrize("supply", ["absent", "unhealthy", "unknown_tier", "memory_unverified"])
def test_unqualified_supply_cannot_claim_paid_delivery(supply):
    email, _ = customer("waiting")
    if supply != "absent":
        account("pool", "unknown" if supply == "unknown_tier" else "plus",
                status="unhealthy" if supply == "unhealthy" else "healthy",
                memory=supply != "memory_unverified")
    ent = paid(email, "waiting-paid")
    if supply == "memory_unverified":
        assert activate(email, ent)["status"] == "active"
        assert read(email)["status"] == "active"
    else:
        assert_pending(activate(email, ent))
        assert_pending(read(email))


def test_legacy_full_binding_is_respected(monkeypatch):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 1)
    account("pool")
    legacy_member("existing", "pool")
    email, _ = customer("new")
    ent = paid(email, "new-paid")
    assert_pending(activate(email, ent))
    assert capacity()["used"] == 1


def test_other_users_valid_order_hold_is_respected(monkeypatch):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 1)
    account("pool")
    holder, _ = customer("holder")
    store.create_order("held", holder, "plus-shared-1m", "100", reserve_capacity=True)
    email, _ = customer("late-paid")
    ent = paid(email, "late-paid-order")
    assert_pending(activate(email, ent))
    assert capacity()["used"] == 1


def test_own_paid_hold_becomes_one_seat_without_double_counting(monkeypatch):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 1)
    aid = account("pool")
    email, _ = customer("held-owner")
    ent = paid(email, "held-paid", reserve=True)
    assert capacity()["used"] == 1
    assert activate(email, ent)["account_id"] == aid
    assert read(email)["account_id"] == aid
    assert capacity()["used"] == 1


@pytest.mark.parametrize("phase", ["active", "holding"])
def test_renewal_reuses_same_entitlement_and_reserved_account(phase):
    email, _ = customer("renew")
    aid = account("z-original")
    ent = paid(email, "first-period")
    assert activate(email, ent)["account_id"] == aid
    account("a-spare")
    renewal_at = NOW + (DAY if phase == "active" else 30 * DAY + 1)
    prepared_memory_off("z-original", now=renewal_at)
    prepared_memory_off("a-spare", now=renewal_at)
    if phase == "holding":
        assert read(email, now=renewal_at)["status"] == "expired"
        ledger.sync_user_entitlements(email, now=renewal_at)
        assert capacity(now=renewal_at)["used"] == 1
    renewed = paid(email, "renewed-period", created=renewal_at,
                   expires=renewal_at + 30 * DAY)
    assert renewed["entitlement_id"] == ent["entitlement_id"]
    assert activate(email, renewed, now=renewal_at)["account_id"] == aid
    assert read(email, now=renewal_at)["account_id"] == aid
    assert capacity(now=renewal_at)["used"] == 1


def test_unhealthy_existing_delivery_does_not_automatically_switch_accounts():
    email, _ = customer("fault")
    aid = account("z-original")
    ent = paid(email, "fault-paid")
    assert activate(email, ent)["account_id"] == aid
    account("a-replacement")
    store.upsert_account("z-original", status="unhealthy")
    assert_pending(activate(email, ent))
    assert_pending(read(email))
    store.upsert_account("z-original", status="healthy")
    assert activate(email, ent)["account_id"] == aid
    assert capacity()["used"] == 1


def test_after_retention_release_renewal_can_assign_a_new_account():
    email, _ = customer("released")
    original = account("original")
    ent = paid(email, "first-period")
    assert activate(email, ent)["account_id"] == original
    later = NOW + 35 * DAY  # 30-day period plus four-day holding window has ended.
    prepared_memory_off("original", now=later)
    ledger.sync_user_entitlements(email, now=later)
    assert capacity(now=later)["used"] == 0
    store.upsert_account("original", status="unhealthy")
    replacement = account("replacement")
    prepared_memory_off("replacement", now=later)
    renewed = paid(email, "after-release", created=later, expires=later + 30 * DAY)
    assert renewed["entitlement_id"] == ent["entitlement_id"]
    assert activate(email, renewed, now=later)["account_id"] == replacement
    assert read(email, now=later)["account_id"] == replacement


def test_credential_rotation_preserves_entitlement_account_and_capacity():
    email, _ = customer("rotate")
    aid = account("original-token")
    ent = paid(email, "rotate-paid")
    assert activate(email, ent)["account_id"] == aid
    assert store.rename_account("original-token", "rotated-token")
    prepared_memory_off("rotated-token", now=NOW)
    assert store.get_account("rotated-token")["account_id"] == aid
    assert read(email)["account_id"] == aid
    assert activate(email, ent)["account_id"] == aid
    assert capacity()["used"] == 1


def test_full_formal_supply_does_not_block_separate_welfare_trial(monkeypatch):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 1)
    account("pool")
    email, _ = customer("paid")
    ent = paid(email, "paid-order")
    assert activate(email, ent)["status"] == "active"
    account("benefits")
    benefits_account("benefits", now=NOW)
    before = capacity()
    trial_email, trial_seed = customer("trial", trial=3)
    assert seed_lifecycle.route_seed(trial_seed, 1, now=NOW) == "benefits"
    assert store.reserve_trial("trial-attempt", trial_email, trial_seed, 1)
    assert capacity() == before
    assert ledger.sync_user_entitlements(trial_email, now=NOW)["entitlements"] == []


def test_explicit_solo_delivery_excludes_trial_and_other_formal_members():
    email, _ = customer("solo")
    account("pool")
    ent = paid(email, "solo-paid", density="solo")
    assert activate(email, ent)["status"] == "active"
    _, trial_seed = customer("trial", trial=3)
    with pytest.raises(seed_lifecycle.LifecycleDenied):
        seed_lifecycle.route_seed(trial_seed, 3, now=NOW)
    other, _ = customer("other")
    other_ent = paid(other, "other-paid")
    assert_pending(activate(other, other_ent))
    assert capacity()["used"] == 1


def test_admitted_trial_blocks_repurposing_until_execution_settles():
    from utils import promotion_pool, promotions
    aid = account("pool")
    benefits_account("pool", now=NOW)
    trial_email, trial_seed = customer("trial", trial=3)
    seed_lifecycle.route_seed(trial_seed, 3, now=NOW)
    assert store.reserve_trial("in-flight", trial_email, trial_seed, 1)
    email, _ = customer("solo")
    ent = paid(email, "solo-paid", density="solo")
    assert_pending(activate(email, ent))
    with pytest.raises(promotions.PromotionError):
        promotion_pool.set_purpose(aid, "paid", now=NOW)
    assert store.settle_trial_reservation("in-flight", trial_seed)
    promotion_pool.set_purpose(aid, "paid", now=NOW)
    assert activate(email, ent)["status"] == "active"


def test_least_occupied_compatible_vehicle_is_selected_first():
    account("z-populated")
    legacy_member("first", "z-populated")
    account("a-empty")
    email, _ = customer("second")
    ent = paid(email, "second-paid")
    assert activate(email, ent)["account_id"] == store.get_account("a-empty")["account_id"]
    assert capacity()["used"] == 2


def test_expired_entitlement_is_not_reactivated_without_renewal():
    email, _ = customer("expired")
    account("pool")
    ent = paid(email, "expired-paid", expires=NOW - 1, created=NOW - 30 * DAY)
    result = activate(email, ent)
    assert result["status"] == "expired"
    assert result["account_id"] is None
    assert read(email)["status"] == "expired"
    assert capacity()["used"] == 0


def test_sync_alone_does_not_allocate_a_newly_available_account_regression():
    email, _ = customer("not-yet-delivered")
    paid(email, "waiting-order")
    account("pool")
    for _ in range(3):
        assert_pending(by_tier(ledger.sync_user_entitlements(email, now=NOW))["plus"])
    assert capacity()["used"] == 0


def test_processes_competing_for_final_seat_cannot_oversell(monkeypatch, tmp_path):
    activation_api()  # Missing feature is an assertion, never a child ImportError.
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 1)
    aid = account("pool")
    claims = []
    for number in range(6):
        email, _ = customer(f"racer-{number}")
        claims.append((email, paid(email, f"race-{number}")["entitlement_id"]))
    code = """
import json, sys, time
from pathlib import Path
from utils import configs, entitlement_store as ledger, seed_lifecycle
time.time = lambda: int(sys.argv[3])
configs.max_shared_seeds_per_account = 1
seed_lifecycle._fleet_health()
Path(sys.argv[4]).touch()
sys.stdin.readline()
result = ledger.activate_entitlement(sys.argv[1], sys.argv[2], now=int(sys.argv[3]))
print(json.dumps(result), flush=True)
"""
    environment = {**os.environ, "FLEET_DB_PATH": store._db_path(),
                   "PYTHONPATH": str(ROOT), "PYTHON_DOTENV_DISABLED": "1"}
    processes = []
    try:
        markers = [tmp_path / f"ready-{number}" for number in range(len(claims))]
        for (email, eid), marker in zip(claims, markers):
            processes.append(subprocess.Popen(
                [sys.executable, "-c", code, email, eid, str(NOW), str(marker)],
                env=environment, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, text=True,
            ))
        # All independent interpreters must reach the barrier before release.
        # A module import or process launch failure is not a capacity result.
        deadline = time.monotonic() + 20
        while not all(marker.exists() for marker in markers):
            assert time.monotonic() < deadline, "Contender startup timed out"
            assert all(process.poll() is None for process in processes), "Contender exited before barrier"
            time.sleep(0.01)
        # Separate Python processes do not share the store's threading lock.
        for process in processes:
            process.stdin.write("go\n")
            process.stdin.flush()
        results = []
        for process in processes:
            out, err = process.communicate(timeout=30)
            assert process.returncode == 0, err
            results.append(json.loads(out.strip().splitlines()[-1]))
        assert sum(item["status"] == "active" for item in results) == 1
        assert sum(item["status"] == "pending_activation" for item in results) == 5
        persisted = [read(email) for email, _ in claims]
        assert [item["account_id"] for item in persisted if item["status"] == "active"] == [aid]
        assert capacity()["used"] == 1
        assert capacity()["vacant"] == 0
    finally:
        for process in processes:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
