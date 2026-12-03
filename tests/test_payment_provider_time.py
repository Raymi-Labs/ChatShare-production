"""Real provider callbacks and scheduled repair deliver a paid Seat after evidence arrives."""
from datetime import datetime
import hashlib
import hmac
import json
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from gateway import saas
from test_memory_fixture_support import prepared_memory_off
from utils import audit, configs, entitlement_store, payment, payment_providers, payment_reconcile, payment_settings, payment_store, store

NOW = 1_800_000_600
PAID = NOW - 600
EMAIL = 'evidence-owner@example.test'
ORDER = 'evidence-order'


@pytest.fixture
def environment(db, monkeypatch, tmp_path):
    monkeypatch.setattr(store.time, 'time', lambda: NOW)
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    monkeypatch.setattr(configs, 'payment_reconcile_grace_seconds', 0)
    monkeypatch.setattr(configs, 'audit_db_path', str(tmp_path / 'audit.db'))
    monkeypatch.setattr(audit, '_initialized_paths', set())
    settings = dict(payment_provider='epay,stripe', payment_currency='CNY',
                    payment_public_url='https://shop.example.test', epay_url='https://pay.example.test',
                    epay_pid='123', epay_key='synthetic-key', epay_methods=['alipay'],
                    epay_timezone='Asia/Shanghai', stripe_secret_key='sk_test_synthetic',
                    stripe_webhook_secret='whsec_synthetic')
    monkeypatch.setattr(payment_settings, 'current', lambda: settings.copy())
    store.create_user_with_trial(EMAIL, password_hash='synthetic', seed='synthetic-seed',
                                 status='active', trial_tier='plus', trial_total=3)
    store.upsert_account('synthetic-plus', plan_type='plus', status='healthy')
    prepared_memory_off('synthetic-plus', now=NOW)
    return settings


def transport(monkeypatch, name):
    state = {'available': False}
    if name == 'epay':
        values = dict(pid='123', out_trade_no=ORDER, trade_no='trade-evidence',
                      money='2.00', type='alipay', trade_status='TRADE_SUCCESS')
        values['sign'] = payment_providers.EpayProvider().sign(values)
        def query(url, params):
            assert params['act'] == 'order'
            return dict(code=1, status=1, pid='123', out_trade_no=ORDER, trade_no='trade-evidence',
                        money='2.00', type='alipay', endtime=datetime.fromtimestamp(
                            PAID, ZoneInfo('Asia/Shanghai')).strftime('%Y-%m-%d %H:%M:%S')
                        if state['available'] else '')
        monkeypatch.setattr(payment_providers, '_http_get_json', query)
        return state, 'trade-evidence', lambda client: client.post('/api/payment/epay/notify', data=values)
    intent = dict(id='pi_evidence', status='succeeded', amount=200, amount_received=200,
                  currency='cny', metadata={'order_id':ORDER}, livemode=False, created=PAID - 10)
    event = dict(id='evt_evidence', type='payment_intent.succeeded', created=PAID,
                 livemode=False, data={'object':intent})
    sdk = SimpleNamespace(v1=SimpleNamespace(payment_intents=SimpleNamespace(
        search=lambda **kw: SimpleNamespace(data=[intent]), retrieve=lambda *a, **kw: intent),
        events=SimpleNamespace(list=lambda **kw: {'data':[event] if state['available'] else [], 'has_more':False})))
    monkeypatch.setattr(payment_providers.stripe, 'StripeClient', lambda *a, **kw: sdk)
    checkout = dict(mode='payment', payment_status='paid', amount_total=200, currency='cny',
                    client_reference_id=ORDER, metadata={'order_id':ORDER}, payment_intent='pi_evidence', livemode=False)
    raw = json.dumps(dict(type='checkout.session.completed', livemode=False, data={'object':checkout})).encode()
    sig = hmac.new(b'whsec_synthetic', str(NOW).encode() + b'.' + raw, hashlib.sha256).hexdigest()
    return state, 'pi_evidence', lambda client: client.post('/api/payment/stripe/webhook', content=raw,
                                  headers={'stripe-signature': f't={NOW},v1={sig}'})


