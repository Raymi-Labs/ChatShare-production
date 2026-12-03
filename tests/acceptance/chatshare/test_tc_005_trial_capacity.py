"""TC-005: trial execution must not consume formal SaaS inventory.

These acceptance tests use the lifecycle, checkout-reservation and admin
projection entry points against a fresh SQLite database. They intentionally
describe the TC-005 trial-capacity policy before its production implementation.
"""
from __future__ import annotations

import time

import pytest

from test_memory_fixture_support import prepared_memory_off, benefits_account

import app  # noqa: F401 -- initialize route registration before admin projection import
from gateway import admin
from utils import configs, seed_lifecycle, store


NOW = 1_800_000_000
DAY = 86_400


@pytest.fixture(autouse=True)
def fixed_clock(monkeypatch):
    monkeypatch.setattr(time, "time", lambda: NOW)
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 1, raising=False)


def account(token: str, *, real_email: str = "", benefits: bool = False) -> None:
    store.upsert_account(token, plan_type="plus", status="healthy", real_email=real_email)
    prepared_memory_off(token, now=NOW)
    if benefits:
        benefits_account(token, now=NOW)


def user(email: str, seed: str, *, trial_total: int) -> None:
    store.create_user_with_trial(
        email,
        password_hash="synthetic-password-hash",
        seed=seed,
        status="active",
        trial_tier="plus",
        trial_total=trial_total,
    )


def paid_binding(email: str, seed: str, token: str, plan_id: str = "plus-solo-1m") -> None:
    """Create one live formal seat through the normal order representation."""
    store.upsert_user(seed, current_account=token, plan_type="plus", status="active")
    order_id = "paid-" + seed
    store.create_order(order_id, email, plan_id, "1", status="pending")
    assert store.activate_order(order_id, NOW + 30 * DAY)


def reserve_order(order_id: str, email: str, plan_id: str) -> None:
    """Create the order too: a reservation without its order cannot occupy supply."""
    assert store.create_order(order_id, email, plan_id, '1',
                              if_absent=True, reserve_capacity=True)


def test_full_paid_supply_leaves_separate_trial_supply_and_formal_capacity_unchanged(db):
    account("pool-plus")
    user("member@example.test", "member-seed", trial_total=0)
    paid_binding("member@example.test", "member-seed", "pool-plus", "plus-shared-1m")
    before = seed_lifecycle.capacity_check("plus", "shared", now=NOW)
    assert {key: before[key] for key in ("ok", "reason", "used", "capacity", "vacant")} == {
        "ok": False, "reason": "sold_out", "used": 1, "capacity": 1, "vacant": 0,
    }

    account("benefits-plus", benefits=True)
    user("trial@example.test", "trial-seed", trial_total=3)
    assert seed_lifecycle.route_seed("trial-seed", 1, now=NOW) == "benefits-plus"

    assert seed_lifecycle.capacity_check("plus", "shared", now=NOW) == before
    snapshot = seed_lifecycle.snapshot_seat_occupancy(now=NOW)
    assert snapshot["seats"]["trial"] == 1
    assert snapshot["occupied"] == 1
    assert admin._seat_counters()["occupied"] == 1


@pytest.mark.parametrize("occupancy", ["active", "holding", "order_reservation"])
def test_solo_inventory_with_formal_claim_never_admits_a_trial(db, occupancy):
    account("pool-plus")
    user("formal@example.test", "formal-seed", trial_total=0)
    if occupancy == "active":
        paid_binding("formal@example.test", "formal-seed", "pool-plus")
    elif occupancy == "holding":
        paid_binding("formal@example.test", "formal-seed", "pool-plus")
        store.upsert_user("formal-seed", status="holding")
        with store._WRITE_LOCK, store._connect() as conn:
            conn.execute(
                "UPDATE orders SET created_at=?, expires_at=? WHERE order_id=?",
                (NOW - 31 * DAY, NOW - DAY, "paid-formal-seed"),
            )
    else:
        assert store.create_order(
            "formal-prepaid", "formal@example.test", "plus-solo-1m", "1",
            if_absent=True, reserve_capacity=True,
        )

    user("trial@example.test", "trial-seed", trial_total=3)
    with pytest.raises(seed_lifecycle.LifecycleDenied):
        seed_lifecycle.route_seed("trial-seed", 1, now=NOW)


