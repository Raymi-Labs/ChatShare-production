"""TC-007/008/009: real website entry and Chat-host trial authorization.

Uses the enabled app, real website cookies, device/session exchange, grants,
pool selection and persistent attempts. Only remote HTTP/frontend/WS adapters
are synthetic. The original research fixture supplies start/report evidence.
No fourth domain and no prescribed internal trial entitlement representation.
"""
import os
from pathlib import Path
import subprocess
import sys

import pytest

from test_tc_007_chat_gateway import HARNESS
from test_tc_007_chat_ws import WS_HARNESS

ROOT = Path(__file__).resolve().parents[3]

# Retain the gateway fixture's credential-free constants and remote adapters,
# replacing only its paid-user seed data with a real unpurchased trial user.
TRIAL_HARNESS = HARNESS.split('store.init_db()', 1)[0] + r'''
from pathlib import Path
from http.cookies import SimpleCookie
from gateway import user
from utils import experience_tasks, trials, promotion_pool
FIXTURE=json.loads((Path(__import__('os').environ['PYTHONPATH']) /
                   'tests/fixtures/research_widget_lifecycle.json').read_text())
PARENT=FIXTURE['parent_id']
WEBSITE='https://chatshare.test'
store.init_db()
store.create_user_with_trial(EMAIL,password_hash='synthetic',seed=SEED,
                             status='active',trial_tier='plus',trial_total=3)
for sid in (SID,'website-device-two'):
    assert store.create_user_session(sid,EMAIL,now=clock[0],expires_at=clock[0]+3600)
for tier, token in TOKENS.items():
    store.upsert_account(token,plan_type=tier,status='healthy')
    promotion_pool.set_purpose(store.get_account(token)['account_id'],'benefits',now=clock[0])
    store.set_memory_policy(token,{'status':'ok','reason':'ok','settings':{
        'sunshine':False,'moonshine':False}},clock[0])
globals.token_list=list(TOKENS.values())
globals.error_token_list=[]
globals.seed_map={}
globals.conversation_map={}
configs.max_shared_seeds_per_account=1
sessions={}
''' + 'def tier_for(token):' + HARNESS.split('def tier_for(token):', 1)[1].rsplit('asyncio.run(run(sys.argv[1]))', 1)[0]

# Existing full-ASGI WebSocket driver and curl remote adapter. No auth/owner
# functions are substituted; this contributes only transport helpers.
TRIAL_HARNESS += ('from contextlib import asynccontextmanager' +
                 WS_HARNESS.split('from contextlib import asynccontextmanager', 1)[1]
                 .split('async def run_ws(case):', 1)[0])

