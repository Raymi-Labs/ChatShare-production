"""TC-005/006/017: persisted offers govern the real user/admin HTTP surfaces.

The operator seam is GET /admin/catalog and form POST /admin/catalog/save.
Fields mirror plans.save_plan plus plan_id, confirm=1 and the existing CSRF.
Only website identity and a non-network payment provider are substituted;
pricing, catalog versions, Holds, SQLite, templates, admin auth and CSRF are real.
"""
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app as application
from gateway import admin, saas
from test_memory_fixture_support import prepared_memory_off
from utils import audit, configs, payment, plans, store

NOW = 1_800_000_000
EMAIL = 'catalog-browser@example.test'
ADMIN = 'synthetic-catalog-admin'
ROOT = Path(__file__).resolve().parents[3]
DAYS = (1, 7, 30, 90, 365)
PRICES = (500, 2800, 9000, 18000, 36500)
IDS = tuple('offer_' + name for name in ('amber', 'birch', 'cedar', 'dawn', 'elm'))


def offer(pid, *, n=3, days=1, amount=500, listed=True):
    return plans.save_plan(pid, tier='plus', density='shared', seat_count=n,
                           duration_days=days, amount_minor=amount, currency='CNY', listed=listed)


@pytest.fixture
def web(db, monkeypatch, tmp_path):
    monkeypatch.setattr(store.time, 'time', lambda: NOW)
    for key, value in {'app_env':'test', 'max_shared_seeds_per_account':2,
                       'payment_currency':'CNY', 'audit_db_path':str(tmp_path/'audit.db')}.items():
        monkeypatch.setattr(configs, key, value)
    monkeypatch.setattr(audit, '_initialized_paths', set())
    monkeypatch.setattr(application.templates.env.loader, 'searchpath', [str(ROOT/'templates')])
    application.templates.env.cache.clear()
    monkeypatch.setattr(saas, '_page_auth', lambda request: (EMAIL, None))
    monkeypatch.setattr(saas, '_current_email', lambda request: EMAIL)
    monkeypatch.setattr(admin, 'admin_password', ADMIN)
    monkeypatch.setattr(admin, 'admin_ip_whitelist', [])
    monkeypatch.setattr(admin, 'admin_ip_whitelist_bypass_file', '')
    admin.rate_limit_buckets.clear()
    store.create_user_with_trial(EMAIL, password_hash='synthetic', seed='catalog-browser',
                                 status='active', trial_tier='plus', trial_total=0)
    store.upsert_account('catalog-upstream', plan_type='plus', status='healthy')
    prepared_memory_off('catalog-upstream', now=NOW)
    for pid, days, amount in zip(IDS, DAYS, PRICES):
        offer(pid, days=days, amount=amount)
    offer('other_vehicle', n=5, days=30, amount=3900)
    offer('not_for_sale', n=8, listed=False)
    calls = []
    class Channel:
        name = 'mock'
        is_mock = True
        def begin(self, order):
            calls.append(dict(order))
            return {}
    channel = Channel()
    monkeypatch.setattr(payment, 'get_provider', lambda *args, **kwargs: channel)
    monkeypatch.setattr(payment, 'require_provider', lambda *args, **kwargs: channel)
    monkeypatch.setattr(payment, 'provider_for_order', lambda *args, **kwargs: channel)
    monkeypatch.setattr(payment, 'payment_methods', lambda: [])
    api = FastAPI()
    for path, handler, methods in (
        ('/store', saas.store_page, ['GET']), ('/checkout', saas.checkout_page, ['GET']),
        ('/api/checkout', saas.api_checkout, ['POST']),
        ('/api/payment/resume', saas.api_payment_resume, ['POST']),
        ('/orders/{order_id}', saas.order_detail_page, ['GET']),
        ('/wallet', saas.wallet_page, ['GET']),
    ):
        api.add_api_route(path, handler, methods=methods)
    # Require actual application registration for the newly agreed admin seam.
    for route in application.app.routes:
        if getattr(route, 'path', '') in ('/admin/catalog', '/admin/catalog/save'):
            api.router.routes.append(route)
    with TestClient(api, raise_server_exceptions=False) as client:
        client.cookies.set(configs.user_csrf_cookie, 'synthetic-csrf')
        yield SimpleNamespace(client=client, calls=calls)
    admin.rate_limit_buckets.clear()


def submit(web, pid, *, intent=None, **extra):
    intent = intent or saas._checkout_intent('ord_'+'a'*24, EMAIL, pid, NOW+600)
    return web.client.post('/api/checkout', data={'plan':pid, 'checkout_intent':intent,
                           'csrf_token':'synthetic-csrf', **extra}, follow_redirects=False)


