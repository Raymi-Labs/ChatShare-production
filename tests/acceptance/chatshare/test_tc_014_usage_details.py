"""TC-014: task-scoped usage with real HTTP authorization and SQLite owners.

The paid control performs the real four-hop Chat exchange and generator SSE
lifetime. Only upstream HTTP/session credential transport is synthetic. Trial
records are created through their real reservation/task/delivery transactions.
No new usage producer/query or accounting function is mocked.
"""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[3]
HARNESS = r'''
import asyncio,csv,io,json,logging,sqlite3,sys,time
from contextlib import contextmanager
from html.parser import HTMLParser
from urllib.parse import urlsplit
import httpx
logging.disable(logging.CRITICAL)
NOW=1800000000
time.time=lambda:NOW
import app
from gateway import user,chat_access
from utils import configs,store,plans,payment,entitlement_store,experience_tasks as tasks,trials,usage,audit
from test_memory_fixture_support import prepared_memory_off
configs.max_shared_seeds_per_account=3
configs.audit_db_path='audit.db'
store.init_db()
SITE='https://chatshare.test'
CHAT='https://plus.chatshare.test'
TOKEN='synthetic-private-upstream-token'
BODY='PRIVATE_CHAT_BODY_NOT_FOR_USAGE'
USERS={'paid':('paid@example.test','private-paid-seed'),
       'trial':('trial@example.test','private-trial-seed'),
       'other':('other@example.test','private-other-seed')}
for name,(email,seed) in USERS.items():
 store.create_user_with_trial(email,password_hash='synthetic',seed=seed,status='active',trial_tier='plus',trial_total=3)
 assert store.create_user_session('sid-'+name,email,now=NOW,expires_at=NOW+86400)
store.upsert_account(TOKEN,plan_type='plus',status='healthy')
prepared_memory_off(TOKEN,now=NOW)
AID=store.get_account(TOKEN)['account_id']
for name in ('trial','other'):
 store.upsert_user(USERS[name][1],current_account=TOKEN,plan_type='plus',status='trial')
price=plans.plan_detail('plus-shared-1d')['price']
store.create_order('paid-order',USERS['paid'][0],'plus-shared-1d',str(price),payment_provider='epay',currency='CNY')
assert store.settle_verified_payment(payment.VerifiedPaymentReceipt(order_id='paid-order',provider='epay',transaction_id='txn-paid',amount_minor=int(price*100),currency='CNY',paid_at=NOW,time_source='provider_callback'),now=NOW)
EID=entitlement_store.list_user_entitlements(USERS['paid'][0],NOW)['entitlements'][0]['entitlement_id']
assert entitlement_store.activate_entitlement(USERS['paid'][0],EID,NOW)['status']=='active'
OWNER=chat_access.ChatAccess(store.get_user_auth(USERS['paid'][0])['user_id'],EID,'plus',AID,1).owner
assert OWNER.startswith('chat:') and OWNER!=USERS['paid'][1]

import importlib
rp=importlib.import_module('gateway.reverseProxy')
MODE='success'
SUBMISSIONS=[]
class Reply:
 status_code=200
 cookies={}
 def __init__(self,body=None,stream=False):
  self.body=body or {}
  self.headers={'content-type':'text/event-stream' if stream else 'application/json'}
 def json(self): return self.body
 async def atext(self): return json.dumps(self.body)
 async def acontent(self): return (await self.atext()).encode()
 async def aiter_content(self):
  if MODE=='failed':
   frames=[{'type':'error','error':{'code':'synthetic_failure'}}]
  else:
   frames=[{'conversation_id':'paid-conversation','message':{'id':'reply-one','author':{'role':'assistant'},'status':'finished_successfully','end_turn':True,'content':{'content_type':'text','parts':[BODY]}}}]
  for frame in frames: yield ('data: '+json.dumps(frame)+'\n\n').encode()
  yield b'data: [DONE]\n\n'
class Client:
 def __init__(self,*args,**kwargs): pass
 async def request(self,method,url,**kwargs):
  path=urlsplit(url).path
  assert url.startswith('http://usage-upstream.test/'),url
  if path=='/backend-api/models': return Reply({'models':[{'slug':'gpt-5-6-thinking','is_work_mode_model':False}]})
  if method=='POST' and path=='/backend-api/conversation':
   SUBMISSIONS.append((chat_access.current().owner,path))
   return Reply(stream=True)
  if method=='GET' and path.startswith('/backend-api/conversation'):
   return Reply({'id':'paid-conversation','mapping':{}})
  if path=='/backend-api/settings/user': return Reply({'ok':True})
  raise AssertionError('unexpected upstream '+method+' '+path)
 async def get(self,url,**kwargs): return await self.request('GET',url,**kwargs)
 async def close(self): pass
 async def discard(self): pass
async def verify(token):
 assert token==TOKEN
 return 'synthetic-private-access-token'
async def no_session(*args,**kwargs): return None
rp.Client=Client
rp.verify_token=verify
rp.refresh_cached_frontend=no_session
rp.get_session_cookie=lambda *args:{}
rp.get_fp=lambda token:{}

def cookies(name):
 if name=='admin': return {'cookie':'admin_auth=test-admin-password'}
 if name is None: return {'cookie':''}
 return {'cookie':configs.user_session_cookie+'='+user._issue_session(USERS[name][0],sid='sid-'+name)}

def private_absent(value):
 text=json.dumps(value) if not isinstance(value,str) else value
 for secret in (TOKEN,AID,OWNER,BODY,'synthetic-private-access-token',*(v[1] for v in USERS.values())):
  assert secret not in text, 'Private field leaked'

async def data(c,name='trial',params=None,path='/api/usage'):
 assert any(getattr(route,'path',None)==path for route in app.app.routes), 'Usage query route absent: '+path
 r=await c.get(SITE+path,headers=cookies(name),params=params or {})
 assert r.status_code==200,(r.status_code,r.text[:400])
 value=r.json()
 private_absent(value)
 assert set(value)>={'records','summary','legacy_summary'}
 return value

async def paid_turn(c,mode='success'):
 global MODE
 MODE=mode
 c.cookies.set(configs.user_session_cookie,user._issue_session(USERS['paid'][0],sid='sid-paid'),domain='chatshare.test',path='/')
 url=SITE+'/chat/enter/'+EID
 for _ in range(4):
  r=await c.get(url)
  assert r.status_code==303,(r.status_code,r.text[:200])
  url=r.headers['location']
 assert url==CHAT+'/'
 r=await c.post(CHAT+'/backend-api/conversation',headers={'origin':CHAT},json={'model':'gpt-5-6-thinking','messages':[{'author':{'role':'user'},'content':{'content_type':'text','parts':['private prompt']}}]})
 assert r.status_code==200,(r.status_code,r.text[:300])
 assert '[DONE]' in r.text
 assert SUBMISSIONS and SUBMISSIONS[-1][0]==OWNER
 return r

def task(attempt,outcome,kind='chat',name='trial',now=NOW):
 email,seed=USERS[name]
 reservation=trials.reserve(seed)
 assert reservation
 tasks.attach_attempt(attempt,email=email,seed=seed,account_id=AID,reservation_id=reservation,kind=kind,now=now)
 lease=tasks.acquire_lease(attempt,owner='acceptance',now=now,ttl=1000)
 assert tasks.record_submission(attempt,lease,now=now)
 if outcome=='success':
  tasks.observe(attempt,lease,status='completed',result_body=BODY,now=now)
  assert tasks.finish_delivery(attempt,complete=True,now=now)
 elif outcome in ('failed','cancelled'):
  assert tasks.fail(attempt,lease,reason='cancelled' if outcome=='cancelled' else 'upstream_failed',execution_ended=True,now=now)
 else:
  assert tasks.observe(attempt,lease,status='running',research=kind=='research',progress_marker='first',now=now)
 tasks.release_lease(attempt,lease)
 return attempt

def four_states():
 task('trial-failed','failed')
 task('trial-cancelled','cancelled')
 task('trial-success','success')
 task('trial-research','processing','research')
 assert trials.trial_state(USERS['trial'][0],strict=True)['used']==1

@contextmanager
def deny_reads():
 original=store._connect
 def connect(*args,**kwargs):
  conn=original(*args,**kwargs)
  conn.set_authorizer(lambda action,*rest: sqlite3.SQLITE_DENY if action==sqlite3.SQLITE_READ else sqlite3.SQLITE_OK)
  return conn
 store._connect=connect
 try: yield
 finally: store._connect=original

async def run(case,c):
 global NOW
 if case=='paid_control':
  await paid_turn(c)
  assert len(SUBMISSIONS)==1
  assert trials.trial_state(USERS['paid'][0],strict=True)['used']==0
  return
 if case=='trial_control':
  four_states()
  assert len(tasks.list_tasks(seed=USERS['trial'][1]))==4
  assert store.query_usage_count(seed=USERS['trial'][1])==1
  return
 if case in ('paid_success','paid_failed','paid_poll'):
  await paid_turn(c,'failed' if case=='paid_failed' else 'success')
  if case=='paid_poll':
   for _ in range(3):
    r=await c.get(CHAT+'/backend-api/conversation/paid-conversation')
    assert r.status_code==200,(r.status_code,r.text)
  usage.flush_usage()
  value=await data(c,'paid')
  assert len(value['records'])==value['summary']['total']==1
  row=value['records'][0]
  assert row['request_id'] and row['generation_kind']=='chat'
  assert row['outcome']==('failed' if case=='paid_failed' else 'success')
  assert row['trial_charge']==0 and row['occurred_at']==NOW
  assert value['legacy_summary']==[], 'a new detail must not also appear as legacy usage'
  page=await c.get(SITE+'/usage',headers=cookies('paid'))
  assert page.status_code==200 and ('data-request-id="'+row['request_id']+'"') in page.text
  private_absent(page.text)
  return
 if case=='trial_states':
  four_states()
  value=await data(c)
  rows={r['request_id']:r for r in value['records']}
  assert set(rows)=={'trial-failed','trial-cancelled','trial-success','trial-research'}
  assert {r['outcome'] for r in rows.values()}=={'failed','cancelled','success','processing'}
  assert rows['trial-research']['generation_kind']=='research'
  assert sum(r['trial_charge'] for r in rows.values())==1
  assert rows['trial-success']['trial_charge']==1
  assert value['summary']=={'total':4,'failed':1,'cancelled':1,'success':1,'processing':1,'trial_charged':1}
  assert value['legacy_summary']==[]
  store.init_db()
  assert await data(c)==value
  return
 if case=='research_poll':
  task('long-research','processing','research')
  before=await data(c)
  for i in range(5):
   lease=tasks.acquire_lease('long-research',owner='poll',now=NOW+i)
   tasks.observe('long-research',lease,status='running',research=True,progress_marker='step-'+str(i),now=NOW+i)
   tasks.release_lease('long-research',lease)
  during=await data(c)
  assert during==before, 'polling progress is not another experience'
  lease=tasks.acquire_lease('long-research',owner='complete',now=NOW+6)
  tasks.observe('long-research',lease,status='completed',result_body=BODY,now=NOW+6)
  tasks.release_lease('long-research',lease)
  assert (await data(c))['records'][0]['outcome']=='processing'
  assert tasks.finish_delivery('long-research',complete=True,now=NOW+7)
  assert not tasks.finish_delivery('long-research',complete=True,now=NOW+8)
  after=await data(c)
  assert len(after['records'])==1 and after['summary']['success']==1
  assert after['records'][0]['trial_charge']==1 and after['records'][0]['occurred_at']==NOW
  return
 if case=='filters':
  four_states()
  task('foreign-success','success',name='other')
  q={'generation_kind':'research','outcome':'processing','since':NOW,'until':NOW+1}
  value=await data(c,params=q)
  assert [r['request_id'] for r in value['records']]==['trial-research']
  assert value['summary']['total']==1
  for param in ({'email':USERS['other'][0]},{'user_id':store.get_user_auth(USERS['other'][0])['user_id']}):
   r=await c.get(SITE+'/api/usage',headers=cookies('trial'),params=param)
   assert r.status_code in (200,400,403)
   assert 'foreign-success' not in r.text
  page=await c.get(SITE+'/usage',headers=cookies('trial'),params=q)
  assert page.status_code==200 and 'data-request-id="trial-research"' in page.text
  assert all('data-request-id="'+x+'"' not in page.text for x in ('trial-success','trial-failed','trial-cancelled','foreign-success'))
  assert (await data(c,params={'since':NOW+1}))['records']==[]
  return
 if case=='legacy':
  store.add_usage_event(USERS['trial'][1],TOKEN,'conversation')
  store.add_usage_event(USERS['trial'][1],TOKEN,'mystery-feature')
  value=await data(c)
  assert value['records']==[] and value['summary']['total']==0
  assert sum(r['count'] for r in value['legacy_summary'])==2
  assert all('request_id' not in r and 'outcome' not in r for r in value['legacy_summary'])
  page=await c.get(SITE+'/usage',headers=cookies('trial'))
  assert page.status_code==200 and 'legacy_summary' in page.text and '历史汇总' in page.text
  assert 'data-request-id=' not in page.text
  return
 if case=='empty_failure':
  assert (await data(c))['records']==[]
  with deny_reads():
   for path in ('/api/usage','/usage'):
    r=await c.get(SITE+path,headers=cookies('trial'))
    assert r.status_code>=500,(path,r.status_code)
    assert 'data-empty-state="no-records"' not in r.text
  return
 if case=='bounds_auth':
  await data(c)
  assert (await c.get(SITE+'/api/usage',headers=cookies(None))).status_code in (401,403)
  for params in ({'limit':10001},{'since':'yesterday'},{'until':-1},{'since':NOW+10,'until':NOW},{'generation_kind':'not-a-kind'},{'outcome':'fake'}):
   r=await c.get(SITE+'/api/usage',headers=cookies('trial'),params=params)
   assert r.status_code in (400,422),(params,r.status_code)
  return
 raise AssertionError('Unknown case '+case)
'''