TRIAL_HARNESS += r'''
original_tier_for=tier_for
def tier_for(token):
    if token in ('sess-formal-plus','sess-formal-pro'):
        return token.removeprefix('sess-formal-')
    return original_tier_for(token)
from gateway import f_conversation_gateway as fc, work_policy
fc.verify_token=verify
fc.refresh_cached_frontend=refresh
fc.get_session_cookie=lambda *args: {}
fc.get_fp=lambda token: {}
fc.sentinel_cache_ttl=600
fc._sentinel_cache={token:{'cached_at':clock[0],'chat_token':'synthetic-sentinel'} for token in TOKENS.values()}
work_policy._catalogs.clear()
mode='chat'
submissions=[]
original_remote=Client.request

class StreamReply(Response):
    headers={'content-type':'text/event-stream'}
    async def aiter_content(self):
        if mode=='research':
            frames=FIXTURE['start_frames']
        elif mode=='failure':
            frames=[{'type':'error','error':{'code':'synthetic_upstream_failure'}}]
        else:
            frames=[{'conversation_id':PARENT,'message':{
                'author':{'role':'assistant'},'status':'finished_successfully','end_turn':True,
                'content':{'content_type':'text','parts':['Synthetic answer']}}}]
        for frame in frames:
            yield ('data: '+json.dumps(frame)+'\n\n').encode()
        yield b'data: [DONE]\n\n'

async def upstream(self,method,url,**kwargs):
    response=await original_remote(self,method,url,**kwargs)
    path=httpx.URL(url).path
    if path=='/backend-api/models':
        response.body=json.dumps({'models':[{'slug':'gpt-5-6-thinking','is_work_mode_model':False}]}).encode()
    elif method=='POST' and path=='/backend-api/conversation':
        existing=experience_tasks.list_tasks(seed=SEED)
        submissions.append({'tier':calls[-1]['tier'],'tasks':existing})
        return StreamReply(calls[-1]['tier'])
    elif path=='/backend-api/conversations/'+PARENT:
        response.body=json.dumps(FIXTURE['completed_history']).encode()
    elif path=='/backend-api/ecosystem/call_mcp':
        response.body=json.dumps(FIXTURE['get_state_response']).encode()
    return response

async def get(self,url,**kwargs):
    return await self.request('GET',url,**kwargs)
async def post_stream(self,url,**kwargs):
    return await self.request('POST',url,**kwargs)
Client.request,Client.get,Client.post_stream=upstream,get,post_stream

def website_cookie(sid=SID):
    return configs.user_session_cookie+'='+user._issue_session(EMAIL,sid=sid)

def cookie(response,name):
    jar=SimpleCookie()
    for header in response.headers.get_list('set-cookie'):
        jar.load(header)
    assert name in jar, ('Missing cookie',name,response.headers)
    value=jar[name]
    assert value['secure'] and value['httponly'] and value['path']=='/'
    assert value['samesite'].lower()=='lax' and not value['domain']
    return value.value

def redirect(response,origin,path):
    assert response.status_code==303,(response.status_code,response.text[:200])
    no_private(response)
    assert 'no-store' in response.headers.get('cache-control','')
    assert response.headers.get('referrer-policy')=='no-referrer'
    url=response.headers['location']
    assert not any(value in url for value in PRIVATE)
    parsed=urlsplit(url)
    assert parsed.scheme+'://'+parsed.netloc==origin and parsed.path==path,url
    return url

async def enter(client,tier='plus',entry='trial',sid=SID):
    response=await client.get(WEBSITE+'/chat/enter/'+entry,headers={'cookie':website_cookie(sid)})
    start_url=redirect(response,ORIGINS[tier],'/chat/start')
    response=await client.get(start_url,headers={'cookie':''})
    authorize_url=redirect(response,WEBSITE,'/chat/authorize')
    flow=cookie(response,'__Host-chatshare-flow')
    response=await client.get(authorize_url,headers={'cookie':website_cookie(sid)})
    consume_url=redirect(response,ORIGINS[tier],'/chat/consume')
    response=await client.get(consume_url,headers={'cookie':'__Host-chatshare-flow='+flow})
    clean=redirect(response,ORIGINS[tier],'/')
    assert not urlsplit(clean).query
    secret=cookie(response,COOKIE)
    assert chat_sessions.authorize_session(secret,HOSTS[tier],now=clock[0])
    return secret

def balance(used,reserved):
    state=trials.trial_state(EMAIL,strict=True)
    assert (state['used'],state['reserved'],state['remaining'])==(used,reserved,3-used-reserved),state

def formal_inventory():
    with store._connect() as conn:
        seats=conn.execute('SELECT * FROM entitlement_seats ORDER BY entitlement_id').fetchall()
        holds=conn.execute("SELECT key,value FROM meta WHERE key LIKE 'checkout.capacity.v1:%' ORDER BY key").fetchall()
    return seats,holds

def paid(email,tier='plus',density='shared',name='paid'):
    token='sess-formal-'+tier
    store.upsert_account(token,plan_type=tier,status='healthy')
    fc._sentinel_cache[token]={'cached_at':clock[0],'chat_token':'synthetic-sentinel'}
    store.set_memory_policy(token,{'status':'ok','reason':'ok','settings':{'sunshine':False,'moonshine':False}},clock[0])
    store.create_order(name,email,tier+'-'+density+'-1m','100')
    assert store.activate_order(name,clock[0]+1800)
    eid=next(row['entitlement_id'] for row in entitlement_store.sync_user_entitlements(email,now=clock[0])['entitlements'] if row['tier']==tier)
    value=entitlement_store.activate_entitlement(email,eid,now=clock[0])
    assert value['status']=='active',value
    return eid

async def generate(client,secret,tier='plus'):
    response=await client.post(ORIGINS[tier]+'/backend-api/f/conversation',
        headers={'cookie':COOKIE+'='+secret,'origin':ORIGINS[tier]},
        json={'model':'gpt-5-6-thinking','messages':[{'author':{'role':'user'},
              'content':{'content_type':'text','parts':['Synthetic test question']}}]})
    no_private(response)
    return response

async def recover(client,secret):
    return await client.get(ORIGINS['plus']+'/backend-api/conversations/'+PARENT+
                            '?include_has_versions=true&num_turns=10',headers={'cookie':COOKIE+'='+secret})

async def run_trial(case):
    global mode
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app,raise_app_exceptions=False),follow_redirects=False) as client:
            if case.startswith('dashboard_'):
                tier=case.removeprefix('dashboard_')
                with store._connect() as conn:
                    conn.execute('UPDATE trial_grants SET tier=? WHERE email=?',(tier,EMAIL))
                response=await client.get(WEBSITE+'/dashboard',headers={'cookie':website_cookie()})
                assert response.status_code==200,(response.status_code,response.text[:200])
                assert 'href="/chat/enter/trial"' in response.text,'Trial dashboard lacks opaque exchange entry'
                no_private(response)
                assert '?token=' not in response.text
            elif case.startswith('entry_'):
                tier=case.removeprefix('entry_')
                with store._connect() as conn:
                    conn.execute('UPDATE trial_grants SET tier=? WHERE email=?',(tier,EMAIL))
                before=formal_inventory()
                secret=await enter(client,tier)
                response=await request(client,tier,path='/',secret=secret)
                assert response.status_code==200 and 'Chat '+tier in response.text
                no_private(response)
                assert formal_inventory()==before
                balance(0,0)
            elif case in ('full_shared','exclusive_unavailable'):
                store.create_user_with_trial('customer@example.test',password_hash='synthetic',seed='formal-customer',status='active',trial_tier='plus',trial_total=0)
                paid('customer@example.test',density='solo' if case=='exclusive_unavailable' else 'shared')
                before=formal_inventory()
                if case=='exclusive_unavailable':
                    # Formal exclusive stock is separate: only disabling welfare blocks trial.
                    store.upsert_account(TOKENS['plus'],status='disabled')
                    response=await client.get(WEBSITE+'/chat/enter/trial',headers={'cookie':website_cookie()})
                    assert response.status_code in (403,409,503),(response.status_code,response.text)
                    assert not any(COOKIE+'=' in value for value in response.headers.get_list('set-cookie'))
                else:
                    secret=await enter(client)
                    response=await generate(client,secret)
                    assert response.status_code==200,response.text
                    balance(1,0)
                assert formal_inventory()==before
            elif case in ('three_successes','failed_turn_free','third_research'):
                secret=await enter(client)
                before=formal_inventory()
                if case=='failed_turn_free':
                    mode='failure'
                    await generate(client,secret)
                    balance(0,0)
                    mode='chat'
                for used in (1,2):
                    response=await generate(client,secret)
                    assert response.status_code==200,response.text
                    balance(used,0)
                if case=='third_research':
                    mode='research'
                    response=await generate(client,secret)
                    assert response.status_code==200,response.text
                    balance(2,1)
                    current=experience_tasks.list_tasks(seed=SEED)
                    active=next(task for task in current if task.settlement=='reserved')
                    assert (active.conversation_id,active.tool_message_id,active.upstream_task_id)==(PARENT,FIXTURE['tool_message_id'],FIXTURE['session_id'])
                    count=len(submissions)
                    assert (await generate(client,secret)).status_code in (401,402,403,409,429)
                    assert len(submissions)==count
                    assert (await recover(client,secret)).status_code==200
                else:
                    response=await generate(client,secret)
                    assert response.status_code==200,response.text
                balance(3,0)
                count=len(submissions)
                assert (await generate(client,secret)).status_code in (401,402,403,409,429)
                assert len(submissions)==count
                assert formal_inventory()==before
                assert all(item['tasks'] and any(task.submission_count==1 for task in item['tasks']) for item in submissions)
            elif case=='revoked_trial_device':
                secret=await enter(client)
                sessions['plus']=secret
                socket,remote=await connected(client)
                mode='research'
                assert (await generate(client,secret)).status_code==200
                task=next(task for task in experience_tasks.list_tasks(seed=SEED) if task.settlement=='reserved')
                store.revoke_user_session(SID,email=EMAIL,now=clock[0])
                before=len(calls)
                assert (await recover(client,secret)).status_code in (401,403)
                await socket.send(CONNECT)
                await expect_closed(socket)
                assert len(calls)==before and remote.sent==[CONNECT]
                assert experience_tasks.get_task(task.attempt_id).settlement=='reserved'
                balance(0,1)
            elif case=='trial_to_paid_keeps_original_attempt':
                secret=await enter(client)
                mode='research'
                assert (await generate(client,secret)).status_code==200
                original=next(task for task in experience_tasks.list_tasks(seed=SEED) if task.settlement=='reserved')
                balance(0,1)
                eid=paid(EMAIL,'pro',name='upgrade')
                paid_secret=await enter(client,'pro',eid)
                mode='chat'
                assert (await generate(client,paid_secret,'pro')).status_code==200
                balance(0,1)
                count=len(submissions)
                assert (await generate(client,secret)).status_code in (401,402,403,409,429)
                assert len(submissions)==count
                assert (await recover(client,secret)).status_code==200
                result=experience_tasks.get_task(original.attempt_id)
                assert result.account_id==original.account_id and result.settlement=='settled'
                balance(1,0)
            elif case=='trial_cookie_cannot_open_paid_host':
                secret=await enter(client)
                before=len(calls)
                result=await request(client,'pro',secret=secret)
                denied(result,before)
            elif case=='legacy_seed_denied':
                result=await request(client,legacy=True)
                denied(result,0)
            elif case=='paid_four_hop_control':
                eid=paid(EMAIL,'pro',name='paid-control')
                secret=await enter(client,'pro',eid)
                result=await generate(client,secret,'pro')
                assert result.status_code==200,(result.status_code,result.text)
                assert len(submissions)==1 and submissions[0]['tier']=='pro'
                balance(0,0)
            else:
                raise AssertionError(case)
    finally:
        await asyncio.gather(*(socket.cleanup() for socket in sockets))
    print(json.dumps({'case':case,'result':'passed','submissions':len(submissions)}),flush=True)

asyncio.run(run_trial(sys.argv[1]))
'''


