"""TC013: a legacy refund URL must not bypass entitlement preview/confirmation.

Real payments, dual-tier Seats, auth, CSRF, SQLite and rendered page script.
Only the payment channel is a synthetic call recorder. Node executes the actual
page script against a minimal DOM: it proves detail-link generation, not browser QA.
"""
from decimal import Decimal
from html import unescape
from pathlib import Path
import json
import re
import shutil
import sqlite3
import subprocess
import time
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jinja2 import FileSystemLoader

from app import templates
from gateway import admin, user
from utils import audit, configs, entitlement_store, payment, plans, store
from test_memory_fixture_support import prepared_memory_off

NOW = 1_800_000_000
EMAIL = 'legacy-refund-owner@example.test'
SEED = 'PRIVATE_REFUND_SEED'
ADMIN = 'synthetic-refund-admin'
PATH = '/admin/orders/refund'


class Channel:
    name = 'epay'
    is_mock = False

    def __init__(self):
        self.calls = []

    def query(self, order):
        self.calls.append(('query', order['order_id']))
        return payment.ProviderQuery(payment.QUERY_UNKNOWN)

    def refund(self, order, transaction_id, amount):
        self.calls.append(('refund', order['order_id']))
        return payment.ProviderRefund(payment.REFUND_SUCCEEDED, refund_id='synthetic-refund')


@pytest.fixture
def surface(db, monkeypatch, tmp_path):
    monkeypatch.setattr(time, 'time', lambda: NOW)
    monkeypatch.setattr(admin, 'admin_password', ADMIN)
    monkeypatch.setattr(admin, 'admin_ip_whitelist', [])
    monkeypatch.setattr(admin, 'admin_ip_whitelist_bypass_file', '')
    monkeypatch.setattr(admin, 'admin_ip_whitelist_dryrun', False)
    monkeypatch.setattr(admin, 'api_prefix', '')
    monkeypatch.setattr(configs, 'audit_db_path', str(tmp_path / 'audit.db'))
    monkeypatch.setattr(configs, 'app_env', 'test')
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    monkeypatch.setattr(templates.env, 'loader', FileSystemLoader(str(Path(__file__).resolve().parents[3] / 'templates')))
    admin.rate_limit_buckets.clear()
    store.create_user_with_trial(EMAIL, password_hash='synthetic', seed=SEED, status='active', trial_tier='plus', trial_total=0)
    for tier in ('plus', 'pro'):
        token = 'PRIVATE_REFUND_' + tier + '_TOKEN'
        store.upsert_account(token, plan_type=tier, status='healthy')
        prepared_memory_off(token, now=NOW)
        plan = tier + '-shared-1d'
        price = plans.plan_detail(plan)['price']
        oid = tier + '-paid-order'
        store.create_order(oid, EMAIL, plan, str(price), payment_provider='epay', currency='CNY')
        receipt = payment.VerifiedPaymentReceipt(order_id=oid, provider='epay', transaction_id='txn-' + oid,
            amount_minor=int(Decimal(str(price)) * 100), currency='CNY', paid_at=NOW, time_source='provider_callback')
        assert store.settle_verified_payment(receipt, now=NOW)
        eid = next(x['entitlement_id'] for x in entitlement_store.list_user_entitlements(EMAIL, NOW)['entitlements'] if x['tier'] == tier)
        assert entitlement_store.activate_entitlement(EMAIL, eid, NOW)['status'] == 'active'
    channel = Channel()
    monkeypatch.setattr(payment, 'get_provider', lambda name=None: channel)
    api = FastAPI()
    api.add_api_route(PATH, admin.routing_admin_order_refund, methods=['POST'])
    api.add_api_route('/admin/orders', admin.routing_admin_orders_page, methods=['GET'])
    api.add_api_route('/admin/orders/detail', admin.routing_admin_order_detail, methods=['GET'])
    client = TestClient(api, raise_server_exceptions=False)
    client.cookies.set('admin_auth', ADMIN)
    client.cookies.set(configs.user_csrf_cookie, 'synthetic-csrf')
    yield client, channel
    admin.rate_limit_buckets.clear()


def snapshot():
    with store._connect() as conn:
        return {name: sorted(conn.execute('SELECT * FROM ' + name).fetchall(), key=repr)
                for name in ('users', 'orders', 'user_entitlements', 'entitlement_seats', 'payment_receipts')}


def post(client, **fields):
    return client.post(PATH, json={'order_id': 'plus-paid-order', 'csrf_token': 'synthetic-csrf', **fields}, follow_redirects=False)


@pytest.mark.parametrize('prefix', ['', 'ops-test'])
def test_replayed_refund_returns_precise_migration_link_without_any_money_or_entitlement_effect(surface, monkeypatch, prefix):
    client, channel = surface
    monkeypatch.setattr(admin, 'api_prefix', prefix)
    before = snapshot()
    for _ in range(2):
        response = post(client)
        assert channel.calls == []
        assert snapshot() == before
        assert response.status_code == 409, response.text
        target = ('/' + prefix if prefix else '') + '/admin/entitlement-ops?query=plus-paid-order'
        assert target in response.text
        assert '权益' in response.text and '预览' in response.text
        assert EMAIL not in response.text and SEED not in response.text
    events = [e for e in audit.recent() if e['action'] == 'payment.refund_rejected']
    assert len(events) == 2 and all(not e['ok'] for e in events)
    assert all(e['subject'] == audit.subject_id(EMAIL) and e['detail']['order_id'] == 'plus-paid-order' for e in events)
    assert EMAIL not in json.dumps(events) and SEED not in json.dumps(events)