def run_case(tmp_path, case, extra=''):
    for name in ('templates', 'static'):
        (tmp_path / name).symlink_to(ROOT / name, target_is_directory=True)
    (tmp_path / 'version.txt').write_text('1.8.8-test\n')
    (tmp_path / 'data').mkdir()
    program = HARNESS + extra + '''
async def main():
 async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app,raise_app_exceptions=False),follow_redirects=False) as c:
  await run(sys.argv[1],c)
 print('USAGE_RESULT=passed')
asyncio.run(main())
'''
    result = subprocess.run([sys.executable, '-c', program, case], cwd=tmp_path,
        env={**os.environ, 'PYTHONPATH': str(ROOT) + os.pathsep + str(ROOT / 'tests'),
             'PYTHON_DOTENV_DISABLED': '1', 'ENABLE_GATEWAY': 'true', 'ENABLE_ANTIBAN': 'false',
             'ENABLE_SESSION_STICKY': 'false', 'SCHEDULED_REFRESH': 'false', 'ENABLE_LIMIT': 'false',
             'CHAT_WEBSITE_ORIGIN': 'https://chatshare.test', 'CHAT_PLUS_ORIGIN': 'https://plus.chatshare.test',
             'CHAT_PRO_ORIGIN': 'https://pro.chatshare.test', 'CHATGPT_BASE_URL': 'http://usage-upstream.test',
             'ADMIN_PASSWORD': 'test-admin-password', 'API_PREFIX': '', 'APP_ENV': 'test',
             'USER_SESSION_SECRET': 'synthetic-usage-signing-secret',
             'FLEET_DB_PATH': str(tmp_path / 'fleet.db'), 'SESSION_DB_PATH': str(tmp_path / 'sessions.db')},
        capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout[-1000:] + result.stderr[-4000:]
    assert 'USAGE_RESULT=passed' in result.stdout


@pytest.mark.parametrize('case', ['paid_control', 'trial_control'])
def test_real_gateway_and_trial_ledger_controls(tmp_path, case):
    run_case(tmp_path, case)


@pytest.mark.parametrize('case', ['paid_success', 'paid_failed', 'paid_poll', 'trial_states',
                                'research_poll', 'filters', 'legacy', 'empty_failure', 'bounds_auth'])
def test_tc_014_usage_details(tmp_path, case):
    run_case(tmp_path, case)