@pytest.mark.parametrize('case', [
    'dashboard_plus', 'dashboard_pro', 'entry_plus', 'entry_pro',
    'full_shared', 'exclusive_unavailable', 'three_successes', 'failed_turn_free',
    'third_research', 'revoked_trial_device', 'trial_to_paid_keeps_original_attempt',
    'trial_cookie_cannot_open_paid_host', 'legacy_seed_denied', 'paid_four_hop_control',
])
def test_tc_008_trial_chat_host(tmp_path, case):
    (tmp_path / 'templates').symlink_to(ROOT / 'templates', target_is_directory=True)
    (tmp_path / 'static').symlink_to(ROOT / 'static', target_is_directory=True)
    (tmp_path / 'version.txt').write_text('1.8.8-test\n')
    result = subprocess.run([sys.executable, '-c', TRIAL_HARNESS, case], cwd=tmp_path,
                            env={**os.environ, 'PYTHONPATH':str(ROOT), 'PYTHON_DOTENV_DISABLED':'1',
                                 'FLEET_DB_PATH':str(tmp_path / 'fleet.db'),
                                 'SESSION_DB_PATH':str(tmp_path / 'sessions.db'),
                                 'ENABLE_GATEWAY':'true', 'CHAT_WEBSITE_ORIGIN':'https://chatshare.test',
                                 'CHAT_PLUS_ORIGIN':'https://plus.chatshare.test',
                                 'CHAT_PRO_ORIGIN':'https://pro.chatshare.test',
                                 'CHATGPT_BASE_URL':'http://tc007-upstream.local',
                                 'USER_SESSION_SECRET':'synthetic-trial-host-test-key',
                                 'ENABLE_ANTIBAN':'false','ENABLE_LIMIT':'false','NO_SENTINEL':'false'},
                            capture_output=True,text=True,timeout=25)
    assert result.returncode==0,result.stdout[-1200:]+result.stderr[-2500:]
    assert '"result": "passed"' in result.stdout
