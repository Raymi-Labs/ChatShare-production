"""TC-006: durable verified payment facts and event-time service windows.

This increment exercises the trusted adapter -> SQLite seam, not provider
signature verification. VerifiedPaymentReceipt is an internal typed fact with
integer minor units; settle_verified_payment owns snapshot validation, unique
transaction binding and materialization in one transaction. A returned True
means a new fact was recorded, not that an account was delivered. Orders retain
legacy status='paid' with a separate activation_status. Callback arrival time
must never stand in for an absent paid_at. Real provider adapters and audited
compensation operations need their own acceptance increment.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from threading import Barrier

import pytest

from test_memory_fixture_support import prepared_memory_off
from utils import configs, payment, plans, seed_lifecycle, store

DAY = 86400
PAID = 1_800_000_000
EMAIL = 'receipt-buyer@example.test'


@pytest.fixture
def fleet(db, monkeypatch):
    monkeypatch.setattr(store.time, 'time', lambda: PAID - 100)
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 10)
    for tier in ('plus', 'pro'):
        token = 'receipt-' + tier
        store.upsert_account(token, plan_type=tier, status='healthy')
        prepared_memory_off(token, now=PAID)
    store.create_user_with_trial(EMAIL, password_hash='synthetic', seed='receipt-user',
                                 status='active', trial_tier='plus', trial_total=0)


def _order(oid, plan='plus-shared-1d', *, amount='2.00'):
    store.create_order(oid, EMAIL, plan, amount, payment_provider='epay',
                       payment_method='alipay', currency='CNY')


def _receipt(oid, **changes):
    factory = getattr(payment, 'VerifiedPaymentReceipt', None)
    assert callable(factory), 'TC-006 needs a typed verified-payment receipt with trustworthy event time'
    fields = dict(order_id=oid, provider='epay', transaction_id='txn-' + oid,
                  amount_minor=200, currency='CNY', paid_at=PAID,
                  time_source='provider_query')
    fields.update(changes)
    return factory(**fields)


def _settle(receipt, now=PAID + 300):
    settle = getattr(store, 'settle_verified_payment', None)
    assert callable(settle), 'TC-006 needs atomic durable receipt settlement'
    return settle(receipt, now=now)


def _fact(txid):
    read = getattr(store, 'get_payment_receipt', None)
    assert callable(read), 'verified facts must be queryable after reopening SQLite'
    return read('epay', txid)


def _fresh(oid):
    # get_order opens a new SQLite connection: assertions never rely on a cache.
    return store.get_order(oid, strict=True)


def _rejected(oid, **changes):
    try:
        receipt = _receipt(oid, **changes)
        assert not _settle(receipt)
    except (payment.PaymentError, store.StoreError, ValueError):
        pass
    assert _fresh(oid)['status'] != 'paid'
    assert _fresh(oid)['expires_at'] is None


@pytest.mark.parametrize('days', [1, 7, 30, 90, 365])
def test_tc_006_exact_duration_starts_at_verified_paid_time(fleet, days):
    # Use the public catalog seam and real order snapshot for each approved term.
    # A distinct vehicle size keeps this synthetic price independent of defaults.
    plan_id = 'verified-duration-' + str(days)
    plans.save_plan(plan_id, tier='plus', density='shared', seat_count=11,
                    duration_days=days, amount_minor=200, currency='CNY', listed=True)
    _order('duration', plan_id)
    receipt = _receipt('duration')
    assert _settle(receipt, now=PAID + 700)
    fresh = _fresh('duration')
    assert fresh['service_start_at'] == PAID
    assert fresh['expires_at'] == PAID + days * DAY
    assert fresh['verified_paid_at'] == PAID
    assert fresh['payment_time_source'] == 'provider_query'
    assert fresh['duration_seconds'] == days * DAY
    fact = _fact('txn-duration')
    assert fact['paid_at'] == PAID and fact['amount_minor'] == 200
    assert fact['time_source'] == 'provider_query'


def test_tc_006_delayed_callback_classifies_renewal_at_payment_time(fleet):
    _order('first')
    _order('renewal')
    assert _settle(_receipt('first'))
    # Renewal was paid before expiry; delivery of its callback is two days late.
    assert _settle(_receipt('renewal', paid_at=PAID + DAY - 1), now=PAID + 3 * DAY)
    assert _fresh('renewal')['service_start_at'] == PAID + DAY
    assert _fresh('renewal')['expires_at'] == PAID + 2 * DAY


def test_tc_006_expired_period_starts_at_new_payment_including_holding(fleet):
    _order('first', 'plus-shared-1w')
    _order('renewal', 'plus-shared-1w')
    assert _settle(_receipt('first'))
    paid_at = PAID + 7 * DAY + 123
    assert _settle(_receipt('renewal', paid_at=paid_at), now=paid_at + 5)
    assert _fresh('renewal')['service_start_at'] == paid_at
    assert _fresh('renewal')['expires_at'] == paid_at + 7 * DAY


@pytest.mark.parametrize('catalog_change', ['change', 'delist'])
def test_tc_006_order_snapshot_survives_catalog_changes(fleet, monkeypatch, catalog_change):
    _order('snapshot', 'plus-shared-1m', amount='39.10')
    before = _fresh('snapshot')
    assert before['amount_minor'] == 3910
    assert before['duration_seconds'] == 30 * DAY
    original = plans.plan_detail
    monkeypatch.setattr(plans, 'plan_detail', lambda pid: None if catalog_change == 'delist'
                        else {**original(pid), 'days': 1, 'price': 999})
    assert _settle(_receipt('snapshot', amount_minor=3910))
    after = _fresh('snapshot')
    assert after['expires_at'] == PAID + 30 * DAY
    assert after['amount_minor'] == 3910 and after['currency'] == 'CNY'
    assert after['duration_seconds'] == 30 * DAY


def test_tc_006_exact_duplicate_is_noop_after_reopening_database(fleet):
    _order('same')
    receipt = _receipt('same')
    assert _settle(receipt)
    before = _fresh('same')
    fact = _fact('txn-same')
    store.init_db()
    assert not _settle(receipt, now=PAID + 600)
    assert _fresh('same') == before
    assert _fact('txn-same') == fact


def test_tc_006_transaction_cannot_pay_two_orders(fleet):
    _order('one')
    _order('two')
    assert _settle(_receipt('one', transaction_id='shared-txn'))
    _rejected('two', transaction_id='shared-txn')
    assert _fact('shared-txn')['order_id'] == 'one'
    assert _fresh('one')['expires_at'] == PAID + DAY


def test_tc_006_same_transaction_changed_content_cannot_replace_fact(fleet):
    _order('one')
    assert _settle(_receipt('one'))
    before = _fresh('one')
    try:
        assert not _settle(_receipt('one', paid_at=PAID + 1))
    except (payment.PaymentError, store.StoreError, ValueError):
        pass
    assert _fresh('one') == before
    assert _fact('txn-one')['paid_at'] == PAID


@pytest.mark.parametrize('arrival_order', [('early', 'late'), ('late', 'early')])
def test_tc_006_out_of_order_receipts_rebuild_same_windows(fleet, arrival_order):
    for oid in ('early', 'late'):
        _order(oid)
    times = {'early': PAID + 10, 'late': PAID + 100}
    for oid in arrival_order:
        assert _settle(_receipt(oid, paid_at=times[oid]))
    assert _fresh('early')['service_start_at'] == PAID + 10
    assert _fresh('early')['expires_at'] == PAID + 10 + DAY
    assert _fresh('late')['service_start_at'] == PAID + 10 + DAY
    assert _fresh('late')['expires_at'] == PAID + 10 + 2 * DAY
    for oid in arrival_order:
        assert not _settle(_receipt(oid, paid_at=times[oid]))
    assert _fresh('late')['expires_at'] == PAID + 10 + 2 * DAY


@pytest.mark.parametrize('same_receipt', [False, True])
def test_tc_006_concurrent_connections_neither_duplicate_nor_lose_extension(fleet, monkeypatch, same_receipt):
    for oid in ('one', 'two'):
        _order(oid)
    receipts = [_receipt('one'), _receipt('one' if same_receipt else 'two')]
    monkeypatch.setattr(store, '_WRITE_LOCK', nullcontext())
    gate = Barrier(2)

    def settle(receipt):
        gate.wait(timeout=5)
        return _settle(receipt)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(settle, receipts))
    assert results.count(True) == (1 if same_receipt else 2)
    if same_receipt:
        assert _fresh('one')['expires_at'] == PAID + DAY
        assert _fresh('two')['expires_at'] is None
    else:
        assert sorted(_fresh(oid)['expires_at'] for oid in ('one', 'two')) == [
            PAID + DAY, PAID + 2 * DAY]


@pytest.mark.parametrize('change', [
    {'amount_minor': 201}, {'amount_minor': True}, {'currency': 'USD'},
    {'provider': 'stripe'}, {'paid_at': PAID + 301}, {'paid_at': -1},
])
def test_tc_006_invalid_fact_never_delivers_access(fleet, change):
    _order('invalid')
    _rejected('invalid', **change)
    assert _fact('txn-invalid') is None


def test_tc_006_missing_payment_time_preserves_money_fact_without_inventing_time(fleet):
    _order('unknown-time')
    assert _settle(_receipt('unknown-time', paid_at=None, time_source=''))
    order = _fresh('unknown-time')
    assert order['expires_at'] is None
    assert order['verified_paid_at'] is None
    fact = _fact('txn-unknown-time')
    assert fact['amount_minor'] == 200
    assert fact['paid_at'] is None
    assert fact['payment_status'] == 'pending_time_verification'


def test_tc_006_paid_without_capacity_remains_paid_pending_activation(fleet):
    _order('no-capacity')
    for token in ('receipt-plus', 'receipt-pro'):
        store.upsert_account(token, status='unhealthy')
    assert _settle(_receipt('no-capacity'))
    order = _fresh('no-capacity')
    assert order['status'] == 'paid'
    assert order['activation_status'] == 'pending'
    assert order['verified_paid_at'] == PAID
    assert order['expires_at'] == PAID + DAY
    assert _fact('txn-no-capacity')['paid_at'] == PAID
    assert not _settle(_receipt('no-capacity'))
    assert seed_lifecycle.capacity_check('plus', 'shared')['used'] == 0


def test_tc_006_legacy_shown_window_is_preserved_and_not_guessed(fleet):
    with store._connect() as conn:
        conn.execute('INSERT INTO orders '
                     '(order_id,email,tier_id,amount,status,expires_at,created_at,updated_at) '
                     'VALUES (?,?,?,?,?,?,?,?)',
                     ('legacy', EMAIL, 'plus-shared-1m', '39', 'paid',
                      PAID + 4 * DAY, PAID - 40 * DAY, PAID - 10))
    before = _fresh('legacy')
    _order('new')
    assert _settle(_receipt('new'))
    # Catalog migration may add immutable offer snapshots; it cannot rewrite
    # legacy money, timestamps, status or the previously displayed window.
    backfill = {'snapshot_tier': 'plus', 'snapshot_density': 'shared',
                'snapshot_seat_count': 10, 'duration_seconds': 30 * DAY,
                'catalog_version': 1}
    after = _fresh('legacy')
    assert after == {**before, **backfill}
    assert after['verified_paid_at'] is None and after['service_start_at'] is None
    assert _fresh('new')['expires_at'] == PAID + 5 * DAY
    store.init_db()
    assert not _settle(_receipt('new'), now=PAID + 600)
    assert _fresh('legacy') == after
    assert _fresh('new')['expires_at'] == PAID + 5 * DAY


def test_tc_006_refunded_order_is_not_revived_by_late_receipt(fleet):
    _order('refunded')
    assert _settle(_receipt('refunded'))
    assert store.claim_order_refund('refunded')
    assert store.resolve_order_refund('refunded', refunded=True)
    before = _fresh('refunded')
    assert not _settle(_receipt('refunded'), now=PAID + 600)
    assert _fresh('refunded') == before
    assert _fact('txn-refunded')['paid_at'] == PAID