def test_tc_005_store_exposes_listed_opaque_offers_for_all_durations_and_vehicle_sizes(web):
    response = web.client.get('/store')
    assert response.status_code == 200
    for pid in (*IDS, 'other_vehicle'):
        assert pid in response.text, 'A persisted listed offer is not selectable on the store page: '+pid
    assert 'not_for_sale' not in response.text
    assert store.list_orders(email=EMAIL) == [], 'Browsing must not create an order or Hold'


def test_tc_005_checkout_cycles_preserve_opaque_ids_and_one_vehicle_promise(web):
    response = web.client.get('/checkout', params={'plan':IDS[0]})
    assert response.status_code == 200
    cycles = response.context['duration_options']
    assert {item['id'] for item in cycles} == set(IDS), 'Cycles mixed different N or reconstructed legacy IDs'
    assert {item['days'] for item in cycles} == set(DAYS)
    assert all(item['seat_count'] == 3 for item in cycles)
    selected = next(item for item in cycles if item['id'] == IDS[2])
    result = submit(web, selected['id'], intent=selected['checkout_intent'])
    assert result.status_code == 303
    order = store.list_orders(email=EMAIL)[0]
    assert (order['tier_id'], order['snapshot_seat_count'], order['duration_seconds'], order['amount_minor']) == (IDS[2],3,30*86400,9000)


@pytest.mark.parametrize('pid,available', [(IDS[0],True), ('other_vehicle',False)])
def test_tc_005_checkout_keeps_vehicle_capacity_visible_without_blocking_payment(web, pid, available):
    store.create_user_with_trial('occupant@example.test', password_hash='synthetic', seed='occupant',
                                 status='active', trial_tier='plus', trial_total=0)
    store.create_order('occupied-three-car', 'occupant@example.test', IDS[0], '5', reserve_capacity=True)
    response = web.client.get('/checkout', params={'plan':pid})
    assert response.status_code == 200
    assert response.context['payable'] is True
    assert response.context['capacity']['ok'] is available, 'Capacity must retain the occupied vehicle promise'


def test_tc_005_unlisted_offer_cannot_open_new_checkout(web):
    response = web.client.get('/checkout', params={'plan':'not_for_sale'}, follow_redirects=False)
    assert response.status_code in (303,400,404,409)
    assert not store.list_orders(email=EMAIL)


def test_tc_005_unlisting_between_preview_and_post_denies_new_purchase(web):
    intent = saas._checkout_intent('ord_'+'b'*24, EMAIL, IDS[0], NOW+600)
    offer(IDS[0], listed=False)
    response = submit(web, IDS[0], intent=intent)
    assert response.status_code in (400,404,409), 'Unlisted purchase must reject cleanly, not create or raise 500'
    assert store.list_orders(email=EMAIL) == [] and web.calls == []


@pytest.mark.parametrize('change', ['seat_count','duration'])
def test_tc_006_confirmed_offer_terms_cannot_change_without_new_preview(web, change):
    offer('mutable_offer', n=9, days=1, amount=700)
    intent = saas._checkout_intent('ord_'+'c'*24, EMAIL, 'mutable_offer', NOW+600)
    offer('mutable_offer', n=10 if change=='seat_count' else 9,
          days=7 if change=='duration' else 1, amount=700)
    response = submit(web, 'mutable_offer', intent=intent)
    assert response.status_code in (400,409), 'A same-price N/duration change silently replaced the confirmed promise'
    assert store.list_orders(email=EMAIL) == [] and web.calls == []


def test_tc_006_checkout_ignores_forged_client_amount(web):
    response = submit(web, IDS[0], amount='0.01', amount_minor='1', currency='USD', seat_count='999')
    assert response.status_code == 303
    order = store.list_orders(email=EMAIL)[0]
    assert (order['amount_minor'], order['currency'], order['snapshot_seat_count']) == (500,'CNY',3)
    assert len(web.calls) == 1 and web.calls[0]['amount_minor'] == 500


def old_snapshot():
    offer('snapshot_offer', n=7, days=30, amount=6700)
    store.create_order('snapshot-order', EMAIL, 'snapshot_offer', '67', payment_provider='mock',
                       currency='CNY', reserve_capacity=True)
    offer('snapshot_offer', n=9, days=365, amount=99000, listed=False)


