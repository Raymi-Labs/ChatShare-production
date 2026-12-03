"""TC-007 Dashboard cards select independent formal entitlements and Chat hosts.

Each case runs the real gateway app in an isolated interpreter, authenticates a
real website sid, and uses SQLite orders/entitlements/formal Seats. Only remote
credential verification and upstream HTTP/session transport are substituted.
Configured three-origin behavior is tested; unconfigured legacy is excluded.
No product/style decision or browser-enforcement claim is added here.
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
import re
import sys
import time
from urllib.parse import urljoin, urlsplit
import httpx

NOW=1800000000
time.time=lambda: NOW
import app
from gateway import saas, user
from utils import configs, entitlement_store, globals, seat_store, store

EMAIL='dashboard-owner@example.test'
SEED='synthetic-permanent-dashboard-seed'
SID='dashboard-device'
WEBSITE='https://chatshare.test'
ORIGINS={'plus':'https://plus.chatshare.test','pro':'https://pro.chatshare.test'}
TOKENS={'plus':'sess-'+'p'*40,'pro':'sess-'+'r'*40}
ACCESS={tier:'synthetic-access-'+tier for tier in ORIGINS}
case=sys.argv[1]
# Freeze the intended legacy vehicle size before catalog initialization.
configs.max_shared_seeds_per_account=3
store.init_db()
store.create_user_with_trial(EMAIL,password_hash='synthetic',seed=SEED,
                             status='active',trial_tier='plus',trial_total=3)
assert store.create_user_session(SID,EMAIL,now=NOW,expires_at=NOW+3600)
for tier,token in TOKENS.items():
    store.upsert_account(token,plan_type=tier,status='healthy')
    assert store.set_memory_policy(token,{'status':'ok','reason':'ok','settings':{
        'sunshine':False,'moonshine':False}},NOW)
    store.create_order('paid-'+tier,EMAIL,tier+'-shared-1m','100')
    assert store.activate_order('paid-'+tier,NOW+1800)
globals.token_list=list(TOKENS.values())
globals.error_token_list=[]
globals.seed_map={}
globals.conversation_map={}
entitlements={row['tier']:row for row in entitlement_store.sync_user_entitlements(EMAIL,NOW)['entitlements']}
if case!='unallocated':
    for tier in ORIGINS:
        entitlements[tier]=entitlement_store.activate_entitlement(EMAIL,entitlements[tier]['entitlement_id'],NOW)
        assert entitlements[tier]['status']=='active'

# Reproduce a coexistence fixture: even if the obsolete seed has a binding,
# configured paid cards must use the matching entitlement's host exchange.
if case=='no_secrets':
    store.upsert_user(SEED,current_account=TOKENS['pro'],plan_type='pro',status='active')
    globals.seed_map[SEED]={'token':TOKENS['pro'],'plan_type':'pro','status':'active','conversations':[]}
if case=='fault_isolated':
    store.upsert_account(TOKENS['plus'],status='unhealthy')
if case=='expired_isolated':
    with store._connect() as conn:
        conn.execute("UPDATE orders SET expires_at=? WHERE order_id='paid-plus'",(NOW-1,))
if case=='holding':
    # A real thirty-day paid period is eligible for retention. Merely changing
    # expiry to the past while creation/payment stay at NOW creates no period.
    with store._connect() as conn:
        conn.execute("UPDATE orders SET created_at=?,updated_at=?,verified_paid_at=?,expires_at=? WHERE order_id='paid-plus'",
                     (NOW-30*86400-1,NOW-30*86400-1,NOW-30*86400-1,NOW-1))

rp=importlib.import_module('gateway.reverseProxy')
calls=[]
async def verify(token):
    return ACCESS[next(tier for tier,value in TOKENS.items() if value==token)]
async def no_session(*args,**kwargs): return None
class Reply:
    status_code=200
    cookies={}
    headers={'content-type':'application/json'}
    def __init__(self,tier): self.tier=tier
    async def atext(self): return json.dumps({'marker':'upstream-'+self.tier})
    async def acontent(self): return (await self.atext()).encode()
    def json(self): return {'marker':'upstream-'+self.tier}
class Client:
    def __init__(self,*a,**k): pass
    async def request(self,method,url,**kwargs):
        assert url.startswith('http://dashboard-upstream.test/'), 'Unexpected external endpoint'
        auth=kwargs.get('headers',{}).get('authorization')
        tier=next((tier for tier,value in ACCESS.items() if auth=='Bearer '+value),None)
        assert tier is not None, 'Gateway did not select a real bound account'
        calls.append(tier)
        return Reply(tier)
    async def close(self): pass
    async def discard(self): pass
rp.Client=Client
rp.verify_token=verify
rp.refresh_cached_frontend=no_session
rp.get_fp=lambda token:{}
rp.get_session_cookie=lambda *a:{}


def bindings():
    with store._connect() as conn:
        return {name:conn.execute('SELECT * FROM '+name+' ORDER BY 1').fetchall()
                for name in ('entitlement_seats','user_entitlements','entitlement_orders','users')}

def cards(html):
    return {eid:body for eid,body in re.findall(
        r'<article\b[^>]*data-entitlement-id="([^"]+)"[^>]*>(.*?)</article>',html,re.S)}

def entry(card,eid):
    target='/chat/enter/'+eid
    assert 'href="'+target+'"' in card, 'Healthy formal Seat needs its own entitlement entry: '+target
    return target

async def complete_exchange(client,href,tier):
    url=urljoin(WEBSITE,href)
    for origin,path in ((ORIGINS[tier],'/chat/start'),(WEBSITE,'/chat/authorize'),
                        (ORIGINS[tier],'/chat/consume'),(ORIGINS[tier],'/')):
        response=await client.get(url)
        assert response.status_code==303,(response.status_code,response.text[:150])
        url=response.headers['location']
        parsed=urlsplit(url)
        assert parsed.scheme+'://'+parsed.netloc==origin and parsed.path==path
        assert SEED not in url and all(token not in url for token in TOKENS.values())
    assert not urlsplit(url).query
    response=await client.get(ORIGINS[tier]+'/backend-api/settings/user')
    assert response.status_code==200,(response.status_code,response.text[:150])
    assert response.json()['marker']=='upstream-'+tier

async def run():
    before=bindings()
    trial=store.get_trial_grant(EMAIL)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app),follow_redirects=False) as client:
        client.cookies.set(configs.user_session_cookie,user._issue_session(EMAIL,sid=SID),
                           domain='chatshare.test',path='/')
        if case=='direct_entry_control':
            for tier in ORIGINS:
                await complete_exchange(client,'/chat/enter/'+entitlements[tier]['entitlement_id'],tier)
        else:
            response=await client.get(WEBSITE+'/dashboard')
            assert response.status_code==200,(response.status_code,response.text[:150])
            page=cards(response.text)
            assert set(page)=={row['entitlement_id'] for row in entitlements.values()}
            projection={row['tier']:row for row in saas._user_subscriptions(EMAIL,strict=True)}
            if case=='dual_cards':
                for tier,row in entitlements.items():
                    assert projection[tier]['serviceable'], tier+' formal Seat incorrectly pending'
                    assert '服务正常' in page[row['entitlement_id']]
                    entry(page[row['entitlement_id']],row['entitlement_id'])
            elif case in ('fault_isolated','expired_isolated'):
                assert not projection['plus']['serviceable']
                assert '/chat/enter/' not in page[entitlements['plus']['entitlement_id']]
                assert projection['pro']['serviceable'], 'Plus failure/expiry must not disable Pro'
                entry(page[entitlements['pro']['entitlement_id']],entitlements['pro']['entitlement_id'])
            elif case=='holding':
                with store._connect() as conn:
                    seat=seat_store.get(conn,entitlements['plus']['entitlement_id'])
                    assert seat_store.retained(conn,seat,EMAIL,'plus',NOW), 'Fixture must have a retained formal Seat'
                assert projection['plus']['holding'], 'Formal Plus Seat retention lost to single legacy binding'
                assert projection['plus']['holding_until']
                assert '保留' in page[entitlements['plus']['entitlement_id']]
                assert not projection['pro']['holding'] and projection['pro']['serviceable']
            elif case=='unallocated':
                for tier,row in entitlements.items():
                    assert not projection[tier]['serviceable']
                    assert '已付款待开通' in page[row['entitlement_id']]
                    assert '/chat/enter/' not in page[row['entitlement_id']]
                assert bindings()==before, 'GET allocated a formal Seat'
            elif case=='no_secrets':
                for secret in (SEED,*TOKENS.values(),*ACCESS.values()):
                    assert secret not in response.text, 'Dashboard exposed a permanent/upstream credential'
                assert '?token=' not in response.text
            elif case=='readonly':
                for _ in range(3):
                    assert (await client.get(WEBSITE+'/dashboard')).status_code==200
                assert bindings()==before, 'Dashboard GET changed account or Seat ownership'
                assert not calls
            elif case=='dashboard_four_hops':
                for tier,row in entitlements.items():
                    href=entry(page[row['entitlement_id']],row['entitlement_id'])
                    await complete_exchange(client,href,tier)
            else: raise AssertionError(case)
        if case in ('dashboard_four_hops','direct_entry_control'):
            jar=[cookie for cookie in client.cookies.jar if cookie.name=='__Host-chatshare-session']
            assert {cookie.domain for cookie in jar}=={'plus.chatshare.test','pro.chatshare.test'}
            assert len(jar)==2 and all(not cookie.domain_specified and cookie.secure for cookie in jar)
            assert jar[0].value!=jar[1].value
            assert calls==['plus','pro']
        assert store.get_trial_grant(EMAIL)==trial
        assert store.count_open_trial_reservations(EMAIL)==0
    print(json.dumps({'case':case,'result':'passed'}),flush=True)
asyncio.run(run())
'''


@pytest.mark.parametrize('case', [
    'dual_cards', 'fault_isolated', 'expired_isolated', 'holding', 'unallocated',
    'no_secrets', 'readonly', 'dashboard_four_hops', 'direct_entry_control',
])
def test_tc_007_dashboard_formal_entitlement_entry(tmp_path, case):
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
                                 'CHATGPT_BASE_URL': 'http://dashboard-upstream.test',
                                 'ENABLE_ANTIBAN': 'false', 'ENABLE_LIMIT': 'false', 'SCHEDULED_REFRESH': 'false'},
                            text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stdout[-1000:] + result.stderr[-3500:]
    assert '"result": "passed"' in result.stdout
