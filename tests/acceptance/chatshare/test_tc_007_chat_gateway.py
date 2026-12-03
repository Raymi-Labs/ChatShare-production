"""TC-007: real gateway app, middleware and credential routing over ASGI.

Every case imports ENABLE_GATEWAY=true in an isolated interpreter, with real
SQLite seats and chat sessions. Only remote verification, frontend fetching and
HTTP transport are substituted. Seed resolution, authorization, admission and
the complete production app/middleware remain real. This is HTTP evidence only;
WS, browser behavior, trial-host entry and live upstream remain separate.
"""
from pathlib import Path
import os
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]

HARNESS = r'''
import asyncio
import base64
import importlib
import json
import sys
import time

import httpx

clock = [1800000000]
time.time = lambda: clock[0]

import app
from gateway import backend, chatgpt, frontend_sync, identity
from utils import chat_sessions, configs, entitlement_store, globals, store

rp = importlib.import_module('gateway.reverseProxy')
auth = importlib.import_module('chatgpt.authorization')
EMAIL, SEED, SID = 'gateway-owner@example.test', 'gateway-permanent-seed', 'website-device-one'
HOSTS = {'plus': 'plus.chatshare.test', 'pro': 'pro.chatshare.test'}
ORIGINS = {tier: 'https://' + host for tier, host in HOSTS.items()}
COOKIE = '__Host-chatshare-session'
TOKENS = {'plus': 'sess-' + 'p' * 40, 'pro': 'sess-' + 'r' * 40}
PRIVATE = ['private-plus-workspace', 'private-pro-workspace',
           'private-plus-user', 'private-pro-user', 'upstream-owner@example.test',
           'upstream-session-secret', 'upstream-refresh-secret', SEED]
calls, frontend_calls = [], []

def jwt(tier):
    def part(value):
        return base64.urlsafe_b64encode(json.dumps(value).encode()).rstrip(b'=').decode()
    return part({'alg':'HS256','typ':'JWT'}) + '.' + part({
        'sub': 'private-' + tier + '-user', 'exp': 2000000000,
        'https://api.openai.com/auth': {
            'chatgpt_plan_type': tier, 'chatgpt_account_id': 'private-' + tier + '-workspace',
            'chatgpt_user_id': 'private-' + tier + '-user'},
        'https://api.openai.com/profile': {'email': 'upstream-owner@example.test', 'name':'Private Owner'},
    }) + '.synthetic-signature'

ACCESS = {tier: jwt(tier) for tier in HOSTS}
PRIVATE += list(TOKENS.values()) + list(ACCESS.values())

configs.max_shared_seeds_per_account = 3
store.init_db()
store.create_user_with_trial(EMAIL, password_hash='synthetic', seed=SEED,
                             status='active', trial_tier='plus', trial_total=3)
store.create_user_session(SID, EMAIL, now=clock[0], expires_at=clock[0] + 3600)
store.create_user_session('website-device-two', EMAIL, now=clock[0], expires_at=clock[0] + 3600)
for tier, token in TOKENS.items():
    store.upsert_account(token, plan_type=tier, status='healthy')
    store.set_memory_policy(token, {'status':'ok','reason':'ok','settings':{
        'sunshine':False,'moonshine':False}}, clock[0])
    store.create_order('paid-' + tier, EMAIL, tier + '-shared-1m', '100')
    assert store.activate_order('paid-' + tier, clock[0] + 1800)

globals.token_list = list(TOKENS.values())
globals.error_token_list = []
globals.seed_map = {}
globals.conversation_map = {}
entitlements = {row['tier']: row for row in entitlement_store.sync_user_entitlements(EMAIL, now=clock[0])['entitlements']}
for tier in HOSTS:
    entitlements[tier] = entitlement_store.activate_entitlement(EMAIL, entitlements[tier]['entitlement_id'], now=clock[0])
    assert entitlements[tier]['status'] == 'active'

def chat_session(tier, sid=SID):
    nonce = 'synthetic-browser-flow-nonce-0000000001'
    code = chat_sessions.issue_exchange(sid, entitlements[tier]['entitlement_id'], HOSTS[tier], nonce, now=clock[0])
    secret = chat_sessions.consume_exchange(code, HOSTS[tier], nonce, now=clock[0])
    assert secret
    return secret

sessions = {tier: chat_session(tier) for tier in HOSTS}

def tier_for(token):
    return next(tier for tier, credential in TOKENS.items() if token == credential)

async def verify(token):
    tier = tier_for(token)
    await asyncio.sleep(0)  # Force interleaving between two host requests.
    return ACCESS[tier]

def context(token, access):
    tier = tier_for(token)
    session = identity.build_session(ACCESS[tier], anonymize=False)
    session.update(accessToken=ACCESS[tier], sessionToken='upstream-session-secret',
                   refreshToken='upstream-refresh-secret')
    bootstrap = {'authStatus':'logged_in','session':session,'user':session['user']}
    html = ('<!doctype html><html><head><script type="application/json" id="client-bootstrap">'
            + json.dumps(bootstrap) + '</script></head><body><h1>Chat ' + tier + '</h1></body></html>')
    return {'html':html,'session':session,'cookies':{},'revision':'synthetic-' + tier}

async def frontend(token, access, fp, **kwargs):
    frontend_calls.append(token)
    await asyncio.sleep(0)
    return context(token, access)['html']

async def refresh(token, access, fp, **kwargs):
    return context(token, access)

class Response:
    status_code = 200
    cookies = {}
    headers = {'content-type':'application/json'}
    def __init__(self, tier):
        self.body = json.dumps({'ok':True,'marker':'upstream-' + tier}).encode()
    def json(self):
        return json.loads(self.body)
    async def acontent(self):
        return self.body
    async def atext(self):
        return self.body.decode()

class Client:
    def __init__(self, *args, **kwargs):
        pass
    async def request(self, method, url, **kwargs):
        assert str(url).startswith('http://tc007-upstream.local/'), str(url)
        authorization = kwargs.get('headers', {}).get('authorization')
        tier = next((key for key, value in ACCESS.items() if authorization == 'Bearer ' + value), None)
        calls.append({'method':method,'path':httpx.URL(url).path,'tier':tier,
                      'authorization':authorization})
        assert tier is not None, 'Missing selected account credential at actual transport'
        await asyncio.sleep(0)
        return Response(tier)
    async def close(self):
        pass
    async def discard(self):
        pass

# Only external adapters are replaced. Request identity and authorization are
# intentionally untouched, including middleware newly registered by app.
frontend_sync.get_frontend_template = frontend
frontend_sync.get_cached_frontend = context
frontend_sync.refresh_cached_frontend = refresh
chatgpt.get_frontend_template = frontend
chatgpt.get_cached_frontend = context
rp.refresh_cached_frontend = refresh
for module in (rp, backend, chatgpt, auth):
    module.verify_token = verify
    if hasattr(module, 'get_fp'):
        module.get_fp = lambda token: {}
for name in ('utils.Client', 'gateway.reverseProxy', 'gateway.backend', 'gateway.f_conversation_gateway'):
    module = importlib.import_module(name)
    module.Client = Client

async def request(client, tier='plus', path='/backend-api/settings/user', *,
                  secret=None, method='GET', origin=None, extra=None, legacy=False,
                  omit_cookie=False):
    headers = dict(extra or {})
    if not omit_cookie:
        headers['cookie'] = ('token=' + SEED if legacy else COOKIE + '=' + (secret or sessions[tier]))
    if origin is not None:
        headers['origin'] = origin
    return await client.request(method, ORIGINS[tier] + path, headers=headers,
                                json={'theme':'dark'} if method == 'PATCH' else None)

def denied(response, before):
    assert response.status_code in (401,403), (response.status_code, response.text[:200])
    assert len(calls) == before, 'Rejected request reached upstream'

def no_private(response):
    content = response.text + '\n' + '\n'.join(response.headers.get_list('set-cookie'))
    assert all(value not in content for value in PRIVATE), 'Private upstream identity/credential escaped'

async def run(case):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app, raise_app_exceptions=False),
                                 follow_redirects=False) as client:
        if case == 'dual_route':
            for tier in HOSTS:
                result = await request(client, tier)
                assert result.status_code == 200, (tier,result.status_code,result.text)
                assert result.json()['marker'] == 'upstream-' + tier
            assert [call['tier'] for call in calls] == ['plus','pro']
        elif case == 'concurrent':
            tiers = ['plus','pro'] * 6
            results = await asyncio.gather(*(request(client,tier) for tier in tiers))
            assert [response.status_code for response in results] == [200] * len(tiers)
            assert [response.json()['marker'] for response in results] == ['upstream-' + tier for tier in tiers]
            assert sorted(call['tier'] for call in calls) == sorted(tiers)
            # Explicit contexts may coexist; they must not overwrite the single
            # legacy identity with whichever tier ran most recently.
            assert not globals.seed_map.get(SEED, {}).get('token')
        elif case.startswith('html_'):
            tier = case.split('_')[1]
            result = await request(client,tier,path='/')
            assert result.status_code == 200, (result.status_code,result.headers.get('location'),result.text[:200])
            assert 'Chat ' + tier in result.text
            no_private(result)
            assert frontend_calls == [TOKENS[tier]]
        elif case.startswith('bootstrap_'):
            tier = case.split('_')[1]
            result = await request(client,tier,path='/api/auth/session')
            assert result.status_code == 200, (result.status_code,result.text)
            assert result.json().get('account',{}).get('planType') == tier
            no_private(result)
        elif case in ('missing_cookie','wrong_host','legacy_seed'):
            if case == 'legacy_seed':
                store.upsert_user(SEED,current_account=TOKENS['plus'],plan_type='plus',status='active')
                globals.seed_map[SEED] = {'token':TOKENS['plus'],'conversations':[],'plan_type':'plus','status':'active'}
            result = await request(client,secret=sessions['pro'] if case=='wrong_host' else None,
                                   omit_cookie=case=='missing_cookie',legacy=case=='legacy_seed')
            denied(result,0)
        elif case == 'revoked_device':
            other = chat_session('plus', 'website-device-two')
            store.revoke_user_session(SID,email=EMAIL,now=clock[0])
            for tier in HOSTS:
                denied(await request(client,tier),0)
            result = await request(client,secret=other)
            assert result.status_code == 200 and result.json()['marker']=='upstream-plus'
        elif case == 'expired_tier':
            with store._connect() as conn:
                conn.execute('UPDATE orders SET expires_at=? WHERE order_id=?',(clock[0],'paid-plus'))
            denied(await request(client),0)
            result = await request(client,'pro')
            assert result.status_code==200 and result.json()['marker']=='upstream-pro'
        elif case.startswith('origin_'):
            kind = case.split('_',1)[1]
            control = await request(client)
            assert control.status_code == 200, 'Origin check requires a working authenticated control'
            calls.clear()
            origins = {'missing':None,'sibling':ORIGINS['pro'],'attacker':'https://attacker.test',
                       'suffix':ORIGINS['plus']+'.attacker.test','port':ORIGINS['plus']+':8443',
                       'valid':ORIGINS['plus']}
            result = await request(client,method='PATCH',origin=origins[kind])
            if kind == 'valid':
                assert result.status_code == 200, (result.status_code,result.text)
                assert len(calls)==1 and calls[0]['tier']=='plus' and calls[0]['method']=='PATCH'
            else:
                denied(result,0)
        elif case == 'forwarded_host':
            result=await request(client,extra={'x-forwarded-host':HOSTS['pro'],
                                               'forwarded':'host='+HOSTS['pro']+';proto=https'})
            assert result.status_code==200 and result.json()['marker']=='upstream-plus'
            assert [call['tier'] for call in calls]==['plus']
        elif case == 'forged_host':
            result=await request(client,extra={'host':HOSTS['plus']+'.attacker.test',
                                               'x-forwarded-host':HOSTS['plus']})
            denied(result,0)
        elif case == 'cookie_priority':
            result=await request(client,extra={'authorization':'Bearer '+ACCESS['pro']})
            assert result.status_code==200 and result.json()['marker']=='upstream-plus'
            assert [call['tier'] for call in calls]==['plus']
        else:
            raise AssertionError(case)
    print(json.dumps({'case':case,'result':'passed','upstream_count':len(calls)}),flush=True)

asyncio.run(run(sys.argv[1]))
'''


