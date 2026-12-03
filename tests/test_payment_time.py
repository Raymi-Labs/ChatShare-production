"""Cross-boundary regressions for the internal verified payment seam."""
from dataclasses import FrozenInstanceError
import time

import pytest
from test_memory_fixture_support import prepared_memory_off

from utils import configs, entitlement_store, entitlements, payment, plans, seed_lifecycle, store

NOW = 1_800_000_000
DAY = 86400
EMAIL = 'window@example.test'
SEED = 'window-user'


@pytest.fixture(autouse=True)
def isolated(db, monkeypatch):
    monkeypatch.setattr(time, 'time', lambda: NOW)
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    seed_lifecycle._fleet_health()
    store.create_user_with_trial(EMAIL, password_hash='synthetic', seed=SEED,
                                 status='active', trial_tier='plus', trial_total=3)
    store.upsert_account('window-account', plan_type='plus', status='healthy')
    prepared_memory_off('window-account', now=NOW)


def order(oid, plan='plus-shared-1d'):
    store.create_order(oid, EMAIL, plan, '2.00', payment_provider='epay', currency='CNY')


def receipt(oid, paid_at=NOW, **kwargs):
    return payment.VerifiedPaymentReceipt(
        order_id=oid, provider='epay', transaction_id=kwargs.get('transaction_id', 'tx-' + oid),
        amount_minor=200, currency='CNY', paid_at=paid_at,
        time_source='' if paid_at is None else 'provider_query')


def settle(oid, paid_at=NOW, now=NOW + 1000):
    return store.settle_verified_payment(receipt(oid, paid_at), now=now)


def test_unknown_time_is_money_without_entitlement_or_routing_access():
    order('unknown')
    assert settle('unknown', None)
    assert store.get_order('unknown')['status'] == 'paid'
    assert entitlements.active_orders(EMAIL, NOW) == []
    assert entitlements.effective_tier(SEED, NOW) == ''
    assert entitlement_store.list_user_entitlements(EMAIL, NOW)['entitlements'] == []
    with pytest.raises(seed_lifecycle.LifecycleDenied):
        seed_lifecycle.route_seed(SEED, 3, now=NOW)
    assert seed_lifecycle.capacity_check('plus', 'shared', now=NOW)['used'] == 0


def test_snapshot_keeps_authorization_and_allocation_after_catalog_delisting(monkeypatch):
    order('delisted')
    monkeypatch.setattr(plans, 'plan_detail', lambda _: None)
    assert settle('delisted')
    assert entitlements.active_orders(EMAIL, NOW)[0]['_expires'] == NOW + DAY
    item = entitlement_store.list_user_entitlements(EMAIL, NOW)['entitlements'][0]
    assert item['expires_at'] == NOW + DAY
    assert entitlement_store.activate_entitlement(EMAIL, item['entitlement_id'], NOW)['status'] == 'active'
    assert store.get_order('delisted')['activation_status'] == 'active'


def test_out_of_order_projection_keeps_existing_admin_expiry_delta():
    order('late')
    order('early')
    assert settle('late', NOW + 100)
    with store._connect() as conn:
        conn.execute("UPDATE orders SET expires_at=expires_at+10800 WHERE order_id='late'")
    assert settle('early', NOW + 10)
    assert store.get_order('early')['expires_at'] == NOW + 10 + DAY
    assert store.get_order('late')['expires_at'] == NOW + 10 + 2 * DAY + 10800
    assert not settle('early', NOW + 10)
    assert store.get_order('late')['expires_at'] == NOW + 10 + 2 * DAY + 10800


def test_unexplained_start_edit_preserves_existing_window_and_new_money_fact():
    order('existing')
    assert settle('existing')
    with store._connect() as conn:
        conn.execute("UPDATE orders SET service_start_at=service_start_at+1 WHERE order_id='existing'")
    before = store.get_order('existing')
    order('next')
    assert settle('next', NOW + 10)
    assert store.get_order('existing') == before
    assert store.get_order('next')['expires_at'] is None
    assert store.get_payment_receipt('epay', 'tx-next')['payment_status'] == 'window_reconciliation_required'
    assert len(entitlements.active_orders(EMAIL, NOW + 20)) == 1


@pytest.mark.parametrize('status', ['expired', 'failed', 'refunded', 'refunding'])
def test_first_late_receipt_records_exception_without_reopening_closed_order(status):
    order('closed')
    store.update_order_status('closed', status)
    before = store.get_order('closed')
    assert settle('closed')
    assert store.get_order('closed') == before
    assert store.get_payment_receipt('epay', 'tx-closed')['payment_status'] == 'exception_review'
    assert entitlement_store.list_user_entitlements(EMAIL, NOW)['entitlements'] == []


def test_same_order_cannot_gain_time_from_another_transaction():
    order('once')
    assert settle('once')
    before = store.get_order('once')
    with pytest.raises(payment.PaymentError):
        store.settle_verified_payment(receipt('once', transaction_id='second-tx'), now=NOW + 1000)
    assert store.get_order('once') == before
    assert store.get_payment_receipt('epay', 'second-tx') is None


def test_existing_provider_transaction_index_remains_authoritative():
    order('one')
    store.bind_payment_transaction('paytxn:epay:tx-one', 'another-order')
    with pytest.raises(payment.PaymentError):
        settle('one')
    assert store.get_payment_receipt('epay', 'tx-one') is None
    assert store.get_order('one')['status'] == 'pending'


def test_receipt_entitlement_and_legacy_indexes_rollback_as_one_transaction():
    order('failed')
    with store._connect() as conn:
        conn.execute("CREATE TRIGGER reject_source BEFORE INSERT ON entitlement_orders "
                     "BEGIN SELECT RAISE(ABORT, 'synthetic source failure'); END")
    with pytest.raises(store.StoreError, match='settlement unavailable'):
        settle('failed')
    assert store.get_payment_receipt('epay', 'tx-failed') is None
    assert store.get_order('failed')['status'] == 'pending'
    assert store.get_meta('paytxn:epay:tx-failed') is None
    assert store.get_meta('ordertxn:failed') is None


def test_verified_renewal_time_preserves_original_seat_after_late_callback():
    order('first', 'plus-shared-1w')
    assert settle('first', now=NOW)
    ent = entitlement_store.list_user_entitlements(EMAIL, NOW)['entitlements'][0]
    bound = entitlement_store.activate_entitlement(EMAIL, ent['entitlement_id'], NOW)
    assert bound['status'] == 'active'
    order('renewal', 'plus-shared-1w')
    callback_at = NOW + 9 * DAY
    prepared_memory_off('window-account', now=callback_at)
    # Payment is in holding; the callback arrives after its old retention ends.
    assert settle('renewal', NOW + 7 * DAY + 1, now=callback_at)
    current = entitlement_store.list_user_entitlements(EMAIL, callback_at)['entitlements'][0]
    assert current['account_id'] == bound['account_id']
    assert current['status'] == 'active'
    assert store.get_order('renewal')['service_start_at'] == NOW + 7 * DAY + 1
    assert seed_lifecycle.capacity_check('plus', 'shared', now=callback_at)['used'] == 1


def test_verified_receipt_is_frozen():
    value = receipt('immutable')
    with pytest.raises(FrozenInstanceError):
        value.paid_at = NOW + 1
