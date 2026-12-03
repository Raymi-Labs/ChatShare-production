"""TC-006: trusted payment time survives real callback/checkout/reconcile paths.

Only provider verification/query and website authentication are substituted.
Settlement, receipt persistence, entitlement synchronization and formal Seat
activation remain real SQLite code. TimedCallback is an additive adapter seam;
its fields are not client JSON and are deliberately independent of HTTP input.
This increment does not prove real channel timestamps or live payment APIs.
"""
from dataclasses import dataclass

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_memory_fixture_support import prepared_memory_off

from gateway import saas
from utils import audit, configs, entitlement_store, globals, payment, payment_reconcile, plans, seat_store, store
from utils.payment_providers import EpayProvider

NOW = 1_800_000_000
PAID = NOW - 90
DAY = 86400
EMAIL = 'payment-http@example.test'
GENERIC = '/api/payment/callback'
EPAY = '/api/payment/epay/notify'
STRIPE = '/api/payment/stripe/webhook'


@dataclass(frozen=True)
class TimedCallback(payment.ProviderCallback):
    paid_at: int | None = None
    time_source: str = ''


class VerifiedChannel:
    is_mock = False

    def __init__(self, callback):
        self.callback = callback
        self.name = callback.provider

    def verify(self, payload):
        # Synthetic signature-verification boundary: body fields grant nothing.
        return self.callback

    def query(self, order):
        assert order['order_id'] == self.callback.order_id
        return payment.ProviderQuery(payment.QUERY_PAID, self.callback)


@pytest.fixture
def client(db, monkeypatch, tmp_path):
    monkeypatch.setattr(store.time, 'time', lambda: NOW)
    for key, value in {
        'app_env': 'test', 'max_shared_seeds_per_account': 3,
        'payment_provider': 'mock', 'payment_currency': 'CNY',
        'payment_reconcile_grace_seconds': 0,
        'audit_db_path': str(tmp_path / 'audit.db'),
    }.items():
        monkeypatch.setattr(configs, key, value)
    monkeypatch.setattr(audit, '_initialized_paths', set())
    monkeypatch.setattr(globals, 'seed_map', {})
    monkeypatch.setattr(globals, 'error_token_list', [])
    monkeypatch.setattr(globals, 'antiban_dead_tokens', set())
    monkeypatch.setattr(saas, '_current_email', lambda request: EMAIL)
    monkeypatch.setattr(saas, '_verify_csrf', lambda *args: None)
    store.create_user_with_trial(EMAIL, password_hash='synthetic', seed='payment-http-seed',
                                 status='active', trial_tier='plus', trial_total=3)
    for tier in ('plus', 'pro'):
        token = 'synthetic-payment-' + tier
        store.upsert_account(token, plan_type=tier, status='healthy')
        prepared_memory_off(token, now=NOW)
    api = FastAPI()
    for path in (GENERIC, EPAY, STRIPE):
        api.add_api_route(path, saas.api_payment_callback, methods=['POST'])
    api.add_api_route('/api/checkout', saas.api_checkout, methods=['POST'])
    with TestClient(api) as browser:
        yield browser


def pending(oid='one', *, provider='epay', tier='plus'):
    store.create_order(oid, EMAIL, tier + '-shared-1d', '2.00',
                       payment_provider=provider, payment_method='alipay' if provider == 'epay' else provider,
                       currency='CNY')
    # Purchase predates the channel fact; callback is delayed by ninety seconds.
    with store._connect() as conn:
        conn.execute('UPDATE orders SET created_at=? WHERE order_id=?', (PAID - 30, oid))


def verified(monkeypatch, oid='one', *, provider='epay', paid_at=PAID,
             source='provider_callback', amount='2.00'):
    callback = TimedCallback(order_id=oid, transaction_id='txn-' + oid, amount=amount,
                             currency='CNY', provider=provider,
                             method='alipay' if provider == 'epay' else provider,
                             paid_at=paid_at, time_source=source)
    channel = VerifiedChannel(callback)
    monkeypatch.setattr(payment, 'get_provider', lambda *args, **kwargs: channel)
    return channel


def post(client, path=GENERIC, **untrusted):
    return client.post(path, data=untrusted or {'irrelevant': 'synthetic'})


def fact(oid='one', provider='epay'):
    value = store.get_payment_receipt(provider, 'txn-' + oid)
    assert value is not None, 'HTTP payment success must persist the verified fact'
    return value


def delivered(tier='plus'):
    rows = entitlement_store.list_user_entitlements(EMAIL, NOW)['entitlements']
    item = next(row for row in rows if row['tier'] == tier)
    assert item['status'] == 'active'
    with store._connect() as conn:
        binding = seat_store.get(conn, item['entitlement_id'])
    assert binding and not binding.released
    assert binding.account_id == item['account_id']
    return item


@pytest.mark.parametrize('path,provider', [(GENERIC, 'epay'), (EPAY, 'epay'), (STRIPE, 'stripe')])
def test_tc_006_http_delayed_verified_callback_uses_channel_time(client, monkeypatch, path, provider):
    pending(provider=provider)
    verified(monkeypatch, provider=provider)
    assert post(client, path).status_code == 200
    order = store.get_order('one', strict=True)
    assert order['service_start_at'] == PAID
    assert order['expires_at'] == PAID + DAY
    assert fact(provider=provider)['paid_at'] == PAID
    assert fact(provider=provider)['time_source'] == 'provider_callback'
    delivered()


