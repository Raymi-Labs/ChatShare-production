"""TC-007: paid Chat bootstrap assets use anonymous static upstream requests.

Real website sid -> four-hop exchange -> Pro cookie, SQLite entitlement/Seat
and middleware are exercised in an isolated process. Only the HTTP Client
transport is replaced. This regression does not weaken backend authorization.
"""
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]

HARNESS = r'''
import asyncio
import importlib
import json
import sys
import time
from urllib.parse import urlsplit
import httpx

NOW=1800000000
time.time=lambda: NOW
import app
from gateway import user
from utils import configs, entitlement_store, globals, store

EMAIL='static-owner@example.test'
SEED='synthetic-permanent-static-seed'
TOKEN='sess-synthetic-private-static-account'
SID='synthetic-static-device'
WEBSITE='https://chatshare.test'
PRO='https://pro.chatshare.test'
CONNECTOR='https://connector-static.pro.chatshare.test'
case=sys.argv[1]
configs.max_shared_seeds_per_account = 3
store.init_db()
store.create_user_with_trial(EMAIL,password_hash='synthetic',seed=SEED,status='active',
                             trial_tier='plus',trial_total=3)
assert store.create_user_session(SID,EMAIL,now=NOW,expires_at=NOW+3600)
store.upsert_account(TOKEN,plan_type='pro',status='healthy')
assert store.set_memory_policy(TOKEN,{'status':'ok','reason':'ok','settings':{
    'sunshine':False,'moonshine':False}},NOW)
store.create_order('static-paid',EMAIL,'pro-shared-1m','100')
assert store.activate_order('static-paid',NOW+1800)
globals.token_list=[TOKEN]
globals.error_token_list=[]
globals.seed_map={}
items=entitlement_store.sync_user_entitlements(EMAIL,NOW)['entitlements']
eid=items[0]['entitlement_id']
assert entitlement_store.activate_entitlement(EMAIL,eid,NOW)['status']=='active'

rp=importlib.import_module('gateway.reverseProxy')
calls=[]
JS=b'window.__chatStaticProbe=1;'
CSS=b'.chat-static-probe{display:block}'
class Reply:
    status_code=200
    cookies={}
    def __init__(self,url):
        self.body=CSS if urlsplit(url).path.endswith('.css') else JS
        self.headers={'content-type':'text/css' if self.body==CSS else 'application/javascript',
                      'cache-control':'public, max-age=3600'}
    async def atext(self): return self.body.decode()
    async def acontent(self): return self.body
class Client:
    def __init__(self,*args,**kwargs): pass
    async def request(self,method,url,**kwargs):
        calls.append({'method':method,'url':url,'headers':kwargs.get('headers',{}),
                      'cookies':kwargs.get('cookies',{}),'params':kwargs.get('params',{})})
        assert urlsplit(url).hostname in ('cdn.oaistatic.com','web-sandbox.oaiusercontent.com'), 'Unexpected upstream'
        return Reply(url)
    async def close(self): pass
    async def discard(self): pass
rp.Client=Client

async def enter(client):
    client.cookies.set(configs.user_session_cookie,user._issue_session(EMAIL,sid=SID),
                       domain='chatshare.test',path='/')
    target=WEBSITE+'/chat/enter/'+eid
    for origin,path in ((PRO,'/chat/start'),(WEBSITE,'/chat/authorize'),
                        (PRO,'/chat/consume'),(PRO,'/')):
        response=await client.get(target)
        assert response.status_code==303,(response.status_code,response.text[:100])
        target=response.headers['location']
        parsed=urlsplit(target)
        assert parsed.scheme+'://'+parsed.netloc==origin and parsed.path==path
    assert any(cookie.name=='__Host-chatshare-session' and cookie.domain=='pro.chatshare.test'
               for cookie in client.cookies.jar)
    assert not calls, 'Exchange must not spend a Chat request'

async def run():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app),follow_redirects=False) as client:
        if case.startswith('paid_'):
            await enter(client)
            path={'paid_js':'/cdn/assets/static-probe.js',
                  'paid_css':'/cdn/assets/static-probe.css',
                  'paid_assets':'/assets/static-probe.js'}[case]
            response=await client.get(PRO+path,headers={'authorization':'Bearer synthetic-browser-local-token'})
            assert response.status_code==200, (response.status_code,response.text[:200])
            assert response.content==(CSS if case=='paid_css' else JS)
            assert len(calls)==1 and calls[0]['url']=='https://cdn.oaistatic.com'+path.removeprefix('/cdn')
            expected_type='text/css' if case=='paid_css' else 'javascript'
            assert expected_type in response.headers['content-type']
        elif case=='connector':
            response=await client.get(CONNECTOR+'/assets/static-probe.js')
            assert response.status_code==200,(response.status_code,response.text[:200])
            assert response.content==JS
            assert len(calls)==1 and calls[0]['url']=='https://web-sandbox.oaiusercontent.com/assets/static-probe.js'
        else:
            path='/backend-api/settings/user' if case=='backend_unauthorized' else '/backend-api/assets/private-data'
            response=await client.get(PRO+path)
            assert response.status_code==401, 'Backend authentication was bypassed through a static path match'
            assert not calls, 'An unauthenticated backend request reached any upstream'
        for call in calls:
            headers={key.lower():value for key,value in call['headers'].items()}
            assert not call['cookies']
            assert not {'authorization','cookie','chatgpt-account-id','x-user-email'} & set(headers)
            serialized=json.dumps(call)
            for secret in (EMAIL,SEED,TOKEN,SID,'synthetic-browser-local-token'):
                assert secret not in serialized, 'Static request disclosed a private credential'
        assert store.get_trial_grant(EMAIL)['used']==0
    print(json.dumps({'case':case,'result':'passed'}),flush=True)
asyncio.run(run())
'''


@pytest.mark.parametrize('case', [
    'paid_js', 'paid_css', 'paid_assets', 'connector', 'backend_unauthorized', 'backend_assets_substring',
])
def test_tc_007_chat_static_assets(tmp_path, case):
    (tmp_path / 'templates').symlink_to(ROOT / 'templates', target_is_directory=True)
    (tmp_path / 'static').symlink_to(ROOT / 'static', target_is_directory=True)
    (tmp_path / 'version.txt').write_text('1.8.8-test\n')
    result = subprocess.run([sys.executable, '-c', HARNESS, case], cwd=tmp_path,
                            env={**os.environ, 'PYTHONPATH': str(ROOT), 'PYTHON_DOTENV_DISABLED': '1',
                                 'FLEET_DB_PATH': str(tmp_path / 'fleet.db'),
                                 'SESSION_DB_PATH': str(tmp_path / 'sessions.db'),
                                 'ENABLE_GATEWAY': 'true', 'CHAT_WEBSITE_ORIGIN': 'https://chatshare.test',
                                 'CHAT_PLUS_ORIGIN': 'https://plus.chatshare.test',
                                 'CHAT_PRO_ORIGIN': 'https://pro.chatshare.test',
                                 'CHATGPT_BASE_URL': 'http://static-upstream.test',
                                 'ENABLE_ANTIBAN': 'false', 'ENABLE_LIMIT': 'false', 'SCHEDULED_REFRESH': 'false'},
                            text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stdout[-1000:] + result.stderr[-2500:]
    assert '"result": "passed"' in result.stdout