@pytest.mark.parametrize('case', [
    'dual_route', 'concurrent', 'html_plus', 'html_pro', 'bootstrap_plus', 'bootstrap_pro',
    'missing_cookie', 'wrong_host', 'legacy_seed', 'revoked_device', 'expired_tier',
    'origin_missing', 'origin_sibling', 'origin_attacker', 'origin_suffix', 'origin_port', 'origin_valid',
    'forwarded_host', 'forged_host', 'cookie_priority',
])
def test_tc_007_full_gateway_chat_host_authorization(tmp_path, case):
    (tmp_path / 'templates').symlink_to(ROOT / 'templates', target_is_directory=True)
    (tmp_path / 'static').symlink_to(ROOT / 'static', target_is_directory=True)
    (tmp_path / 'version.txt').write_text('1.8.8-test\n')
    result = subprocess.run([sys.executable, '-c', HARNESS, case], cwd=tmp_path,
                            env={**os.environ, 'PYTHONPATH':str(ROOT), 'PYTHON_DOTENV_DISABLED':'1',
                                 'FLEET_DB_PATH':str(tmp_path / 'fleet.db'),
                                 'SESSION_DB_PATH':str(tmp_path / 'sessions.db'),
                                 'ENABLE_GATEWAY':'true', 'CHAT_WEBSITE_ORIGIN':'https://chatshare.test',
                                 'CHAT_PLUS_ORIGIN':'https://plus.chatshare.test',
                                 'CHAT_PRO_ORIGIN':'https://pro.chatshare.test',
                                 'CHATGPT_BASE_URL':'http://tc007-upstream.local',
                                 'ENABLE_ANTIBAN':'false','ENABLE_LIMIT':'false','NO_SENTINEL':'false'},
                            capture_output=True,text=True,timeout=30)
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-5000:]
    assert '"result": "passed"' in result.stdout