def test_open_trial_isolated_from_formal_checkout_reservations(db):
    account("pool-plus", benefits=True)
    account("formal-plus")
    user("trial@example.test", "trial-seed", trial_total=3)
    assert seed_lifecycle.route_seed("trial-seed", 1, now=NOW) == "pool-plus"
    assert store.get_user("trial-seed")["current_account"] == "pool-plus"
    assert store.reserve_trial("trial-in-flight", "trial@example.test", "trial-seed", 1)
    assert seed_lifecycle.capacity_check("plus", "shared", now=NOW)["used"] == 0
    user("solo@example.test", "solo-seed", trial_total=0)
    user("shared@example.test", "shared-seed", trial_total=0)

    reserve_order("solo-order", "solo@example.test", "plus-solo-1m")
    reserve_order("shared-order", "shared@example.test", "plus-shared-1m")
    assert store.get_meta("checkout.capacity.v1:solo-order") is not None
    assert store.get_meta("checkout.capacity.v1:shared-order") is None


@pytest.mark.parametrize("terminal", ["released", "settled"])
def test_terminal_trial_history_does_not_lock_repurposing_to_formal_inventory(db, terminal):
    account("pool-plus", benefits=True)
    user("trial@example.test", "trial-seed", trial_total=3)
    assert seed_lifecycle.route_seed("trial-seed", 1, now=NOW) == "pool-plus"
    assert store.get_user("trial-seed")["current_account"] == "pool-plus"
    assert store.reserve_trial("trial-" + terminal, "trial@example.test", "trial-seed", 1)
    if terminal == "released":
        assert store.release_trial_reservation("trial-released", "trial-seed")
    else:
        assert store.settle_trial_reservation("trial-settled", "trial-seed")
    from utils import promotion_pool
    promotion_pool.set_purpose(store.get_account("pool-plus")["account_id"], "paid", now=NOW)
    user("solo@example.test", "solo-seed", trial_total=0)

    assert store.create_order(
        "solo-after-" + terminal, "solo@example.test", "plus-solo-1m", "1",
        if_absent=True, reserve_capacity=True,
    )
    user("later-trial@example.test", "later-trial-seed", trial_total=3)
    with pytest.raises(seed_lifecycle.LifecycleDenied):
        seed_lifecycle.route_seed("later-trial-seed", 1, now=NOW)


def test_sibling_token_cannot_bypass_open_trial_reservation_and_admin_shows_it(db):
    account("pool-primary", real_email="same-upstream@example.test", benefits=True)
    account("pool-sibling", real_email="same-upstream@example.test", benefits=True)
    user("trial@example.test", "trial-seed", trial_total=3)
    assert seed_lifecycle.route_seed("trial-seed", 1, now=NOW) == "pool-primary"
    assert store.get_user("trial-seed")["current_account"] == "pool-primary"
    assert store.reserve_trial("trial-sibling", "trial@example.test", "trial-seed", 1)
    user("solo@example.test", "solo-seed", trial_total=0)
    user("shared@example.test", "shared-seed", trial_total=0)

    reserve_order("solo-sibling-order", "solo@example.test", "plus-solo-1m")
    reserve_order("shared-sibling-order", "shared@example.test", "plus-shared-1m")
    assert store.get_meta("checkout.capacity.v1:solo-sibling-order") is None
    assert store.get_meta("checkout.capacity.v1:shared-sibling-order") is None
    from utils import promotion_pool, promotions
    with pytest.raises(promotions.PromotionError):
        promotion_pool.set_purpose(store.get_account("pool-sibling")["account_id"], "paid", now=NOW)

    lifecycle = admin._operator_lifecycle("trial@example.test", "trial-seed")
    assert lifecycle["trial"]["reserved"] == 1
    assert lifecycle["seed"]["bound"] is True
