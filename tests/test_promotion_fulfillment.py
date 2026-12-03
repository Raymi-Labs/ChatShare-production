"""An explicit delivery retry must materialize formal Seats, not legacy bindings."""
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gateway import saas
from test_memory_fixture_support import prepared_memory_off
from utils import configs, entitlement_store, payment, plans, store

NOW = 1_800_000_000
EMAIL = 'fulfillment@example.test'
OTHER = 'another-fulfillment@example.test'


@pytest.fixture
def client(db, monkeypatch):
    monkeypatch.setattr(time, 'time', lambda: NOW)
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    for email in (EMAIL, OTHER):
        store.create_user_with_trial(email, password_hash='synthetic', seed=email,
                                    status='active', trial_tier='plus', trial_total=0)
    monkeypatch.setattr(saas, '_current_email', lambda request: EMAIL)
    monkeypatch.setattr(saas, '_verify_csrf', lambda request, token: None)
    app = FastAPI()
    app.add_api_route('/api/fulfillment/retry', saas.api_fulfillment_retry, methods=['POST'])
    with TestClient(app) as value:
        yield value


def paid(tier='plus', email=EMAIL):
    oid = tier + '-' + email
    detail = plans.plan_detail(tier + '-shared-1m')
    store.create_order(oid, email, detail['id'], str(detail['price']),
                       payment_provider='epay', payment_method='alipay', currency='CNY')
    assert store.settle_verified_payment(payment.VerifiedPaymentReceipt(
        order_id=oid, provider='epay', transaction_id=oid,
        amount_minor=detail['amount_minor'], currency='CNY', paid_at=NOW,
        time_source='provider_callback'), now=NOW)
    return oid


def supply(tier='plus', token=None):
    token = token or tier + '-ready'
    store.upsert_account(token, plan_type=tier, status='healthy')
    prepared_memory_off(token, now=NOW)
    return token


def entries(email=EMAIL):
    return entitlement_store.list_user_entitlements(email, NOW)['entitlements']


def retry(client):
    return client.post('/api/fulfillment/retry', data={'email': OTHER}, follow_redirects=False)


@pytest.mark.parametrize('tier', ['plus', 'pro'])
def test_retry_after_supply_delivers_formal_seat_without_rebilling(client, tier):
    oid = paid(tier)
    paid(tier, OTHER)
    before = store.get_order(oid, strict=True)
    assert entries()[0]['status'] == 'pending_activation'
    supply(tier)
    response = retry(client)
    assert response.status_code == 303
    assert response.headers['location'] == '/dashboard?fulfil=ok'
    assert entries()[0]['status'] == 'active'
    seat = entries()[0]['account_id']
    assert entries(OTHER)[0]['status'] == 'pending_activation'
    assert retry(client).headers['location'] == '/dashboard?fulfil=ok'
    assert entries()[0]['account_id'] == seat
    assert store.get_order(oid, strict=True)['expires_at'] == before['expires_at']
    assert store.get_order(oid, strict=True)['service_start_at'] == before['service_start_at']
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM payment_receipts').fetchone()[0] == 2
        assert conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0] == 1
        assert not conn.execute('SELECT current_account FROM users WHERE seed=?', (EMAIL,)).fetchone()[0]


def test_retry_without_supply_does_not_claim_success(client):
    paid()
    assert retry(client).headers['location'] != '/dashboard?fulfil=ok'
    assert entries()[0]['status'] == 'pending_activation'


def test_retry_does_not_move_existing_unhealthy_seat(client):
    paid()
    token = supply()
    item = entries()[0]
    delivered = entitlement_store.activate_entitlement(EMAIL, item['entitlement_id'], NOW)
    original = delivered['account_id']
    store.upsert_account(token, status='unhealthy')
    supply(token='healthy-replacement')
    assert retry(client).headers['location'] != '/dashboard?fulfil=ok'
    assert entries()[0]['status'] == 'pending_activation'
    with store._connect() as conn:
        assert conn.execute('SELECT account_id FROM entitlement_seats WHERE entitlement_id=?',
                            (item['entitlement_id'],)).fetchone()[0] == original


def test_retry_reports_partial_tier_delivery_as_pending(client):
    paid('plus')
    paid('pro')
    supply('plus')
    assert retry(client).headers['location'] != '/dashboard?fulfil=ok'
    assert {item['tier']: item['status'] for item in entries()} == {
        'plus': 'active', 'pro': 'pending_activation'}
    supply('pro')
    assert retry(client).headers['location'] == '/dashboard?fulfil=ok'
    assert all(item['status'] == 'active' for item in entries())


def test_pure_legacy_retry_retains_original_route(client):
    store.create_order('legacy', EMAIL, 'plus-shared-1m', '39')
    store.activate_order('legacy', NOW + 30 * 86400)
    assert entries() == []
    token = supply()
    assert retry(client).headers['location'] == '/dashboard?fulfil=ok'
    with store._connect() as conn:
        assert conn.execute('SELECT current_account FROM users WHERE seed=?', (EMAIL,)).fetchone()[0] == token