def test_tc_006_existing_checkout_displays_frozen_n_duration_and_price(web):
    old_snapshot()
    response = web.client.get('/checkout', params={'plan':'snapshot_offer','order':'snapshot-order'})
    assert response.status_code == 200
    detail = response.context['plan']
    assert (detail['seat_count'],detail['days'],str(detail['price'])) == (7,30,'67')
    assert '7 人' in response.text and '30 天' in response.text
    assert store.get_order('snapshot-order')['snapshot_seat_count'] == 7


@pytest.mark.parametrize('path', ['/orders/snapshot-order','/wallet'])
def test_tc_006_history_displays_original_product_after_catalog_edit(web, path):
    old_snapshot()
    response = web.client.get(path)
    assert response.status_code == 200
    assert '7 人' in response.text, 'Historical order lost its original seat-count promise'
    assert '月' in response.text and '67' in response.text
    assert '9 人' not in response.text, 'Historical order adopted the edited offer'


def test_tc_006_pending_snapshot_can_resume_after_unlisting(web):
    old_snapshot()
    response = web.client.post('/api/payment/resume', data={
        'order_id':'snapshot-order','csrf_token':'synthetic-csrf'}, follow_redirects=False)
    assert response.status_code == 303
    assert len(web.calls) == 1
    assert (web.calls[0]['snapshot_seat_count'],web.calls[0]['duration_seconds'],web.calls[0]['amount_minor']) == (7,30*86400,6700)


def admin_data(**changes):
    return {'plan_id':'operator_offer','tier':'pro','density':'shared','seat_count':'4',
            'duration_days':'90','amount_minor':'12000','currency':'CNY','listed':'true',
            'confirm':'1','csrf_token':'synthetic-csrf', **changes}


def admin_post(web, data, *, authorized=True):
    headers = {'cookie':f'admin_auth={ADMIN}; {configs.user_csrf_cookie}=synthetic-csrf'} if authorized else {}
    return web.client.post('/admin/catalog/save', data=data, headers=headers, follow_redirects=False)


def test_tc_017_admin_can_save_edit_and_unlist_catalog_offer(web):
    page = web.client.get('/admin/catalog', headers={'cookie':f'admin_auth={ADMIN}'})
    assert page.status_code == 200
    assert '/admin/catalog/save' in page.text and 'csrf_token' in page.text
    assert admin_post(web, admin_data()).status_code in (200,303)
    row = plans.plan_detail('operator_offer')
    assert (row['seat_count'],row['days'],row['amount_minor'],row['currency'],row['listed']) == (4,90,12000,'CNY',True)
    version = row['version']
    assert admin_post(web, admin_data(listed='false')).status_code in (200,303)
    row = plans.plan_detail('operator_offer')
    assert not row['listed'] and row['version'] > version
    assert 'operator_offer' not in web.client.get('/store').text
    assert admin_post(web, admin_data(listed='true')).status_code in (200,303)
    assert plans.plan_detail('operator_offer')['listed']


@pytest.mark.parametrize('changes', [
    {'amount_minor':'-1'}, {'amount_minor':'12.5'}, {'density':'solo','seat_count':'4'},
    {'duration_days':'2'}, {'currency':'USD'}, {'listed':'perhaps'},
])
def test_tc_005_admin_rejects_invalid_product_terms_without_persistence(web, changes):
    result = admin_post(web, admin_data(**changes))
    assert result.status_code in (400,422), 'Invalid catalog input must be rejected by the server'
    assert plans.plan_detail('operator_offer') is None


@pytest.mark.parametrize('boundary', ['auth','csrf','confirm'])
def test_tc_017_catalog_mutation_requires_admin_csrf_and_confirmation(web, boundary):
    data = admin_data()
    if boundary in ('csrf','confirm'):
        data.pop('csrf_token' if boundary=='csrf' else 'confirm')
    response = admin_post(web, data, authorized=boundary!='auth')
    expected = (401,403,302,303) if boundary=='auth' else (403,) if boundary=='csrf' else (400,422)
    assert response.status_code in expected
    if response.status_code in (302,303):
        assert 'login' in response.headers['location']
    assert plans.plan_detail('operator_offer') is None


def test_tc_017_catalog_database_failure_is_not_a_successful_save(web):
    with store._connect() as conn:
        conn.execute("CREATE TRIGGER deny_catalog_insert BEFORE INSERT ON plan_catalog "
                     "BEGIN SELECT RAISE(ABORT,'synthetic-write-failure'); END")
    response = admin_post(web, admin_data())
    assert response.status_code in (500,503), 'A failed persistent save must not report success'
    assert plans.plan_detail('operator_offer') is None
