"""Operator behavior on real isolated SQLite, including dual-tier and failure cases."""
import json
import time
from decimal import Decimal

import pytest

from conftest import build_access_token
from test_memory_fixture_support import prepared_memory_off
from utils import configs, entitlement_store, payment, plans, store
from utils import pool_inventory as inventory, pool_switch, seat_store, seed_lifecycle


@pytest.fixture(autouse=True)
def environment(db, monkeypatch):
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    monkeypatch.setattr(configs, 'app_env', 'test')


def account(name, tier='plus', workspace=None, email=None):
    token = 'sess-inventory-' + name
    at = build_access_token(tier, email or name+'@upstream.test', account_id=workspace or name, user_id='member-'+name if not workspace else workspace)
    store.upsert_account(token, plan_type=tier, status='healthy', real_email=email or name+'@upstream.test',
                         refresh_info=json.dumps({'credential_set': {'access_token': at, 'session_token': token}}))
    prepared_memory_off(token, now=int(time.time()))
    return token


def test_operation_identifier_survives_session_rotation():
    from gateway import admin_pool
    token = account('rotation')
    before = inventory.snapshot()['rows'][0]['operation_id']
    assert store.rename_account(token, token + '-rotated')
    after = inventory.snapshot()['rows'][0]['operation_id']
    assert after == before
    assert admin_pool._token_for_anon(before) == token + '-rotated'


def purchase(email, tier='plus', days='1m', density='shared', order=None):
    now = int(time.time())
    if not store.get_user_auth(email):
        store.create_user_with_trial(email, password_hash='synthetic', seed='seed-'+email, status='active', trial_tier='plus', trial_total=0)
    oid = order or email+'-'+tier
    plan = f'{tier}-{density}-{days}'
    price = plans.plan_detail(plan)['price']
    store.create_order(oid, email, plan, str(price), payment_provider='epay', currency='CNY')
    store.settle_verified_payment(payment.VerifiedPaymentReceipt(order_id=oid, provider='epay', transaction_id='tx-'+oid,
        amount_minor=int(Decimal(str(price))*100), currency='CNY', paid_at=now, time_source='provider_callback'), now=now)
    ent = next(e for e in entitlement_store.list_user_entitlements(email)['entitlements'] if e['tier']==tier)
    entitlement_store.activate_entitlement(email, ent['entitlement_id'])
    return ent['entitlement_id']


def test_twelve_credentials_show_one_account_with_no_secret_or_duplicated_supply():
    for i in range(12):
        account(str(i), 'pro', workspace='same', email='same@upstream.test')
    snap = inventory.snapshot()
    assert len(snap['rows']) == 1
    row = snap['rows'][0]
    assert row['credential_count'] == 12 and row['purpose'] == '待自动组车'
    assert row['seats'] == [] and row['health'] == 'healthy'
    pro = next(t for t in snap['supply'] if t['tier']=='pro')
    assert pro['idle'] == 1
    assert [o['potential'] for o in pro['offers']] == [1,3,5]
    assert 'sess-inventory' not in json.dumps(snap) and 'access_token' not in json.dumps(snap)


def test_same_email_different_workspaces_do_not_merge():
    first = account('a', workspace='a', email='same@upstream.test')
    account('b', workspace='b', email='same@upstream.test')
    assert len(inventory.snapshot()['rows']) == 2
    with store._connect() as conn:
        assert store.sibling_account_tokens(conn, first) == [first]


def test_dual_entitlements_show_real_seats_and_search_both():
    account('a'); account('b', 'pro')
    purchase('user@example.test'); purchase('user@example.test', 'pro')
    from gateway.admin_inventory import view
    result = view({'q': 'user@example.test'})
    assert len(result['rows']) == 2 and len(result['user']['relations']) == 2
    assert all(r['used']==1 and r['size']==3 and r['vacant']==2 for r in result['rows'])
    assert all(r['seats'][0]['email']=='user@example.test' for r in result['rows'])


def test_pause_stops_new_orders_without_disconnecting_existing_user_and_archive_guard():
    token = account('a')
    eid = purchase('one@example.test')
    row = inventory.snapshot()['rows'][0]
    inventory.control(row['id'], 'pause')
    after = inventory.snapshot()['rows'][0]
    assert after['health']=='healthy' and after['paused'] and not after['accepts_new']
    assert entitlement_store.list_user_entitlements('one@example.test')['entitlements'][0]['status']=='active'
    with pytest.raises(ValueError, match='有效席位'):
        inventory.control(row['id'], 'archive')
    assert not seed_lifecycle.capacity_check('plus','shared',seat_count=3)['ok']
    inventory.control(row['id'], 'resume')
    assert inventory.snapshot()['rows'][0]['vacant']==2


