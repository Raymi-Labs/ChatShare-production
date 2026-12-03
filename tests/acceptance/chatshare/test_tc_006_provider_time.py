"""TC-006 real adapter success-time evidence, with synthetic transports only.

Stripe: https://docs.stripe.com/api/events/object and /api/events/types define
payment_intent.succeeded Event.created as a payment-success event time. This is
not Session.created, PaymentIntent.created, webhook delivery/signature time or
bank settlement time. https://docs.stripe.com/api/events/list documents paging
and the 30-day retrieval limit. Callback/query must resolve the same PI event.

Epay V1: https://pay.ihuacn.com/doc.html documents query endtime as completed
transaction time, and addtime as order creation. This is a public deployment's
protocol documentation, not proof of the operator's actual gateway version or
time zone. epay_timezone in the existing server payment-settings dict must be
explicitly configured; its absent/empty default must not assume China/local TZ.

Only Stripe SDK and Epay HTTP transport are stubbed. Real verify/query methods,
HMAC/MD5 signatures, money validation, SQLite and service allocation run normally.
No network, real credentials, real charge or refund is used.

The additive internal repair seam is payment_store.verify_receipt_time(provider,
transaction_id, paid_at, time_source, evidence_id, *, now) -> bool: only unknown
-> verified may mutate once, with durable audit and window projection in the
same transaction. get_receipt_time_verification(provider, transaction_id) reads
that audit after reopening SQLite. Normal settle must retain receipt_conflict.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import hmac
import json
from threading import Barrier
from types import SimpleNamespace

import pytest

from test_memory_fixture_support import prepared_memory_off
from utils import configs, entitlement_store, payment, payment_providers, payment_settings, payment_store, store
from utils.payment_providers import EpayProvider, StripeProvider

PAID = 1_800_000_000
NOW = PAID + 600
DAY = 86400
EMAIL = 'provider-time@example.test'
ORDER = 'ord_provider_time'
PI = 'pi_synthetic_time'
EVENT = 'evt_synthetic_success'


@pytest.fixture(autouse=True)
def environment(db, monkeypatch):
    monkeypatch.setattr(store.time, 'time', lambda: NOW)
    settings = dict(payment_provider='epay,stripe', payment_currency='CNY',
                    payment_public_url='https://shop.example.test',
                    epay_url='https://epay.example.test', epay_pid='123',
                    epay_key='synthetic-epay-key', epay_methods=['alipay'],
                    stripe_secret_key='sk_test_synthetic',
                    stripe_webhook_secret='whsec_synthetic', epay_timezone='')
    monkeypatch.setattr(payment_settings, 'current', lambda: dict(settings))
    return settings


def order(provider='stripe'):
    store.create_order(ORDER, EMAIL, 'plus-shared-1d', '2.00',
                       payment_provider=provider,
                       payment_method='stripe' if provider == 'stripe' else 'alipay', currency='CNY')
    with store._connect() as conn:
        conn.execute('UPDATE orders SET created_at=? WHERE order_id=?', (PAID - 3600, ORDER))
    return store.get_order(ORDER, strict=True)


def intent(**changes):
    return dict(id=PI, object='payment_intent', status='succeeded', amount=200,
                amount_received=200, currency='cny', created=PAID - 3600,
                metadata={'order_id': ORDER}, livemode=False, **changes)


def success_event(obj=None, **changes):
    result = dict(id=EVENT, object='event', type='payment_intent.succeeded',
                  created=PAID, livemode=False, data={'object': obj or intent()})
    result.update(changes)
    return result


def checkout(event_type='checkout.session.completed', **session_changes):
    session = dict(id='cs_synthetic', mode='payment', payment_status='paid',
                   client_reference_id=ORDER, metadata={'order_id': ORDER},
                   payment_intent=PI, amount_total=200, currency='cny',
                   created=PAID - 3600, livemode=False)
    session.update(session_changes)
    raw = json.dumps(dict(id='evt_checkout', type=event_type, created=PAID + 10,
                          livemode=False, data={'object': session})).encode()
    signature = hmac.new(b'whsec_synthetic', str(NOW).encode() + b'.' + raw,
                         hashlib.sha256).hexdigest()
    return {'raw_body': raw, 'signature': f't={NOW},v1={signature}'}


class Page:
    """SDK response shape with both documented manual and auto paging paths."""
    def __init__(self, data, has_more=False, next_page=None):
        self.data, self.has_more, self.next_page = data, has_more, next_page

    def get(self, key, default=None):
        return getattr(self, key, default)

    def __getitem__(self, key):
        return getattr(self, key)

    def auto_paging_iter(self):
        yield from self.data
        if self.has_more:
            yield from self.next_page(self.data[-1]['id']).auto_paging_iter()


def stripe_transport(monkeypatch, *, events=None, pi=None, error=None, second_page=False):
    pi = intent() if pi is None else pi
    events = [success_event()] if events is None else events
    calls = []

    def list_events(params=None, **kwargs):
        values = dict(params or {})
        calls.append(values)
        if error:
            raise error
        if second_page and not values.get('starting_after'):
            unrelated = success_event({**intent(), 'id': 'pi_other'}, id='evt_other')
            return Page([unrelated], True,
                        lambda cursor: list_events({**values, 'starting_after': cursor}))
        return Page(deepcopy(events))

    client = SimpleNamespace(v1=SimpleNamespace(
        payment_intents=SimpleNamespace(
            search=lambda **kwargs: Page([deepcopy(pi)] if pi else []),
            retrieve=lambda *args, **kwargs: deepcopy(pi)),
        events=SimpleNamespace(list=list_events)))
    monkeypatch.setattr(payment_providers.stripe, 'StripeClient', lambda *args, **kwargs: client)
    return calls


def callback_time(callback):
    return getattr(callback, 'paid_at', None) if callback is not None else None


def verified(callback, expected=PAID):
    assert callback is not None
    assert callback.paid_at == expected, 'adapter must use the canonical provider success event'
    assert callback.time_source in ('provider_callback', 'provider_query')
    assert getattr(callback, 'time_evidence_id', ''), 'success time requires retrievable evidence identity'
    return callback


@pytest.mark.parametrize('event_type', ['checkout.session.completed', 'checkout.session.async_payment_succeeded'])
def test_tc_006_stripe_checkout_resolves_pi_success_not_checkout_or_signature_time(monkeypatch, event_type):
    order()
    calls = stripe_transport(monkeypatch)
    callback = verified(StripeProvider().verify(checkout(event_type)))
    assert callback.transaction_id == PI
    assert callback.time_evidence_id == EVENT
    assert calls, 'signed Checkout event must resolve canonical PI evidence using the trusted API'


def test_tc_006_stripe_callback_and_query_share_second_page_success_event(monkeypatch):
    purchase = order()
    calls = stripe_transport(monkeypatch, second_page=True)
    provider = StripeProvider()
    callback = verified(provider.verify(checkout()))
    query = provider.query(purchase)
    assert query.state == payment.QUERY_PAID
    queried = verified(query.callback)
    assert callback.paid_at == queried.paid_at
    assert callback.time_evidence_id == queried.time_evidence_id == EVENT
    assert any(call.get('starting_after') == 'evt_other' for call in calls)
    for call in calls:
        assert call.get('type') == 'payment_intent.succeeded' or \
            'payment_intent.succeeded' in call.get('types', [])
    assert store.settle_verified_payment(payment.verified_receipt(provider, callback), now=NOW)
    assert not store.settle_verified_payment(payment.verified_receipt(provider, queried), now=NOW)
    assert store.get_order(ORDER)['expires_at'] == PAID + DAY


@pytest.mark.parametrize('field,value', [
    ('id', 'pi_other'), ('metadata', {'order_id': 'ord_other'}),
    ('amount_received', 199), ('currency', 'usd'), ('status', 'processing'),
    ('livemode', True),
])
def test_tc_006_stripe_success_event_must_match_paid_intent(monkeypatch, field, value):
    purchase = order()
    event = success_event({**intent(), field: value})
    stripe_transport(monkeypatch, events=[event])
    provider = StripeProvider()
    assert callback_time(provider.verify(checkout())) is None
    assert callback_time(provider.query(purchase).callback) is None


def test_tc_006_stripe_event_mode_and_connected_account_cannot_cross_context(monkeypatch):
    purchase = order()
    for change in ({'livemode': True}, {'account': 'acct_unrelated'}):
        stripe_transport(monkeypatch, events=[success_event(**change)])
        provider = StripeProvider()
        assert callback_time(provider.verify(checkout())) is None
        assert callback_time(provider.query(purchase).callback) is None


@pytest.mark.parametrize('scenario', ['missing', 'transport', 'expired'])
def test_tc_006_stripe_missing_or_expired_evidence_never_guesses(monkeypatch, scenario):
    purchase = order()
    pi = intent()
    if scenario == 'expired':
        pi['created'] = NOW - 40 * DAY
        with store._connect() as conn:
            conn.execute('UPDATE orders SET created_at=? WHERE order_id=?', (pi['created'], ORDER))
        purchase = store.get_order(ORDER)
    stripe_transport(monkeypatch, pi=pi, events=[],
                     error=RuntimeError('synthetic timeout') if scenario == 'transport' else None)
    provider = StripeProvider()
    assert callback_time(provider.verify(checkout())) is None
    assert callback_time(provider.query(purchase).callback) is None


def test_tc_006_stripe_unpaid_checkout_cannot_borrow_a_success_event(monkeypatch):
    order()
    stripe_transport(monkeypatch)
    try:
        callback = StripeProvider().verify(checkout(payment_status='unpaid'))
    except payment.PaymentError as exc:
        assert exc.reason == 'ignored_event'
    else:
        assert callback is None


def test_tc_006_stripe_invalid_success_event_time_cannot_fallback(monkeypatch):
    purchase = order()
    for bad in (None, True, '1800000000', -1, NOW + 1):
        stripe_transport(monkeypatch, events=[success_event(created=bad)])
        provider = StripeProvider()
        assert callback_time(provider.verify(checkout())) is None
        assert callback_time(provider.query(purchase).callback) is None


def epay_body(**changes):
    # PAID has an explicit UTC oracle; V1's endtime carries no timezone suffix.
    from zoneinfo import ZoneInfo
    local = datetime.fromtimestamp(PAID, ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M:%S')
    body = dict(code=1, status=1, pid='123', out_trade_no=ORDER, trade_no='epay_synthetic',
                money='2.00', type='alipay', endtime=local, addtime='2026-01-01 00:00:00')
    body.update(changes)
    return body


def epay_payload(provider, **changes):
    values = dict(pid='123', out_trade_no=ORDER, trade_no='epay_synthetic', money='2.00',
                  type='alipay', trade_status='TRADE_SUCCESS', paid_at=str(PAID + 10))
    values.update(changes)
    values['sign'] = provider.sign(values)
    return values


def epay_transport(monkeypatch, body=None, *, error=None):
    calls = []

    def get(url, params):
        calls.append((url, params.copy()))
        if error:
            raise error
        return deepcopy(body if body is not None else epay_body())

    monkeypatch.setattr(payment_providers, '_http_get_json', get)
    return calls


def test_tc_006_epay_callback_queries_endtime_with_explicit_timezone(monkeypatch, environment):
    purchase = order('epay')
    environment['epay_timezone'] = 'Asia/Shanghai'
    calls = epay_transport(monkeypatch)
    provider = EpayProvider()
    callback = verified(provider.verify(epay_payload(provider)))
    queried = verified(provider.query(purchase).callback)
    assert callback.paid_at == queried.paid_at == PAID
    assert callback.time_evidence_id == queried.time_evidence_id
    assert len(calls) >= 2
    assert all(params['act'] == 'order' and params['out_trade_no'] == ORDER for _, params in calls)


def test_tc_006_epay_unconfigured_timezone_does_not_assume_machine_or_china_time(monkeypatch, environment):
    purchase = order('epay')
    epay_transport(monkeypatch)
    for missing in ('', None):
        if missing is None:
            environment.pop('epay_timezone', None)
        else:
            environment['epay_timezone'] = missing
        provider = EpayProvider()
        callback = provider.verify(epay_payload(provider))
        assert callback is not None and callback.paid_at is None
        query = provider.query(purchase)
        assert query.state == payment.QUERY_PAID and query.callback.paid_at is None


def test_tc_006_epay_endtime_never_falls_back_to_addtime_or_client_time(monkeypatch, environment):
    purchase = order('epay')
    environment['epay_timezone'] = 'Asia/Shanghai'
    future = datetime.fromtimestamp(NOW + DAY, timezone.utc).strftime('%Y-%m-%d %H:%M:%S')
    for endtime in ('', 'not-a-date', future):
        epay_transport(monkeypatch, epay_body(endtime=endtime, paid_at=PAID))
        provider = EpayProvider()
        assert callback_time(provider.verify(epay_payload(provider))) is None
        assert callback_time(provider.query(purchase).callback) is None


def test_tc_006_epay_callback_lookup_must_match_all_signed_money_identity(monkeypatch, environment):
    order('epay')
    environment['epay_timezone'] = 'Asia/Shanghai'
    for change in ({'pid': 'other'}, {'out_trade_no': 'other'},
                   {'trade_no': 'other'}, {'money': '9.00'}, {'status': 0}):
        epay_transport(monkeypatch, epay_body(**change))
        provider = EpayProvider()
        assert callback_time(provider.verify(epay_payload(provider))) is None


def test_tc_006_epay_invalid_signature_never_looks_up_or_assigns_time(monkeypatch, environment):
    order('epay')
    environment['epay_timezone'] = 'Asia/Shanghai'
    calls = epay_transport(monkeypatch)
    provider = EpayProvider()
    signed = epay_payload(provider)
    signed['money'] = '1.00'
    assert provider.verify(signed) is None
    assert calls == []


def test_tc_006_epay_query_failure_preserves_signed_money_without_inventing_time(monkeypatch, environment):
    order('epay')
    environment['epay_timezone'] = 'Asia/Shanghai'
    calls = epay_transport(monkeypatch, error=RuntimeError('synthetic timeout'))
    provider = EpayProvider()
    callback = provider.verify(epay_payload(provider))
    assert callback is not None and callback.transaction_id == 'epay_synthetic'
    assert callback.paid_at is None
    assert calls, 'valid signed notification must attempt trustworthy time lookup'


def unknown_receipt():
    order()
    receipt = payment.VerifiedPaymentReceipt(ORDER, 'stripe', PI, 200, 'CNY', None, '')
    assert store.settle_verified_payment(receipt, now=NOW)
    return receipt


def repair(**changes):
    fn = getattr(payment_store, 'verify_receipt_time', None)
    assert callable(fn), 'TC-006 requires an atomic audited unknown -> verified operation'
    values = dict(provider='stripe', transaction_id=PI, paid_at=PAID,
                  time_source='provider_query', evidence_id=EVENT, now=NOW)
    values.update(changes)
    return fn(**values)


def verification():
    fn = getattr(payment_store, 'get_receipt_time_verification', None)
    assert callable(fn), 'time verification evidence must survive a new SQLite connection'
    return fn('stripe', PI)


def test_tc_006_unknown_time_repair_is_durable_audited_and_idempotent():
    unknown_receipt()
    before = store.get_payment_receipt('stripe', PI)
    assert repair()
    after = store.get_payment_receipt('stripe', PI)
    for key in ('provider', 'transaction_id', 'order_id', 'amount_minor', 'currency', 'received_at'):
        assert after[key] == before[key]
    assert after['paid_at'] == PAID and after['payment_status'] == 'verified'
    fresh = store.get_order(ORDER)
    assert fresh['service_start_at'] == PAID and fresh['expires_at'] == PAID + DAY
    audit = verification()
    assert audit['previous_paid_at'] is None
    assert audit['paid_at'] == PAID and audit['time_source'] == 'provider_query'
    assert audit['evidence_id'] == EVENT and audit['verified_at'] == NOW
    assert not repair(now=NOW + 60)
    assert verification() == audit
    assert store.get_order(ORDER)['expires_at'] == PAID + DAY


def test_tc_006_ordinary_receipt_replay_cannot_silently_promote_unknown_time():
    unknown_receipt()
    verified_fact = payment.VerifiedPaymentReceipt(ORDER, 'stripe', PI, 200, 'CNY', PAID, 'provider_query')
    with pytest.raises(payment.PaymentError) as exc:
        store.settle_verified_payment(verified_fact, now=NOW)
    assert exc.value.reason == 'receipt_conflict'
    assert store.get_order(ORDER)['expires_at'] is None
    assert store.get_payment_receipt('stripe', PI)['paid_at'] is None


def test_tc_006_verified_time_is_not_rewriteable_even_with_new_evidence():
    unknown_receipt()
    assert repair()
    fact = store.get_payment_receipt('stripe', PI)
    audit = verification()
    for changes in ({'paid_at': PAID + 1}, {'evidence_id': 'evt_other'}, {'transaction_id': 'pi_missing'}):
        try:
            assert not repair(**changes)
        except (payment.PaymentError, ValueError):
            pass
    assert store.get_payment_receipt('stripe', PI) == fact
    assert verification() == audit
    assert store.get_order(ORDER)['expires_at'] == PAID + DAY


def test_tc_006_invalid_time_verification_cannot_create_window_or_audit():
    unknown_receipt()
    for changes in ({'paid_at': None}, {'paid_at': True}, {'paid_at': NOW + 1},
                    {'paid_at': -1}, {'time_source': 'client'}, {'evidence_id': ''}):
        try:
            assert not repair(**changes)
        except (payment.PaymentError, ValueError):
            pass
    assert store.get_order(ORDER)['expires_at'] is None
    assert store.get_payment_receipt('stripe', PI)['paid_at'] is None
    assert verification() is None


def test_tc_006_time_verification_rolls_back_fact_window_and_audit_on_sql_failure():
    unknown_receipt()
    before = store.get_payment_receipt('stripe', PI)
    with store._connect() as conn:
        conn.execute("CREATE TRIGGER reject_time_projection BEFORE UPDATE OF service_start_at ON orders "
                     "BEGIN SELECT RAISE(ABORT, 'synthetic projection failure'); END")
    # A missing operation is an acceptance failure, not a tolerated DB failure.
    assert callable(getattr(payment_store, 'verify_receipt_time', None))
    try:
        assert not repair()
    except (store.StoreError, payment.PaymentError):
        pass
    assert store.get_payment_receipt('stripe', PI) == before
    assert store.get_order(ORDER)['expires_at'] is None
    assert verification() is None
    with store._connect() as conn:
        conn.execute('DROP TRIGGER reject_time_projection')
    assert repair(), 'transient failure must leave the operation retryable'


def test_tc_006_concurrent_time_verification_uses_sqlite_not_only_python_lock(monkeypatch):
    unknown_receipt()
    monkeypatch.setattr(store, '_WRITE_LOCK', nullcontext())
    gate = Barrier(2)

    def run(_):
        gate.wait(timeout=5)
        return repair()

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(run, range(2)))
    assert outcomes.count(True) == 1
    assert outcomes.count(False) == 1
    assert store.get_order(ORDER)['expires_at'] == PAID + DAY
    assert verification()['evidence_id'] == EVENT


def test_tc_006_time_repair_then_service_delivers_correct_formal_seat_once(monkeypatch):
    from gateway.saas import _fulfil_order

    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 10)
    store.create_user_with_trial(EMAIL, password_hash='synthetic', seed='time-user',
                                 status='active', trial_tier='pro', trial_total=0)
    for tier in ('plus', 'pro'):
        token = 'time-' + tier
        store.upsert_account(token, plan_type=tier, status='healthy')
        prepared_memory_off(token, now=NOW)
    unknown_receipt()
    assert repair()
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0] == 0
    fact = payment.VerifiedPaymentReceipt(ORDER, 'stripe', PI, 200, 'CNY', PAID, 'provider_query')
    for _ in range(2):
        result = _fulfil_order(ORDER, receipt=fact, now=NOW)
        assert result['paid'] and result['allocated']
    entitlements = entitlement_store.list_user_entitlements(EMAIL, now=NOW)['entitlements']
    active = [row for row in entitlements if row['status'] == 'active']
    assert len(active) == 1 and active[0]['tier'] == 'plus'
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0] == 1
    assert store.get_order(ORDER)['expires_at'] == PAID + DAY
