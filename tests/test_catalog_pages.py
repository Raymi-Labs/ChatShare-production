"""Catalog UI regressions outside the protected acceptance suite."""
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import templates
from gateway import saas
from utils import configs, plans, store
from test_memory_fixture_support import prepared_memory_off


@pytest.fixture
def browser(db, monkeypatch):
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 2)
    monkeypatch.setattr(configs, 'app_env', 'test')
    monkeypatch.setattr(templates.env.loader, 'searchpath', [str(Path(__file__).resolve().parents[1] / 'templates')])
    templates.env.cache.clear()
    email = 'catalog-regression@example.test'
    store.create_user_with_trial(email, password_hash='synthetic', seed='catalog-regression',
                                 status='active', trial_tier='plus', trial_total=0)
    store.upsert_account('ready', plan_type='plus', status='healthy')
    prepared_memory_off('ready')
    monkeypatch.setattr(saas, '_current_email', lambda request: email)
    monkeypatch.setattr(saas, '_page_auth', lambda request: (email, None))
    calls = []
    class Provider:
        name = 'mock'
        is_mock = True
        def begin(self, order):
            calls.append(order)
            return {}
    provider = Provider()
    monkeypatch.setattr(saas.payment, 'get_provider', lambda: provider)
    monkeypatch.setattr(saas.payment, 'require_provider', lambda: provider)
    monkeypatch.setattr(saas.payment, 'payment_methods', lambda: [])
    api = FastAPI()
    api.add_api_route('/store', saas.store_page)
    api.add_api_route('/checkout', saas.checkout_page)
    api.add_api_route('/api/checkout', saas.api_checkout, methods=['POST'])
    with TestClient(api) as client:
        client.cookies.set(configs.user_csrf_cookie, 'csrf')
        yield client, calls


def test_fractional_price_and_long_opaque_id_remain_usable(browser):
    client, calls = browser
    pid = '套餐' * 70
    plans.save_plan(pid, tier='plus', density='shared', seat_count=8,
                    duration_days=1, amount_minor=725)
    assert client.get('/store').status_code == 200
    page = client.get('/checkout', params={'plan':pid})
    assert page.status_code == 200 and '7.25' in page.text
    result = client.post('/api/checkout', data={'plan':pid,'csrf_token':'csrf',
                         'checkout_intent':page.context['checkout_intent']}, follow_redirects=False)
    assert result.status_code == 303 and calls[0]['amount_minor'] == 725


def test_catalog_edit_between_verification_and_order_never_begins_payment(browser, monkeypatch):
    client, calls = browser
    pid = 'race-product'
    plans.save_plan(pid, tier='plus', density='shared', seat_count=8,
                    duration_days=1, amount_minor=700)
    page = client.get('/checkout', params={'plan':pid})
    original = store.create_order
    def concurrent_edit(*args, **kwargs):
        plans.save_plan(pid, tier='plus', density='shared', seat_count=9,
                        duration_days=1, amount_minor=700)
        return original(*args, **kwargs)
    monkeypatch.setattr(store, 'create_order', concurrent_edit)
    result = client.post('/api/checkout', data={'plan':pid,'csrf_token':'csrf',
                         'checkout_intent':page.context['checkout_intent']}, follow_redirects=False)
    assert result.status_code == 409
    assert calls == []
    assert store.list_orders()[0]['status'] == 'expired'

@pytest.mark.parametrize('tier,seats,days,amount', [
    (tier,seats,days,price*100)
    for tier,seats,prices in [('plus',5,[12,31,87]),('plus',3,[21,51,143]),('plus',1,[62,154,431]),
                              ('pro',5,[54,136,381]),('pro',3,[91,227,635]),('pro',1,[272,680,1904])]
    for days,price in zip([7,30,90],prices)
])
def test_launch_catalog_checkout_uses_exact_server_price(browser,tier,seats,days,amount):
    from utils import launch_pricing, catalog_store
    client,calls=browser
    catalog_store.all_rows()
    with store._connect() as conn:
        launch_pricing.apply(conn,expected_fingerprint=launch_pricing.fingerprint(conn))
    store.upsert_account('ready-pro',plan_type='pro',status='healthy')
    prepared_memory_off('ready-pro')
    pid=f'launch-202609-{tier}-{seats}p-{days}d'
    shop=client.get('/store')
    assert shop.context['selected']['days']==30
    assert shop.context['selected']['id']==launch_pricing.DEFAULT_PLAN
    assert len(shop.context['offers'])==18
    page=client.get('/checkout',params={'plan':pid})
    assert page.status_code==200
    assert page.context['plan']['amount_minor']==amount
    assert {r['days'] for r in page.context['duration_options']}=={7,30,90}
    response=client.post('/api/checkout',data={'plan':pid,'csrf_token':'csrf',
                        'checkout_intent':page.context['checkout_intent']},follow_redirects=False)
    assert response.status_code==303
    assert calls[0]['amount_minor']==amount
    assert calls[0]['snapshot_seat_count']==seats
    assert calls[0]['duration_seconds']==days*86400
