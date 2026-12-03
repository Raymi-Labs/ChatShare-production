"""Renewal settlement at the holding boundary.

These tests cover PRD REQ-002 and Solution Design section 5.2 through the
legacy/local-mock settlement path: an expired period restarts at new payment. They intentionally stay separate from the seat-state tests because
``utils.store.settle_order`` is owned by the session/order worker.
"""

import pytest

from utils import store

NOW = 1_700_000_000
DAY = 86400


@pytest.fixture(autouse=True)
def settlement_clock(monkeypatch):
    monkeypatch.setattr(store.time, "time", lambda: NOW)


def _paid_order(order_id, email, plan_id, *, start, expires):
    with store._connect() as conn:
        conn.execute(
            "INSERT INTO orders "
            "(order_id, email, tier_id, amount, status, expires_at, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (order_id, email, plan_id, "1000", "paid", expires, start, NOW - 1),
        )


def _pending_order(order_id, email, plan_id):
    store.create_order(order_id, email, plan_id, "1000", status="pending")


def _expiry(order_id):
    return store.get_order(order_id, strict=True)["expires_at"]


def test_monthly_renewal_during_holding_starts_at_new_payment(db):
    """Retention reserves the seat; it does not consume the newly purchased time."""
    email = "monthly@example.test"
    original_expiry = NOW - DAY
    _paid_order(
        "ord_original", email, "plus-shared-1m",
        start=original_expiry - 30 * DAY, expires=original_expiry,
    )
    _pending_order("ord_renewal", email, "plus-shared-1m")

    assert store.settle_order("ord_renewal", now=NOW)
    assert _expiry("ord_renewal") == NOW + 30 * DAY


def test_weekly_renewal_during_holding_starts_at_new_payment(db):
    """An expired weekly period restarts at payment even inside its retention day."""
    email = "weekly@example.test"
    original_expiry = NOW - DAY // 2
    _paid_order(
        "ord_original", email, "plus-shared-1w",
        start=original_expiry - 7 * DAY, expires=original_expiry,
    )
    _pending_order("ord_renewal", email, "plus-shared-1w")

    assert store.settle_order("ord_renewal", now=NOW)
    assert _expiry("ord_renewal") == NOW + 7 * DAY


def test_expired_stacked_period_renews_from_new_payment(db):
    """Previous stacking does not turn an expired period into an active renewal."""
    email = "stacked@example.test"
    first_expiry = NOW - 31 * DAY
    stacked_expiry = first_expiry + 30 * DAY
    _paid_order(
        "ord_first", email, "plus-shared-1m",
        start=first_expiry - 30 * DAY, expires=first_expiry,
    )
    # This row models an advance renewal: created before its service period starts,
    # while settlement materializes expiry from the prior period's expiry.
    _paid_order(
        "ord_stacked", email, "plus-shared-1m",
        start=first_expiry - 10 * DAY, expires=stacked_expiry,
    )
    _pending_order("ord_renewal", email, "plus-shared-1m")

    assert store.settle_order("ord_renewal", now=NOW)
    assert _expiry("ord_renewal") == NOW + 30 * DAY
