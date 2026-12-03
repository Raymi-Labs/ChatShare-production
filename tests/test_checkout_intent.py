"""A3: checkout previews are signed, unpersisted and become the same order."""
import re
from pathlib import Path
import pytest
from test_memory_fixture_support import prepared_memory_off
from fastapi import FastAPI
from fastapi.testclient import TestClient
from gateway import saas
from utils import store, plans, configs

EMAIL = 'intent@example.test'
PLAN = 'plus-shared-1d'

@pytest.fixture
def client(db, monkeypatch):
    from app import templates
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 2)
    store.upsert_account('intent-account', plan_type='plus', status='healthy')
    prepared_memory_off('intent-account')
    store.create_user_with_trial(EMAIL, password_hash='synthetic', seed='intent-seed',
                                 status='active', trial_tier='plus', trial_total=0)
    monkeypatch.setattr(templates.env.loader, 'searchpath', [str(Path(__file__).resolve().parents[1] / 'templates')])
    monkeypatch.setattr(saas, '_page_auth', lambda request: (EMAIL, None))
    monkeypatch.setattr(saas, '_current_email', lambda request: EMAIL)
    monkeypatch.setattr(saas, '_verify_csrf', lambda *args: None)
    monkeypatch.setattr(saas, '_plan_capacity', lambda *args: {'ok': True})
    class Provider:
        name = 'mock'
        is_mock = True
        def begin(self, order):
            return {}
    provider = Provider()
    monkeypatch.setattr(saas.payment, 'get_provider', lambda: provider)
    monkeypatch.setattr(saas.payment, 'require_provider', lambda: provider)
    monkeypatch.setattr(saas.payment, 'payment_methods', lambda: [{'value': 'mock', 'label': '演示支付'}])
    api = FastAPI()
    api.add_api_route('/checkout', saas.checkout_page)
    api.add_api_route('/api/checkout', saas.api_checkout, methods=['POST'])
    with TestClient(api) as client:
        yield client


def preview(client):
    response = client.get('/checkout', params={'plan': PLAN})
    assert response.status_code == 200
    token = re.search(r'name="checkout_intent"[^>]*value="([^"]+)"', response.text).group(1)
    order_id = re.search(r'id="preview-order-id"[^>]*>(ord_[a-f0-9]+)<', response.text).group(1)
    return token, order_id


def submit(client, token, plan=PLAN):
    return client.post('/api/checkout', data={'plan': plan, 'checkout_intent': token}, follow_redirects=False)


def test_preview_does_not_persist_and_submission_keeps_visible_id(client):
    token, order_id = preview(client)
    assert store.list_orders() == []
    response = submit(client, token)
    assert response.status_code == 303
    assert response.headers['location'].endswith(order_id)
    assert store.get_order(order_id)['tier_id'] == PLAN
    assert submit(client, token).headers['location'] == response.headers['location']
    assert len(store.list_orders()) == 1


@pytest.mark.parametrize('change', ['signature', 'owner', 'plan', 'expired', 'price', 'currency', 'missing'])
def test_invalid_intent_cannot_create_order(client, monkeypatch, change):
    token, _ = preview(client)
    plan = PLAN
    if change == 'signature': token = token[:-1] + ('a' if token[-1] != 'a' else 'b')
    if change == 'owner': monkeypatch.setattr(saas, '_current_email', lambda request: 'other@example.test')
    if change == 'plan': plan = 'plus-shared-1w'
    if change == 'expired':
        now = saas.time.time()
        monkeypatch.setattr(saas.time, 'time', lambda: now + configs.order_pending_ttl + 1)
    if change == 'price':
        original = plans.plan_detail
        monkeypatch.setattr(plans, 'plan_detail', lambda value: {**original(value), 'price': 999})
    if change == 'currency': monkeypatch.setattr(saas.payment, 'expected_currency', lambda: 'USD')
    if change == 'missing': token = ''
    assert submit(client, token, plan).status_code == 400
    assert store.list_orders() == []


def test_preview_reserves_nothing_and_later_supply_shortage_still_allows_payment(client, monkeypatch):
    token, order_id = preview(client)
    assert store.list_orders() == []
    store.set_account_status('intent-account', 'disabled')
    monkeypatch.setattr(saas, '_plan_capacity', lambda *args: {'ok': False, 'reason': 'sold_out'})
    assert submit(client, token).status_code == 303
    assert store.get_order(order_id)['status'] == 'pending'
    assert store.get_meta('checkout.capacity.v1:' + order_id) is None


def test_paid_intent_replay_does_not_start_another_payment(client, monkeypatch):
    token, order_id = preview(client)
    submit(client, token)
    store.settle_order(order_id)
    monkeypatch.setattr(saas.payment, 'require_provider', lambda: pytest.fail('must not restart payment'))
    assert submit(client, token).status_code == 303
    assert len(store.list_orders()) == 1


@pytest.mark.parametrize('failure', ['provider', 'begin', 'settlement'])
def test_payment_failures_render_recoverable_page(client, monkeypatch, failure):
    token, order_id = preview(client)
    def unavailable(*args, **kwargs):
        raise saas.payment.PaymentError('unavailable', '支付暂不可用')
    if failure == 'provider':
        monkeypatch.setattr(saas.payment, 'require_provider', unavailable)
    else:
        provider = saas.payment.require_provider()
        if failure == 'begin':
            monkeypatch.setattr(provider, 'begin', unavailable)
        else:
            monkeypatch.setattr(provider, 'begin', lambda order: {'auto_settle': True})
            def fail_settlement(*args):
                raise store.StoreError('unavailable')
            monkeypatch.setattr(saas, '_fulfil_order', fail_settlement)
    response = submit(client, token)
    assert response.status_code == 503
    if failure == 'provider':
        assert store.get_order(order_id) is None
    else:
        assert order_id in response.text
        assert '/api/payment/resume' in response.text


def test_cycle_choices_share_id_and_cannot_repurpose_created_order(client):
    import json
    response = client.get('/checkout', params={'plan': PLAN})
    cycles = json.loads(re.search(r'const CYCLES = (.*);', response.text).group(1))
    assert len({c['preview_order_id'] for c in cycles}) == 1
    weekly = next(c for c in cycles if c['duration'] == '1w')
    assert submit(client, weekly['checkout_intent'], 'plus-shared-1w').status_code == 303
    daily = next(c for c in cycles if c['duration'] == '1d')
    assert submit(client, daily['checkout_intent']).status_code == 409
    assert len(store.list_orders()) == 1


def test_concurrent_submit_begins_payment_once(client, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier, Lock
    token, order_id = preview(client)
    calls = []
    lock = Lock()
    def begin(order):
        with lock:
            calls.append(order['order_id'])
        return {}
    monkeypatch.setattr(saas.payment.require_provider(), 'begin', begin)
    barrier = Barrier(4)
    def send(_):
        barrier.wait()
        return submit(client, token).status_code
    with ThreadPoolExecutor(max_workers=4) as pool:
        assert list(pool.map(send, range(4))) == [303] * 4
    assert calls == [order_id]
    assert len(store.list_orders()) == 1


def test_existing_pending_checkout_uses_resume(client):
    token, order_id = preview(client)
    submit(client, token)
    response = client.get('/checkout', params={'plan': 'plus-shared-1w', 'order': order_id})
    assert response.status_code == 200
    assert 'action="/api/payment/resume"' in response.text
    assert f'name="order_id" value="{order_id}"' in response.text
    assert store.get_order(order_id)['tier_id'] == PLAN