@pytest.mark.parametrize('client_time', [str(NOW - DAY), str(NOW + DAY)])
def test_tc_006_http_client_time_cannot_fill_missing_verified_time(client, monkeypatch, client_time):
    pending()
    verified(monkeypatch, paid_at=None, source='')
    assert post(client, paid_at=client_time, time_source='provider_callback').status_code == 200
    order = store.get_order('one', strict=True)
    assert order['status'] == 'paid'
    assert order['verified_paid_at'] is None and order['expires_at'] is None
    assert fact()['payment_status'] == 'pending_time_verification'
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0] == 0


def test_tc_006_http_real_epay_without_documented_time_does_not_guess(client, monkeypatch):
    for key, value in {'payment_public_url': 'https://shop.invalid', 'epay_url': 'https://pay.invalid',
                       'epay_pid': '123', 'epay_key': 'synthetic-key', 'epay_methods': ['alipay'],
                       'payment_provider': 'epay'}.items():
        monkeypatch.setattr(configs, key, value)
    pending()
    provider = EpayProvider()
    payload = {'pid': '123', 'type': 'alipay', 'out_trade_no': 'one', 'trade_no': 'txn-one',
               'trade_status': 'TRADE_SUCCESS', 'money': '2.00', 'sign_type': 'MD5'}
    payload['sign'] = provider.sign(payload)
    assert post(client, EPAY, **payload).status_code == 200
    assert fact()['paid_at'] is None
    assert fact()['payment_status'] == 'pending_time_verification'
    assert store.get_order('one')['expires_at'] is None


@pytest.mark.parametrize('source', ['callback', 'query'])
def test_tc_006_http_paid_snapshot_survives_catalog_removal(client, monkeypatch, source):
    pending()
    verified(monkeypatch, source='provider_' + source)
    monkeypatch.setattr(plans, 'plan_detail', lambda _: None)
    if source == 'callback':
        assert post(client).status_code == 200
    else:
        summary = payment_reconcile.reconcile_pending_orders(now=NOW)
        assert summary['errors'] == 0
    order = store.get_order('one')
    assert order['status'] == 'paid'
    assert order['expires_at'] == PAID + DAY
    assert fact()['amount_minor'] == 200


def test_tc_006_http_duplicate_callback_has_one_fact_and_one_seat(client, monkeypatch):
    pending()
    verified(monkeypatch)
    for _ in range(3):
        assert post(client).status_code == 200
    assert fact()['paid_at'] == PAID
    assert store.get_order('one')['expires_at'] == PAID + DAY
    delivered()
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM payment_receipts').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0] == 1


def test_tc_006_http_query_then_callback_agree_without_extending_again(client, monkeypatch):
    pending()
    verified(monkeypatch, source='provider_query')
    summary = payment_reconcile.reconcile_pending_orders(now=NOW)
    assert summary['confirmed'] == 1 and summary['errors'] == 0
    assert fact()['paid_at'] == PAID
    assert fact()['time_source'] == 'provider_query'
    before = store.get_order('one')
    verified(monkeypatch, source='provider_callback')
    assert post(client).status_code == 200
    assert store.get_order('one')['expires_at'] == before['expires_at'] == PAID + DAY
    assert fact()['time_source'] == 'provider_query', 'corroboration must not rewrite first verified provenance'
    delivered()


def test_tc_006_http_query_without_time_records_money_without_delivery(client, monkeypatch):
    pending()
    verified(monkeypatch, paid_at=None, source='')
    summary = payment_reconcile.reconcile_pending_orders(now=NOW)
    assert summary['confirmed'] == 1 and summary['errors'] == 0
    assert fact()['payment_status'] == 'pending_time_verification'
    assert store.get_order('one')['expires_at'] is None
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0] == 0


def test_tc_006_http_plus_and_pro_deliver_independent_formal_seats(client, monkeypatch):
    for tier in ('plus', 'pro'):
        pending(tier, tier=tier)
        verified(monkeypatch, tier)
        assert post(client).status_code == 200
    plus, pro = delivered(), delivered('pro')
    assert plus['entitlement_id'] != pro['entitlement_id']
    assert plus['account_id'] != pro['account_id']
    for tier in ('plus', 'pro'):
        assert fact(tier)['paid_at'] == PAID


def test_tc_006_http_mock_checkout_has_explicit_server_time_and_formal_delivery(client):
    oid = 'ord_' + 'a' * 24
    plan = 'plus-shared-1d'
    intent = saas._checkout_intent(oid, EMAIL, plan, NOW + 600)
    response = client.post('/api/checkout', data={
        'plan': plan, 'checkout_intent': intent, 'paid_at': str(NOW - DAY),
    }, follow_redirects=False)
    assert response.status_code == 303
    order = store.get_order(oid)
    assert order['verified_paid_at'] == NOW
    assert order['service_start_at'] == NOW and order['expires_at'] == NOW + DAY
    assert 'mock' in order['payment_time_source'], 'local simulation must not pretend to be a real provider fact'
    with store._connect() as conn:
        row = conn.execute('SELECT provider,paid_at FROM payment_receipts WHERE order_id=?', (oid,)).fetchone()
    assert row == ('mock', NOW)
    delivered()


def test_tc_006_http_capacity_failure_preserves_receipt_and_paid_window(client, monkeypatch):
    pending()
    verified(monkeypatch)
    store.upsert_account('synthetic-payment-plus', status='unhealthy')
    assert post(client).status_code == 200
    order = store.get_order('one')
    assert order['status'] == 'paid' and order['activation_status'] == 'pending'
    assert order['expires_at'] == PAID + DAY
    assert fact()['paid_at'] == PAID


def test_tc_006_http_invalid_amount_does_not_record_receipt_regression(client, monkeypatch):
    pending()
    verified(monkeypatch, amount='0.01')
    assert post(client).status_code == 400
    assert store.get_payment_receipt('epay', 'txn-one') is None
    assert store.get_order('one')['status'] == 'pending'