def test_archive_excludes_empty_account_and_restore_keeps_pause():
    account('a'); row = inventory.snapshot()['rows'][0]
    inventory.control(row['id'], 'archive')
    assert inventory.snapshot()['supply'][0]['idle']==0
    inventory.control(row['id'], 'unarchive')
    assert inventory.snapshot()['rows'][0]['paused']
    inventory.control(row['id'], 'resume')
    assert inventory.snapshot()['supply'][0]['idle']==1


def test_batch_switch_is_partial_idempotent_and_keeps_paid_terms():
    source = account('source')
    ids = [purchase(f'user{i}@example.test') for i in range(3)]
    target = account('target')
    inventory.control(store.get_account(source)['account_id'], 'pause')
    purchase('other@example.test')  # two spare seats in target
    before = {r['order_id']:r for r in store.list_orders()}
    preview = pool_switch.preview(store.get_account(source)['account_id'])
    assert [r['status'] for r in preview['items']].count('ready') == 2
    assert [r['status'] for r in preview['items']].count('unavailable') == 1
    with store._connect() as conn:
        assert all(seat_store.get(conn,eid).account_id==store.get_account(source)['account_id'] for eid in ids)
    result = pool_switch.commit(preview['batch_id'], 'test-admin')
    assert [r['status'] for r in result['items']].count('completed') == 2
    assert pool_switch.commit(preview['batch_id'], 'test-admin') == result
    assert {r['order_id']:r for r in store.list_orders()} == before
    rows = inventory.snapshot()['rows']
    assert sorted(r['used'] for r in rows)==[1,3]


def test_switch_rechecks_capacity_after_preview():
    source=account('source'); eid=purchase('user@example.test')
    target=account('target')
    inventory.control(store.get_account(source)['account_id'], 'pause')
    preview=pool_switch.preview(store.get_account(source)['account_id'])
    inventory.control(store.get_account(target)['account_id'], 'pause')
    result=pool_switch.commit(preview['batch_id'],'test-admin')
    assert result['items'][0]['status']=='failed'
    with store._connect() as conn:
        assert seat_store.get(conn,eid).account_id==store.get_account(source)['account_id']


def test_holding_and_pending_claims_match_allocator():
    token=account('a'); eid=purchase('retained@example.test')
    with store._connect() as conn:
        conn.execute('UPDATE orders SET expires_at=?,service_start_at=? WHERE email=?',(int(time.time())-60,int(time.time())-30*86400-60,'retained@example.test'))
        conn.commit()
    store.create_user_with_trial('pending@example.test',password_hash='x',seed='pending',status='active',trial_tier='plus',trial_total=0)
    store.create_order('hold','pending@example.test','plus-shared-1m','51',payment_provider='epay',currency='CNY',reserve_capacity=True)
    row=inventory.snapshot()['rows'][0]
    assert row['used']==2 and row['vacant']==1
    assert [s['state'] for s in row['seats']].count('holding')==1
    assert [s['state'] for s in row['seats']].count('pending')==1


def test_paused_account_can_renew_existing_formal_seat():
    token=account('a');purchase('user@example.test')
    inventory.control(store.get_account(token)['account_id'], 'pause')
    store.create_order('renewal', 'user@example.test', 'plus-shared-1m', '51',
                       payment_provider='epay', currency='CNY', reserve_capacity=True)
    with store._connect() as conn:
        hold=json.loads(conn.execute('SELECT value FROM meta WHERE key=?',
                       (seed_lifecycle._RESERVATION_PREFIX+'renewal',)).fetchone()[0])
    assert hold['account']==token
    assert inventory.snapshot()['rows'][0]['used']==1


def test_five_seat_vehicle_does_not_fall_back_to_global_three():
    from utils import catalog_store
    token=account('a')
    catalog_store.save('five', tier='plus',density='shared',seat_count=5,duration_days=30,amount_minor=1000)
    for i in range(4):
        email=f'five{i}@example.test'
        store.create_user_with_trial(email,password_hash='x',seed=email,status='active',trial_tier='plus',trial_total=0)
        store.create_order(email,email,'five','10',payment_provider='epay',currency='CNY',reserve_capacity=True)
    row=inventory.snapshot()['rows'][0]
    assert row['used']==4 and row['size']==5 and row['vacant']==1
    assert len(row['seats'])==5
    assert not seed_lifecycle.capacity_check('plus','shared',seat_count=3)['ok']


