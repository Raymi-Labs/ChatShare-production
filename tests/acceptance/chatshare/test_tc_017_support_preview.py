"""REQ026/TC017: owner-only support context, explicitly previewed before copy.

Real ASGI routes, device-session authentication and SQLite writers. Synthetic
private values prove exclusions. DOM affordances do not prove clipboard behavior;
clipboard permission/success/error interactions require the browser acceptance.
"""
from html.parser import HTMLParser
from pathlib import Path
import sqlite3
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jinja2 import FileSystemLoader

import app
from gateway import saas, user  # registers the real website/public routes
from utils import (configs, entitlement_store, experience_tasks as tasks, store,
                   trials, usage_details)
from test_memory_fixture_support import prepared_memory_off

NOW = 1_800_000_000
OWNER = 'support-owner@example.test'
PEER = 'support-peer@example.test'
TOKEN = 'sess-PRIVATE_SUPPORT_UPSTREAM_TOKEN'
PATH = '/api/user/support-context'
RAW_ERROR = '<script>PRIVATE_SUPPORT_RAW_ERROR</script>'


def cookie(email=OWNER):
    return {'cookie': configs.user_session_cookie+'='+user._issue_session(email,pw_version=1,sid=email+'-device')}


@pytest.fixture
def surface(db,monkeypatch):
    monkeypatch.setattr(time,'time',lambda:NOW)
    monkeypatch.setattr(templates := app.templates.env,'loader',FileSystemLoader(str(Path(__file__).resolve().parents[3]/'templates')))
    templates.cache.clear()
    for email,seed in ((OWNER,'PRIVATE_SUPPORT_OWNER_SEED'),(PEER,'PRIVATE_SUPPORT_PEER_SEED')):
        store.create_user_with_trial(email,password_hash='PRIVATE_SUPPORT_PASSWORD',seed=seed,status='active',trial_tier='plus',trial_total=3)
        assert store.create_user_session(email+'-device',email,now=NOW,expires_at=NOW+86400)
        store.upsert_user(seed,plan_type='plus',status='trial',current_account=TOKEN)
    store.upsert_account(TOKEN,plan_type='plus',status='healthy',real_email='PRIVATE_UPSTREAM_EMAIL',
                         refresh_info='{"credential_set":{"refresh_token":"PRIVATE_SUPPORT_RT"}}')
    prepared_memory_off(TOKEN,now=NOW)
    # The global test harness disables the gateway, installing a greedy 404
    # before explicitly imported website routes. Reuse their real registered
    # route objects without that harness-only catch-all; never invent/mount
    # a missing support endpoint in the test.
    api=FastAPI()
    api.router.routes.extend(route for route in app.app.routes
                            if '{path:path}' not in getattr(route,'path',''))
    return TestClient(api,raise_server_exceptions=False)


def require_route(surface):
    assert any(getattr(route,'path','')==PATH for route in surface.app.routes), 'Missing support context public route'


def history(email=OWNER,prefix='owner'):
    auth=store.get_user_auth(email)
    reservation=trials.reserve(auth['seed'])
    assert reservation
    rid=prefix+'-trial-recent'
    tasks.attach_attempt(rid,email=email,seed=auth['seed'],account_id=store.get_account(TOKEN)['account_id'],
                         reservation_id=reservation,kind='research',now=NOW)
    lease=tasks.acquire_lease(rid,owner='support-proof',now=NOW)
    assert tasks.record_submission(rid,lease,now=NOW)
    assert tasks.observe(rid,lease,status='completed',result_body='PRIVATE_SUPPORT_CHAT_BODY',
                         conversation_id='PRIVATE_SUPPORT_CONVERSATION',now=NOW)
    # A retained failed task can contain a raw internal cause; expose public
    # failed only, never this body/cause or its upstream identity.
    assert tasks.fail(rid,lease,reason=RAW_ERROR,execution_ended=True,now=NOW)
    for i in range(7):
        oid=f'{prefix}-order-{i}'
        store.create_order(oid,email,'plus-shared-1d','2')
        assert store.activate_order(oid,NOW-86400)
        with store._connect() as conn:
            conn.execute('UPDATE orders SET created_at=? WHERE order_id=?',(NOW-20+i,oid))
    eid=next(x['entitlement_id'] for x in entitlement_store.sync_user_entitlements(email,now=NOW)['entitlements'] if x['tier']=='plus')
    for i in range(7):
        rid=usage_details.start(user_id=auth['user_id'],entitlement_id=eid,request_id=f'{prefix}-request-{i}',
                                generation_kind='chat',now=NOW-10+i)
        assert usage_details.finish(rid,outcome='success',now=NOW-10+i)
    return auth['user_id']


def context(surface,**params):
    require_route(surface)
    response=surface.get(PATH,headers=cookie(),params=params)
    assert response.status_code==200,response.text
    assert 'no-store' in response.headers.get('cache-control','')
    assert 'application/json' in response.headers.get('content-type','')
    return response.json()


