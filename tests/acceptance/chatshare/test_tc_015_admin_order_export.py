"""TC015: export all matching orders using the administrator's applied filters.

Real route auth, SQLite, CSV, audit and rendered script. Node's minimal DOM proves
link state only; desktop/mobile browser interaction remains a separate proof.
"""
import csv
import io
import json
from pathlib import Path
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
from gateway import admin, onboarding_commerce, user
from utils import audit, configs, store

NOW = 1_800_000_000
OWNER = 'owner-export@example.test'
PEER = 'peer-export@example.test'
EXPORT = '/admin/api/orders/export.csv'


@pytest.fixture
def surface(db, monkeypatch, tmp_path):
    monkeypatch.setattr(time, 'time', lambda: NOW)
    monkeypatch.setattr(admin, 'admin_password', 'synthetic-export-admin')
    monkeypatch.setattr(admin, 'admin_ip_whitelist', [])
    monkeypatch.setattr(admin, 'api_prefix', '')
    monkeypatch.setattr(configs, 'audit_db_path', str(tmp_path / 'audit.db'))
    monkeypatch.setattr(templates.env, 'loader', FileSystemLoader(str(Path(__file__).resolve().parents[3] / 'templates')))
    admin.rate_limit_buckets.clear()
    store.create_user_with_trial(OWNER, password_hash='synthetic', seed='private-export-seed', status='active', trial_tier='plus', trial_total=3)
    assert store.create_user_session('export-device', OWNER, now=NOW, expires_at=NOW+3600)
    api = FastAPI()
    api.include_router(onboarding_commerce.router)
    api.add_api_route('/admin/orders/data', admin.routing_admin_orders_data, methods=['GET'])
    api.add_api_route('/admin/orders', admin.routing_admin_orders_page, methods=['GET'])
    client = TestClient(api, raise_server_exceptions=False)
    client.cookies.set('admin_auth', 'synthetic-export-admin')
    yield client
    admin.rate_limit_buckets.clear()


def order(oid, *, email=OWNER, tier='plus-shared-1d', status='paid', at=NOW):
    store.create_order(oid, email, tier, '2', status=status, currency='CNY')
    with store._connect() as conn:
        conn.execute('UPDATE orders SET created_at=? WHERE order_id=?', (at,oid))


def rows(response):
    assert response.status_code == 200, response.text
    assert 'text/csv' in response.headers.get('content-type','')
    assert 'attachment' in response.headers.get('content-disposition','')
    assert 'private-export-seed' not in response.text
    return list(csv.DictReader(io.StringIO(response.text.lstrip('\ufeff'))))


@pytest.mark.parametrize('q,expected', [(' aLpHa ', {'Alpha-Target'}), ('PEER-EXPORT', {'peer-order'}),
                                     ('PRO-SHARED', {'pro-order'}), ('needle-missing', set())])
def test_keyword_export_matches_list_order_email_and_plan_contains(surface,q,expected):
    order('Alpha-Target')
    order('peer-order', email=PEER)
    order('pro-order', tier='pro-shared-1d')
    order('unrelated')
    listing = surface.get('/admin/orders/data', params={'q':q})
    assert listing.status_code == 200
    assert {r['order_id'] for r in listing.json()['orders']} == expected
    exported = rows(surface.get(EXPORT, params={'q':q}))
    assert {r['order_id'] for r in exported} == expected
    event = next(e for e in audit.recent() if e['action']=='orders.export')
    assert event['ok'] and event['detail']['source']=='admin'
    assert int(event['detail']['count']) == len(expected)


def test_keyword_casefold_is_not_limited_to_ascii(surface):
    order('Straße-Target')
    order('unrelated')
    listing = surface.get('/admin/orders/data',params={'q':'STRASSE'})
    assert listing.status_code == 200
    assert [r['order_id'] for r in listing.json()['orders']] == ['Straße-Target']
    assert [r['order_id'] for r in rows(surface.get(EXPORT,params={'q':'STRASSE'}))] == ['Straße-Target']


@pytest.mark.parametrize('exclude', ['none','q','status','order_id','since','until','email'])
def test_keyword_intersects_every_existing_filter(surface,exclude):
    order('needle-match')
    order('needle-other-status',status='pending')
    order('needle-peer',email=PEER)
    order('needle-earlier',at=NOW-1)
    order('needle-later',at=NOW+1)
    filters = {'q':'needle','status':'paid','order_id':'needle-match','since':NOW,'until':NOW+1,'email':OWNER}
    changes = {'q':'not-present','status':'pending','order_id':'missing','since':NOW+1,'until':NOW,'email':PEER}
    if exclude != 'none':
        filters[exclude] = changes[exclude]
    assert [r['order_id'] for r in rows(surface.get(EXPORT,params=filters))] == (['needle-match'] if exclude=='none' else [])


def test_export_is_all_matches_not_the_first_list_page(surface):
    for i in range(205):
        order(f'bulk-{i:03}')
    order('other-unmatched')
    listing = surface.get('/admin/orders/data', params={'q':'bulk-'})
    assert listing.status_code == 200 and len(listing.json()['orders']) == 200
    exported = rows(surface.get(EXPORT,params={'q':'bulk-'}))
    assert {r['order_id'] for r in exported} == {f'bulk-{i:03}' for i in range(205)}
    event = next(e for e in audit.recent() if e['action']=='orders.export')
    assert int(event['detail']['count']) == 205