@pytest.mark.parametrize('gate,expected', [('anonymous',401), ('ordinary_user',401), ('csrf_missing',403), ('csrf_wrong',403), ('ip',403)])
def test_legacy_refund_auth_csrf_and_ip_precede_migration_and_mutation(surface, monkeypatch, gate, expected):
    client, channel = surface
    before = snapshot()
    fields = {}
    if gate in ('anonymous', 'ordinary_user'):
        client.cookies.delete('admin_auth')
        if gate == 'ordinary_user':
            assert store.create_user_session('refund-device', EMAIL, now=NOW, expires_at=NOW + 3600)
            client.cookies.set(configs.user_session_cookie, user._issue_session(EMAIL, pw_version=1, sid='refund-device'))
    elif gate == 'csrf_missing':
        fields['csrf_token'] = ''
    elif gate == 'csrf_wrong':
        fields['csrf_token'] = 'wrong'
    else:
        monkeypatch.setattr(admin, 'admin_ip_whitelist', ['192.0.2.1'])
    response = post(client, **fields)
    assert response.status_code == expected, response.text
    assert channel.calls == [] and snapshot() == before
    assert '/admin/entitlement-ops' not in response.text


@pytest.mark.parametrize('order_id,expected', [('',400), ('missing-order',404)])
def test_legacy_refund_distinguishes_missing_id_and_unknown_order(surface, order_id, expected):
    client, channel = surface
    before = snapshot()
    response = post(client, order_id=order_id)
    assert response.status_code == expected, response.text
    assert not channel.calls and snapshot() == before


def test_real_order_read_failure_is_503_without_provider_call(surface, monkeypatch):
    client, channel = surface
    real = store._connect
    denied = []
    def connect():
        conn = real()
        def authorize(action, table, *rest):
            if action == sqlite3.SQLITE_READ and table == 'orders':
                denied.append(table)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        conn.set_authorizer(authorize)
        return conn
    before = snapshot()
    with monkeypatch.context() as patch:
        patch.setattr(store, '_connect', connect)
        response = post(client)
    assert denied and response.status_code == 503, response.text
    assert not channel.calls and snapshot() == before


NODE_DOM = r'''
const fs = require('fs'), vm = require('vm');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const nodes = {};
const document = {getElementById(id) {
  return nodes[id] ||= {value:'', hidden:false, textContent:'', innerHTML:'',
    addEventListener(){}, querySelectorAll(){return [];}};
}};
const context = vm.createContext({document, URLSearchParams, console,
  fetch: async url => ({ok:true, json:async()=>String(url).includes('/orders/detail?')
    ? {order:input.orders[new URL(url, 'http://local').searchParams.get('order_id')]}
    : {orders:[], total:0}})});
(async()=>{
  vm.runInContext(input.script, context);
  const result=[];
  for(const id of Object.keys(input.orders)) {
    await vm.runInContext('loadDetail('+JSON.stringify(id)+')', context);
    result.push({id, html:nodes.detailBody.innerHTML});
  }
  process.stdout.write(JSON.stringify(result));
})().catch(error=>{console.error(error);process.exit(1)});
'''


@pytest.mark.parametrize('prefix', ['', 'ops-test'])
def test_rendered_detail_script_links_each_exact_order_to_preview_and_keeps_other_actions(surface, monkeypatch, prefix):
    client, _ = surface
    monkeypatch.setattr(admin, 'api_prefix', prefix)
    hostile_id = 'order & ? / " <x>'
    store.create_order(hostile_id, EMAIL, 'plus-shared-1d', '2', payment_provider='epay', currency='CNY')
    orders = {}
    for oid in ('plus-paid-order', 'pro-paid-order', hostile_id):
        response = client.get('/admin/orders/detail', params={'order_id':oid})
        assert response.status_code == 200
        orders[oid] = response.json()['order']
    page = client.get('/admin/orders')
    assert page.status_code == 200
    script = next(s for s in re.findall(r'<script[^>]*>(.*?)</script>', page.text, re.S) if 'basePath' in s)
    node = shutil.which('node')
    assert node, 'Node is required to execute the rendered detail script'
    run = subprocess.run([node, '-e', NODE_DOM], input=json.dumps({'script':script,'orders':orders}),
                         text=True, capture_output=True, timeout=15)
    assert run.returncode == 0, run.stderr
    rendered = json.loads(run.stdout)
    assert len(rendered) == len(orders)
    for row in rendered:
        links = [unescape(href) for href in re.findall(r'<a\b[^>]*href="([^"]+)"', row['html'])]
        links = [urlsplit(link) for link in links if '/entitlement-ops' in link]
        assert len(links) == 1, row['html']
        assert links[0].path == ('/' + prefix if prefix else '') + '/admin/entitlement-ops'
        assert parse_qs(links[0].query) == {'query':[row['id']]}
        assert 'refundBtn' not in row['html']
        assert 'fulfilBtn' in row['html'] and 'flagBtn' in row['html']
        assert SEED not in row['html']
    assert '/orders/refund' not in script and 'doRefund' not in script
    assert '/orders/fulfil' in script and '/orders/flag' in script