@pytest.mark.parametrize('name', ['epay', 'stripe'])
@pytest.mark.parametrize('source', ['callback', 'scheduled_query'])
def test_unknown_money_is_automatically_repaired_before_once_only_seat_delivery(environment, monkeypatch, name, source):
    store.create_order(ORDER, EMAIL, 'plus-shared-1d', '2.00', payment_provider=name,
                       payment_method='alipay' if name == 'epay' else 'stripe', currency='CNY')
    with store._connect() as conn:
        conn.execute('UPDATE orders SET created_at=? WHERE order_id=?', (PAID - 30, ORDER))
    state, transaction, post = transport(monkeypatch, name)
    app = FastAPI()
    app.add_api_route('/api/payment/epay/notify', saas.api_payment_callback, methods=['POST'])
    app.add_api_route('/api/payment/stripe/webhook', saas.api_payment_callback, methods=['POST'])
    with TestClient(app) as client:
        assert post(client).status_code == 200
        assert store.get_order(ORDER)['activation_status'] == 'pending_time_verification'
        assert store.get_order(ORDER)['expires_at'] is None
        with store._connect() as conn:
            assert conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0] == 0
        state['available'] = True
        for _ in range(2):
            if source == 'callback':
                assert post(client).status_code == 200
            else:
                result = payment_reconcile.reconcile_pending_orders(now=NOW)
                assert result['errors'] == result['anomaly'] == 0
        receipt = store.get_payment_receipt(name, transaction)
        assert receipt['paid_at'] == PAID
        assert receipt['payment_status'] == 'verified'
        audit_record = payment_store.get_receipt_time_verification(name, transaction)
        assert audit_record['paid_at'] == PAID and audit_record['evidence_id']
        assert store.get_order(ORDER)['expires_at'] == PAID + 86400
        entitlements = entitlement_store.list_user_entitlements(EMAIL, now=NOW)['entitlements']
        assert len(entitlements) == 1 and entitlements[0]['status'] == 'active'
        with store._connect() as conn:
            assert conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0] == 1
        # A later provider time lookup outage cannot erase the durable verified fact.
        state['available'] = False
        assert post(client).status_code == 200
        assert store.get_order(ORDER)['expires_at'] == PAID + 86400
        assert payment_store.get_receipt_time_verification(name, transaction) == audit_record


def test_refund_before_time_verification_cannot_reopen_paid_window(environment):
    store.create_order(ORDER, EMAIL, 'plus-shared-1d', '2.00', payment_provider='stripe',
                       payment_method='stripe', currency='CNY')
    fact = payment.VerifiedPaymentReceipt(ORDER, 'stripe', 'pi_unknown', 200, 'CNY', None, '')
    assert store.settle_verified_payment(fact, now=NOW)
    with store._connect() as conn:
        conn.execute("UPDATE orders SET status='refunded' WHERE order_id=?", (ORDER,))
    assert not payment_store.verify_receipt_time('stripe', 'pi_unknown', PAID, 'provider_query',
                                                'evt_late', now=NOW)
    assert store.get_order(ORDER)['status'] == 'refunded'
    assert store.get_order(ORDER)['expires_at'] is None
    assert payment_store.get_receipt_time_verification('stripe', 'pi_unknown') is None


def test_timezone_is_additive_to_existing_saved_settings(db, monkeypatch):
    values = {key: getattr(configs, key) for key in payment_settings.FIELDS if key != 'epay_timezone'}
    values.update(payment_provider='', payment_currency='CNY', stripe_secret_key='',
                  stripe_webhook_secret='', epay_url='', payment_public_url='')
    store.set_meta(payment_settings.KEY, json.dumps({'revision':'legacy', 'values':values}))
    initial = payment_settings.public()
    assert initial['epay_timezone'] == ''
    saved = payment_settings.save({'revision': 'legacy', 'epay_timezone': 'Asia/Shanghai'})
    assert saved['epay_timezone'] == 'Asia/Shanghai'
    assert payment_settings.current()['epay_timezone'] == 'Asia/Shanghai'
    with pytest.raises(payment_settings.SettingsError):
        payment_settings.save({'revision':saved['revision'], 'epay_timezone':'invented/zone'})
    assert payment_settings.current()['epay_timezone'] == 'Asia/Shanghai'
    template = (Path(__file__).resolve().parents[1] / 'templates/admin_payments.html').read_text()
    assert 'id="epay_timezone"' in template
    assert "'epay_pid', 'epay_timezone'" in template


@pytest.mark.parametrize('endtime', ['2026-11-01 01:30:00', '2026-03-08 02:30:00'])
def test_epay_ambiguous_or_nonexistent_wall_clock_is_not_time_evidence(environment, endtime):
    environment['epay_timezone'] = 'America/New_York'
    provider = payment_providers.EpayProvider()
    callback = payment.ProviderCallback(ORDER, 'trade', '2.00', 'CNY', 'epay', 'alipay')
    assert provider._success_time({'pid':'123', 'endtime':endtime}, {'amount':'2.00'}, callback) == (None, '')


# Reuse the existing real HTTP admin-auth/CSRF fixture, not a settings stub.
from test_payment_settings import client as admin_client


def test_admin_timezone_can_be_saved_and_loaded_over_authenticated_http(admin_client):
    initial = admin_client.get('/admin/payments/data').json()
    assert initial['epay_timezone'] == ''
    response = admin_client.post('/admin/payments/save',
        json={'revision':initial['revision'], 'epay_timezone':'Asia/Shanghai'},
        headers={'x-payment-csrf': initial['csrf_token']})
    assert response.status_code == 200
    assert response.json()['epay_timezone'] == 'Asia/Shanghai'
    assert admin_client.get('/admin/payments/data').json()['epay_timezone'] == 'Asia/Shanghai'
    page = admin_client.get('/admin/payments')
    assert page.status_code == 200 and 'id="epay_timezone"' in page.text