def test_owner_keyword_query_cannot_become_admin_export(surface):
    order('needle-owner')
    order('unrelated-owner')
    order('needle-peer',email=PEER)
    surface.cookies.delete('admin_auth')
    surface.cookies.set(configs.user_session_cookie,user._issue_session(OWNER,pw_version=1,sid='export-device'))
    assert surface.get(EXPORT,params={'q':'needle'}).status_code == 401
    response = surface.get('/api/orders',params={'q':'needle','email':PEER})
    assert response.status_code == 200
    assert [r['order_id'] for r in response.json()['records']] == ['needle-owner']
    assert [r['order_id'] for r in rows(surface.get('/wallet/export.csv',params={'q':'needle','email':PEER}))] == ['needle-owner']


def test_no_keyword_keeps_formula_escaping_and_audited_empty_result(surface):
    order('  =SUM(1,2)')
    assert rows(surface.get(EXPORT))[0]['order_id'] == "'  =SUM(1,2)"
    assert rows(surface.get(EXPORT,params={'order_id':'missing'})) == []
    event = next(e for e in audit.recent() if e['action']=='orders.export')
    assert event['ok'] and int(event['detail']['count']) == 0
    surface.cookies.clear()
    assert surface.get(EXPORT).status_code == 401


@pytest.mark.parametrize('fault', ['orders','audit'])
def test_keyword_export_failure_never_downloads_an_empty_success(surface,monkeypatch,fault):
    order('needle')
    if fault=='orders':
        real=store._connect
        def connect():
            conn=real()
            conn.set_authorizer(lambda action,table,*rest: sqlite3.SQLITE_DENY
                if action==sqlite3.SQLITE_READ and table=='orders' else sqlite3.SQLITE_OK)
            return conn
        monkeypatch.setattr(store,'_connect',connect)
    else:
        assert audit.record('fixture')
        with sqlite3.connect(configs.audit_db_path) as conn:
            conn.execute("CREATE TRIGGER fail_export BEFORE INSERT ON audit_events BEGIN SELECT RAISE(ABORT,'synthetic'); END")
    response=surface.get(EXPORT,params={'q':'needle'})
    assert response.status_code == 503
    assert 'attachment' not in response.headers.get('content-disposition','')
    assert 'text/csv' not in response.headers.get('content-type','')


NODE = r'''
const fs=require('fs'),vm=require('vm');
const input=JSON.parse(fs.readFileSync(0,'utf8')), nodes={};
for (const match of input.html.matchAll(/<(a|button|input|select)\b([^>]*\bid="([^"]+)"[^>]*)>/g)) {
  const attrs={}; for (const m of match[2].matchAll(/([\w-]+)="([^"]*)"/g)) attrs[m[1]]=m[2];
  nodes[match[3]]={...attrs,tagName:match[1].toUpperCase(),value:'',hidden:false,textContent:'',innerHTML:'',
    addEventListener(){},querySelectorAll(){return []},setAttribute(k,v){this[k]=v},getAttribute(k){return this[k]}};
}
const document={getElementById(id){return nodes[id] ||= {value:'',innerHTML:'',textContent:'',addEventListener(){},querySelectorAll(){return []}}}};
let fail=false;
const context=vm.createContext({document,URLSearchParams,console,fetch:async()=>({ok:!fail,status:fail?503:200,
 json:async()=>fail?{detail:'synthetic unavailable'}:{orders:[],total:0}})});
(async()=>{
 vm.runInContext(input.script,context); await vm.runInContext('loadOrders()',context);
 const initial=nodes.exportOrders.href;
 nodes.statusFilter.value='paid'; nodes.keyword.value='  Pro & a+b?  ';
 await vm.runInContext('loadOrders()',context);
 const applied=nodes.exportOrders.href;
 nodes.statusFilter.value='pending'; nodes.keyword.value='not applied';
 const draft=nodes.exportOrders.href;
 fail=true; await vm.runInContext('loadOrders()',context);
 const failed=nodes.exportOrders.href;
 process.stdout.write(JSON.stringify({initial,applied,draft,failed}));
})().catch(e=>{console.error(e);process.exit(1)});
'''


@pytest.mark.parametrize('prefix', ['', 'ops-test'])
def test_orders_page_export_link_uses_applied_filters_and_prefix(surface,monkeypatch,prefix):
    monkeypatch.setattr(admin,'api_prefix',prefix)
    response=surface.get('/admin/orders')
    assert response.status_code==200
    anchor=re.search(r'<a\b[^>]*\bid="exportOrders"[^>]*>(.*?)</a>',response.text,re.S)
    assert anchor and '导出' in anchor.group(1), '订单工具栏需要可用的导出链接 exportOrders'
    assert not re.search(r'仅(?:导出)?(?:当前)?(?:可见|本页)行',anchor.group(0))
    script=next(s for s in re.findall(r'<script[^>]*>(.*?)</script>',response.text,re.S) if 'basePath' in s)
    node=shutil.which('node')
    assert node, 'Node required for rendered script proof'
    run=subprocess.run([node,'-e',NODE],input=json.dumps({'script':script,'html':response.text}),text=True,capture_output=True,timeout=15)
    assert run.returncode==0,run.stderr
    result=json.loads(run.stdout)
    target=('/'+prefix if prefix else '')+EXPORT
    for key in ('initial','applied','draft','failed'):
        assert urlsplit(result[key]).path==target
    assert parse_qs(urlsplit(result['initial']).query)=={}
    assert parse_qs(urlsplit(result['applied']).query)=={'status':['paid'],'q':['Pro & a+b?']}
    assert result['draft']==result['applied'], '未应用的输入不应改变当前列表的导出范围'
    assert result['failed']==result['applied'], '加载失败不能把导出范围切换为未成功应用的条件'