def test_checkout_prefers_least_occupied_compatible_account():
    first=account('z');purchase('first@example.test')
    idle=account('a')
    store.create_user_with_trial('next@example.test',password_hash='x',seed='next',status='active',trial_tier='plus',trial_total=0)
    store.create_order('next','next@example.test','plus-shared-1m','51',reserve_capacity=True)
    hold=json.loads(store.get_meta(seed_lifecycle._RESERVATION_PREFIX+'next',strict=True))
    assert hold['account']==idle and hold['account']!=first


def test_new_inventory_http_auth_csrf_and_no_secret(monkeypatch):
    from pathlib import Path
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from jinja2 import FileSystemLoader
    from app import templates
    from gateway import admin, admin_pool
    monkeypatch.setattr(templates.env,'loader',FileSystemLoader(str(Path(__file__).resolve().parents[1]/'templates')))
    monkeypatch.setattr(admin,'admin_password','pool-test-password')
    monkeypatch.setattr(admin,'admin_ip_whitelist',[])
    app=FastAPI()
    app.add_api_route('/admin/pool',admin_pool.inventory_page)
    app.add_api_route('/admin/pool/data',admin_pool.inventory_data)
    app.add_api_route('/admin/pool/operate',admin_pool.inventory_mutate,methods=['POST'])
    token=account('private');aid=store.get_account(token)['account_id']
    with TestClient(app) as client:
        assert client.get('/admin/pool',follow_redirects=False).status_code==302
        assert client.get('/admin/pool/data').status_code==401
        client.cookies.set('admin_auth','pool-test-password')
        page=client.get('/admin/pool')
        assert page.status_code==200 and 'private@upstream.test' in page.text
        assert token not in page.text
        assert client.post('/admin/pool/operate',json={'action':'pause','account_id':aid}).status_code==403
        data=client.get('/admin/pool/data').json()
        assert data['pool_total']==1 and token not in json.dumps(data)


def test_rotation_keeps_visible_identity_and_control():
    token=account('rotate')
    row=inventory.snapshot()['rows'][0]
    inventory.control(row['id'],'pause')
    store.rename_account(token,'sess-rotated-current')
    current=inventory.snapshot()['rows'][0]
    assert current['id']==row['id'] and current['paused'] and not current['accepts_new']


def test_grouped_delete_cannot_leave_duplicate_credentials_in_inventory():
    from gateway import admin_pool
    tokens=[account(str(i),workspace='same',email='same@upstream.test') for i in range(3)]
    admin_pool._soft_delete_one(tokens[0],reason='synthetic grouped deletion')
    assert inventory.snapshot()['rows']==[]
    assert len(json.loads(store.get_meta(admin_pool.TRASH_META_KEY)))==3


def test_failed_shared_configuration_is_not_a_health_gate():
    token = account('unchecked')
    now = int(time.time())
    store.set_probe_dimensions(token, json.dumps({'dimensions': {'memory_policy': {
        'status': 'unknown', 'reason': 'settings_unavailable', 'checked_at': now}}}), now)
    row = inventory.snapshot()['rows'][0]
    assert row['health_label'] == '正常'
    assert row['last_check'] == 0, 'shared settings are not a health check'
    assert row['health_reason'] == ''
    assert row['accepts_new']


def test_diagnostic_survives_reload_and_rejects_replaced_credentials():
    token = account('diagnostic')
    initial = store.get_account_snapshot(token=token)
    assert inventory.record_diagnostic(initial, {'result': 'failed', 'reason': 'invalid_credential'}, 123)
    row = inventory.snapshot()['rows'][0]
    assert row['diagnostic']['reason'] == 'invalid_credential'
    assert row['diagnostic']['checked_at'] == 123
    # Evidence is descriptive: it cannot clear pause or admit a failed import.
    assert store.get_account(token)['status'] == 'healthy'
    with store._connect() as conn:
        conn.execute('UPDATE accounts SET credential_version=credential_version+1 WHERE token=?', (token,))
    assert not inventory.record_diagnostic(initial, {'result': 'passed', 'reason': 'ok'}, 124)
    assert inventory.snapshot()['rows'][0]['diagnostic'] is None


def test_older_diagnostic_cannot_overwrite_newer_result():
    token = account('ordered-diagnostic')
    initial = store.get_account_snapshot(token=token)
    assert inventory.record_diagnostic(initial, {'result': 'passed', 'reason': 'ok'}, 200)
    assert not inventory.record_diagnostic(initial, {'result': 'failed', 'reason': 'invalid_credential'}, 199)
    row = inventory.snapshot()['rows'][0]
    assert row['diagnostic']['result'] == 'passed'
    assert row['diagnostic']['checked_at'] == 200