def test_expired_owner_gets_only_latest_five_orders_and_requests(surface):
    uid=history()
    history(PEER,'foreign')
    assert all(x['status']!='active' for x in entitlement_store.list_user_entitlements(OWNER,NOW)['entitlements'])
    value=context(surface,email=PEER,user_id=store.get_user_auth(PEER)['user_id'],limit='100')
    assert set(value)=={'user_id','generated_at','orders','requests'}
    assert value['user_id']==uid and value['generated_at']==NOW
    assert [x['order_id'] for x in value['orders']]==[f'owner-order-{i}' for i in range(6,1,-1)]
    assert [x['request_id'] for x in value['requests']]==['owner-trial-recent','owner-request-6','owner-request-5','owner-request-4','owner-request-3']
    for row in value['orders']:
        assert set(row)=={'order_id','created_at','status'}
        assert isinstance(row['created_at'],int) and row['status'] in ('pending','paid','failed','expired','refunding','refunded')
    for row in value['requests']:
        assert set(row)=={'request_id','occurred_at','outcome'}
        assert isinstance(row['occurred_at'],int) and row['outcome'] in ('processing','success','failed','cancelled')
    assert value['requests'][0]['outcome']=='failed'
    text=str(value)
    for private in ('foreign',OWNER,PEER,'PRIVATE_SUPPORT','PRIVATE_UPSTREAM',TOKEN,'<script>'):
        assert private not in text


def test_empty_new_user_has_truthful_empty_lists_not_fabricated_support_records(surface):
    value=context(surface)
    assert value=={'user_id':store.get_user_auth(OWNER)['user_id'],'generated_at':NOW,'orders':[],'requests':[]}


def test_unsafe_html_identifiers_and_raw_status_text_never_enter_support_context(surface):
    history()
    with store._connect() as conn:
        conn.execute('UPDATE orders SET status=? WHERE order_id=?',(RAW_ERROR,'owner-order-6'))
        conn.execute('UPDATE usage_details SET outcome=? WHERE request_id=?',(RAW_ERROR,'owner-request-6'))
        conn.execute('UPDATE orders SET order_id=? WHERE order_id=?',('<img src=x onerror=PRIVATE_HTML_ID>','owner-order-5'))
        conn.execute('UPDATE usage_details SET request_id=? WHERE request_id=?',('<svg onload=PRIVATE_HTML_ID>','owner-request-5'))
    value=context(surface)
    assert len(value['orders'])<=5 and len(value['requests'])<=5
    for marker in ('PRIVATE_HTML_ID','PRIVATE_SUPPORT_RAW_ERROR','<img','<svg','<script>'):
        assert marker not in str(value)
    for row in value['orders']:
        assert row['status'] in ('pending','paid','failed','expired','refunding','refunded','unknown')
    for row in value['requests']:
        assert row['outcome'] in ('processing','success','failed','cancelled','unknown')


@pytest.mark.parametrize('identity',['anonymous','revoked'])
def test_support_context_requires_live_website_login(surface,identity):
    require_route(surface)
    headers={'cookie':''}
    if identity=='revoked':
        headers=cookie()
        store.revoke_user_session(OWNER+'-device',email=OWNER,now=NOW)
    response=surface.get(PATH,headers=headers)
    assert response.status_code in (401,403),response.text
    assert 'PRIVATE_SUPPORT' not in response.text


@pytest.mark.parametrize('table',['orders','usage_details','experience_tasks'])
def test_support_storage_failure_is_503_not_empty_success(surface,monkeypatch,table):
    history()
    require_route(surface)
    real=store._connect
    denied=[]
    def connect():
        conn=real()
        def authorize(action,name,*rest):
            if action==sqlite3.SQLITE_READ and name==table:
                denied.append(name)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        conn.set_authorizer(authorize)
        return conn
    monkeypatch.setattr(store,'_connect',connect)
    response=surface.get(PATH,headers=cookie())
    assert denied,'Fault must reach a real support-data read'
    assert response.status_code==503,response.text
    assert 'PRIVATE_SUPPORT' not in response.text
    assert '"orders":[]' not in response.text and '"requests":[]' not in response.text


class Elements(HTMLParser):
    def __init__(self,text):
        super().__init__();self.ids={};self.links=[];self.feed(text)
    def handle_starttag(self,tag,attrs):
        values=dict(attrs)
        if values.get('id'):self.ids[values['id']]=(tag,values)
        if tag=='a':self.links.append(values.get('href',''))


def test_help_remains_public_with_existing_policy_and_no_private_history(surface):
    history()
    response=surface.get('/help',headers={'cookie':''})
    assert response.status_code==200
    assert '帮助与客服' in response.text and '一小时 Plus' in response.text
    assert '不按消息次数扣减' in response.text and '保留原剩余次数' in response.text
    assert OWNER not in response.text and 'owner-order-' not in response.text and 'PRIVATE_SUPPORT' not in response.text


def test_signed_in_help_has_explicit_generate_preview_then_disabled_copy(surface):
    response=surface.get('/help',headers=cookie())
    assert response.status_code==200
    dom=Elements(response.text)
    for id_ in ('support-generate','support-copy'):
        assert id_ in dom.ids,'Missing support action: '+id_
        tag,attrs=dom.ids[id_]
        assert tag=='button' and attrs.get('type')=='button'
    assert 'disabled' in dom.ids['support-copy'][1]
    assert 'support-preview' in dom.ids
    tag,attrs=dom.ids['support-preview']
    assert tag in ('pre','output','textarea','section','div')
    assert attrs.get('aria-label') or attrs.get('aria-labelledby'),'Preview must have an accessible name'
    assert 'support-feedback' in dom.ids
    assert dom.ids['support-feedback'][1].get('role') in ('status','alert') or dom.ids['support-feedback'][1].get('aria-live')
    assert 'PRIVATE_SUPPORT' not in response.text


def test_anonymous_help_explains_login_before_support_generation(surface):
    response=surface.get('/help',headers={'cookie':''})
    assert response.status_code==200
    dom=Elements(response.text)
    assert any(link.startswith('/signin') for link in dom.links)
    assert '登录后' in response.text and ('排查' in response.text or '诊断' in response.text)
    if 'support-copy' in dom.ids:
        assert 'disabled' in dom.ids['support-copy'][1]
