"""Background first delivery does not promote legacy money or released Seats."""
import asyncio
import time

import pytest
from test_memory_fixture_support import prepared_memory_off

from utils import configs, entitlement_store, payment, plans, seat_store, store

NOW = 1_800_000_000
EMAIL = 'pending@example.test'


@pytest.fixture(autouse=True)
def isolated(db, monkeypatch):
    monkeypatch.setattr(time, 'time', lambda: NOW)
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    store.create_user_with_trial(EMAIL, password_hash='synthetic', seed='pending',
                                 status='active', trial_tier='plus', trial_total=0)
    store.upsert_account('ready-plus', plan_type='plus', status='healthy')
    prepared_memory_off('ready-plus', now=NOW)


def paid():
    detail = plans.plan_detail('plus-shared-1d')
    store.create_order('pending-order', EMAIL, detail['id'], str(detail['price']),
                       payment_provider='epay', payment_method='alipay', currency='CNY')
    assert store.settle_verified_payment(payment.VerifiedPaymentReceipt(
        order_id='pending-order', provider='epay', transaction_id='pending-txn',
        amount_minor=detail['amount_minor'], currency='CNY', paid_at=NOW,
        time_source='provider_callback'), now=NOW)
    return entitlement_store.list_user_entitlements(EMAIL, NOW)['entitlements'][0]['entitlement_id']


def scan():
    return asyncio.run(entitlement_store.activate_pending_entitlements(now=NOW))


@pytest.mark.parametrize('mutation', [
    "DELETE FROM payment_receipts",
    "UPDATE payment_receipts SET payment_status='window_reconciliation_required'",
    "UPDATE payment_receipts SET paid_at=paid_at-1",
    "UPDATE entitlement_orders SET invalidated=1",
    "UPDATE entitlement_orders SET source_email='other@example.test'",
    "UPDATE user_entitlements SET delivery_state='invalidated'",
])
def test_missing_or_inconsistent_payment_source_is_not_retried(mutation):
    eid = paid()
    with store._connect() as conn:
        conn.execute(mutation)
    assert scan()['checked'] == 0
    with store._connect() as conn:
        assert seat_store.get(conn, eid) is None


def test_released_delivery_requires_explicit_reactivation():
    eid = paid()
    assert entitlement_store.activate_entitlement(EMAIL, eid, NOW)['status'] == 'active'
    with store._connect() as conn:
        conn.execute('UPDATE entitlement_seats SET released=1,generation=generation+1')
        conn.execute("UPDATE orders SET activation_status='pending'")
        before = seat_store.get(conn, eid)
    assert scan()['checked'] == 0
    with store._connect() as conn:
        assert seat_store.get(conn, eid) == before


def test_cancelled_runner_does_not_swallow_cancellation(monkeypatch):
    paid()

    def cancelled(*args):
        raise asyncio.CancelledError()

    monkeypatch.setattr(entitlement_store, 'activate_entitlement', cancelled)
    with pytest.raises(asyncio.CancelledError):
        scan()
