"""TC014 paid research must converge the original request after async handoff.

Uses the real four-hop paid Chat exchange, generation admission/SSE observation,
SQLite usage projection and experience_runner.run_once. Only upstream transport,
credential/session transport and fingerprint lookup are synthetic. A real child
process exit/restart proves persistence; no manual usage/task writes manufacture
an association. The base lacks app composition for usage: this fixture explicitly
mounts the real production router ahead of the old /usage and catch-all routes.
No new public seam or second task/accounting system is prescribed.
"""
import os
from pathlib import Path
import subprocess
import sys

import pytest

from test_tc_014_usage_details import HARNESS, ROOT

EXTRA = r'''
from pathlib import Path
import copy,os
from gateway.usage_details import router as usage_router
from utils import experience_runner as runner
from utils import feature_quota_service as quota_service
from datetime import datetime,timezone
async def quota_fetch(account_id):
 assert account_id==AID
 quota_service.ingest(account_id,{'limits_progress':[{'feature_name':'deep_research','remaining':25,
   'reset_after':datetime.fromtimestamp(NOW+2592000,timezone.utc).isoformat()}]},now=NOW)
 return quota_service.account_view(account_id,now=NOW)
quota_service._fetch=quota_fetch
route_count=len(app.app.router.routes)
app.app.include_router(usage_router)
app.app.router.routes[:]=app.app.router.routes[route_count:]+app.app.router.routes[:route_count]
CAPTURE=json.loads((Path(os.environ['RESEARCH_FIXTURE'])).read_text())
PARENT=CAPTURE['parent_id']
HISTORY_MODE='valid'
PHASE=sys.argv[2]
CALLS_FILE=Path('upstream-calls.jsonl')
STATE_FILE=Path('expected.json')
REPORT=json.loads(CAPTURE['completed_history']['messages'][0]['metadata']['chatgpt_sdk']['widget_state'])['report_message']['content']['parts'][0]


def history():
 value=copy.deepcopy(CAPTURE['completed_history'])
 msg=value['messages'][0]
 sdk=msg['metadata']['chatgpt_sdk']
 widget=json.loads(sdk['widget_state'])
 if HISTORY_MODE=='wrong_parent': value['conversation_id']='66666666-6666-4666-8666-666666666666'
 if HISTORY_MODE=='wrong_tool': msg['id']='66666666-6666-4666-8666-666666666666'
 if HISTORY_MODE=='wrong_session':
  sid='66666666-6666-4666-8666-666666666666'
  sdk['tool_response_metadata']['async_task_conversation_id']=sid
  msg['content']['text']=json.dumps({'session_id':sid})
 if HISTORY_MODE=='running': widget['status']='running'
 if HISTORY_MODE=='stopped':
  widget.clear()
  widget.update(status='user_stopped',research_started_at='2026-09-24T07:07:29.065395Z',research_stopped_at='2026-09-24T07:11:05.212014Z')
 if HISTORY_MODE=='hidden_report': widget['report_message']['metadata']['is_visually_hidden_from_conversation']=True
 if HISTORY_MODE=='failed_report': widget['report_message']['status']='failed'
 sdk['widget_state']=json.dumps(widget)
 return value


class ResearchReply(Reply):
 async def aiter_content(self):
  for frame in CAPTURE['start_frames']:
   yield ('data: '+json.dumps(frame)+'\n\n').encode()
  yield b'data: [DONE]\n\n'


class ResearchClient(Client):
 def __init__(self,*args,**kwargs): pass
 async def request(self,method,url,**kwargs):
  path=urlsplit(url).path
  with CALLS_FILE.open('a') as output:
   output.write(json.dumps({'method':method,'path':path,'phase':PHASE})+'\n')
  if method=='POST' and path=='/backend-api/conversation' and MODE=='research':
   assert PHASE=='start', 'Recovery must never submit a new paid generation'
   SUBMISSIONS.append((chat_access.current().owner,path))
   return ResearchReply(stream=True)
  if method=='GET' and path.startswith('/backend-api/conversations/'):
   assert path=='/backend-api/conversations/'+PARENT, 'Must read original parent, never async session as conversation'
   result=Reply(history())
   if HISTORY_MODE=='http_error': result.status_code=503
   return result
  return await super().request(method,url,**kwargs)

rp.Client=ResearchClient
runner.Client=ResearchClient
runner.verify_token=verify
runner.refresh_cached_frontend=no_session
runner.get_session_cookie=lambda *args:{}
runner.get_fp=lambda *args:{}


async def enter(c, name='paid', eid=None, origin=CHAT):
 c.cookies.clear()
 c.cookies.set(configs.user_session_cookie,user._issue_session(USERS[name][0],sid='sid-'+name),domain='chatshare.test',path='/')
 url=SITE+'/chat/enter/'+(eid or EID)
 for _ in range(4):
  response=await c.get(url)
  assert response.status_code==303,(response.status_code,response.text[:150])
  url=response.headers['location']
 assert url==origin+'/'


async def read_research(c):
 response=await c.get(CHAT+'/backend-api/conversations/'+PARENT,
                      params={'include_has_versions':'true','num_turns':10})
 assert response.status_code==(503 if HISTORY_MODE=='http_error' else 200),response.status_code
 return response


async def row(c):
 value=await data(c,'paid')
 assert len(value['records'])==value['summary']['total']==1
 record=value['records'][0]
 assert record['trial_charge']==0
 assert REPORT not in json.dumps(value)
 assert trials.trial_state(USERS['paid'][0],strict=True)['used']==0
 assert trials.trial_state(USERS['paid'][0],strict=True)['reserved']==0
 return record,value


def calls():
 return [json.loads(line) for line in CALLS_FILE.read_text().splitlines()]


def assert_one_submission():
 assert sum(v['method']=='POST' and v['path']=='/backend-api/conversation' for v in calls())==1


async def start(c,ordinary=False):
 global MODE
 if ordinary:
  await paid_turn(c)
 else:
  MODE='research'
  await enter(c)
  response=await c.post(CHAT+'/backend-api/conversation',headers={'origin':CHAT},json={
   'model':'gpt-5-6-thinking','system_hints':['plugin:connector_openai_deep_research'],
   'messages':[{'id':'quota-research-message','author':{'role':'user'},'content':{'content_type':'text','parts':['Synthetic research request']}}]})
  assert response.status_code==200 and '[DONE]' in response.text,(response.status_code,response.text[:300])
 record,value=await row(c)
 assert record['generation_kind']==('chat' if ordinary else 'research')
 assert record['outcome']==('success' if ordinary else 'processing')
 assert_one_submission()
 if not ordinary:
  with store._connect() as quota_conn:
   quota=quota_conn.execute('SELECT state FROM feature_quota_reservations WHERE request_id=?',(record['request_id'],)).fetchone()
   assert quota==('accepted',),quota
 with store._connect() as conn:
  financial=[list(r) for r in conn.execute('SELECT order_id,amount,status,expires_at FROM orders ORDER BY order_id')]
 STATE_FILE.write_text(json.dumps({'request_id':record['request_id'],'occurred_at':record['occurred_at'],'financial':financial}))
 return record


async def same_request_success(c):
 record,value=await row(c)
 expected=json.loads(STATE_FILE.read_text())
 assert record['request_id']==expected['request_id'] and record['occurred_at']==expected['occurred_at']
 assert record['generation_kind']=='research'
 with store._connect() as quota_conn:
  assert quota_conn.execute('SELECT state FROM feature_quota_reservations WHERE request_id=?',(record['request_id'],)).fetchone()==('consumed',)
 assert record['outcome']=='success', 'Trusted final original-parent report must finish the same durable paid request, not leave processing'
 assert value['summary']['success']==1 and value['summary']['processing']==0
 assert_one_submission()
 with store._connect() as conn:
  actual=[list(r) for r in conn.execute('SELECT order_id,amount,status,expires_at FROM orders ORDER BY order_id')]
 assert actual==expected['financial'], 'Research completion must not mutate money or paid duration'


async def run(case,c):
 global HISTORY_MODE,NOW,MODE
 if PHASE=='start':
  if case=='quota_denial':
   async def last_quota(account_id):
    quota_service.ingest(account_id,{'limits_progress':[{'feature_name':'deep_research','remaining':1,
      'reset_after':datetime.fromtimestamp(NOW+2592000,timezone.utc).isoformat()}]},now=NOW)
    return quota_service.account_view(account_id,now=NOW)
   quota_service._fetch=last_quota
   await start(c)
   n=len(calls())
   snapshot=store.get_account(TOKEN)['status']
   for message_id,expected in [('quota-research-message',409),('another-research-message',429)]:
    response=await c.post(CHAT+'/backend-api/conversation',headers={'origin':CHAT},json={
      'model':'gpt-5-6-thinking','system_hints':['plugin:connector_openai_deep_research'],
      'messages':[{'id':message_id,'author':{'role':'user'},'content':{'content_type':'text','parts':['Synthetic research request']}}]})
    assert response.status_code==expected,(response.status_code,response.text)
   assert len(calls())==n,'Local duplicate/exhausted denial must never submit upstream'
   assert store.get_account(TOKEN)['status']==snapshot,'Local quota denial must not poison account health'
   MODE='success'
   response=await c.post(CHAT+'/backend-api/conversation',headers={'origin':CHAT},json={'model':'gpt-5-6-thinking',
     'messages':[{'id':'ordinary-after-quota','author':{'role':'user'},'content':{'content_type':'text','parts':['hello']}}]})
   assert response.status_code==200,(response.status_code,response.text)
   assert len(SUBMISSIONS)==2,'Ordinary Chat must remain available after research exhaustion'
   return
  await start(c,ordinary=case=='ordinary_control')
  if case=='stopped_after_start':
   HISTORY_MODE='stopped'
   await read_research(c)
   record,_=await row(c)
   assert record['outcome']=='cancelled'
   with store._connect() as conn:
    assert conn.execute('SELECT state FROM feature_quota_reservations WHERE request_id=?',(record['request_id'],)).fetchone()==('consumed',)
   assert_one_submission()
   return
  if case in ('ordinary_control','initial_processing_control','restart_runner','restart_browser'):
   return
  if case in ('foreign_owner','foreign_account'):
   await foreign_read(c,case)
  elif case.startswith('invalid_'):
   HISTORY_MODE=case.removeprefix('invalid_')
   before,_=await row(c)
   await read_research(c)
   after,_=await row(c)
   assert after==before, 'Untrusted/mismatched/incomplete report must not finish paid usage'
   HISTORY_MODE='valid'
  await read_research(c)
  await same_request_success(c)
  for _ in range(3):
   await read_research(c)
  await same_request_success(c)
  return
 if PHASE=='resume':
  assert SUBMISSIONS==[], 'Fresh process must not retain in-memory generation state'
  before,_=await row(c)
  expected=json.loads(STATE_FILE.read_text())
  assert before['request_id']==expected['request_id'] and before['outcome']=='processing'
  NOW+=240
  if case=='restart_runner':
   await runner.run_once(now=NOW)
   assert any(v['phase']=='resume' and v['method']=='GET' and v['path']=='/backend-api/conversations/'+PARENT for v in calls()), 'Existing recovery runner must discover and read durable paid parent linkage after process restart'
  else:
   await enter(c)
   await read_research(c)
  await same_request_success(c)
  await runner.run_once(now=NOW+1)
  await enter(c)
  await read_research(c)
  await same_request_success(c)
  return
 raise AssertionError('Unknown phase')


async def foreign_read(c,case):
 # Real second paid entitlement/session; same account tests owner mismatch,
 # distinct Pro account tests account/entitlement isolation for the same user.
 name='other' if case=='foreign_owner' else 'paid'
 plan='plus-shared-1d' if case=='foreign_owner' else 'pro-shared-1d'
 origin=CHAT if case=='foreign_owner' else 'https://pro.chatshare.test'
 tier='plus' if case=='foreign_owner' else 'pro'
 if case=='foreign_account':
  store.upsert_account('synthetic-pro-token',plan_type='pro',status='healthy')
  prepared_memory_off('synthetic-pro-token',now=NOW)
  async def both(token):
   assert token in (TOKEN,'synthetic-pro-token')
   return 'synthetic-private-access-token'
  rp.verify_token=both
 amount=plans.plan_detail(plan)['price']
 store.create_order('foreign-order',USERS[name][0],plan,str(amount),payment_provider='epay',currency='CNY')
 assert store.settle_verified_payment(payment.VerifiedPaymentReceipt(order_id='foreign-order',provider='epay',transaction_id='foreign-txn',amount_minor=int(amount*100),currency='CNY',paid_at=NOW,time_source='provider_callback'),now=NOW)
 eid=next(e['entitlement_id'] for e in entitlement_store.list_user_entitlements(USERS[name][0],NOW)['entitlements'] if e['tier']==tier)
 assert entitlement_store.activate_entitlement(USERS[name][0],eid,NOW)['status']=='active'
 # The additional legitimate purchase is outside the immutable financial baseline.
 expected=json.loads(STATE_FILE.read_text())
 with store._connect() as conn:
  expected['financial']=[list(r) for r in conn.execute('SELECT order_id,amount,status,expires_at FROM orders ORDER BY order_id')]
 STATE_FILE.write_text(json.dumps(expected))
 before,_=await row(c)
 n=len(calls())
 await enter(c,name,eid,origin)
 response=await c.get(origin+'/backend-api/conversations/'+PARENT)
 assert response.status_code in (403,404),response.status_code
 assert len(calls())==n, 'Known foreign parent must not be fetched upstream'
 assert (await row(c))[0]==before
 await enter(c)
'''


def _program(stage):
    harness = HARNESS
    if stage == 'resume':
        begin = harness.index('for name,(email,seed) in USERS.items():')
        end = harness.index('\nimport importlib', begin)
        restore = '''AID=store.get_account(TOKEN)['account_id']
EID=entitlement_store.list_user_entitlements(USERS['paid'][0],NOW)['entitlements'][0]['entitlement_id']
OWNER=chat_access.ChatAccess(store.get_user_auth(USERS['paid'][0])['user_id'],EID,'plus',AID,1).owner
'''
        harness = harness[:begin] + restore + harness[end:]
    return harness + EXTRA + '''
async def main():
 async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app,raise_app_exceptions=False),follow_redirects=False) as client:
  await run(sys.argv[1],client)
 print('PAID_RESEARCH_RESULT=passed')
asyncio.run(main())
'''


def _run(tmp_path, case, stage):
    program = _program(stage)
    if case.startswith('pro_'):
        program, case = program.replace('plus', 'pro'), case[4:]
    result = subprocess.run([sys.executable, '-c', program, case, stage], cwd=tmp_path,
        env={**os.environ, 'PYTHONPATH':str(ROOT)+os.pathsep+str(ROOT/'tests'),
             'PYTHON_DOTENV_DISABLED':'1', 'ENABLE_GATEWAY':'true', 'ENABLE_ANTIBAN':'false',
             'ENABLE_SESSION_STICKY':'false', 'SCHEDULED_REFRESH':'false', 'ENABLE_LIMIT':'false',
             'HISTORY_DISABLED':'false', 'CHAT_WEBSITE_ORIGIN':'https://chatshare.test',
             'CHAT_PLUS_ORIGIN':'https://plus.chatshare.test', 'CHAT_PRO_ORIGIN':'https://pro.chatshare.test',
             'CHATGPT_BASE_URL':'http://usage-upstream.test', 'ADMIN_PASSWORD':'test-admin-password',
             'API_PREFIX':'', 'APP_ENV':'test', 'USER_SESSION_SECRET':'synthetic-usage-signing-secret',
             'FLEET_MAX_SHARED_SEEDS_PER_ACCOUNT':'3', 'FLEET_DB_PATH':str(tmp_path/'fleet.db'), 'SESSION_DB_PATH':str(tmp_path/'sessions.db'),
             'RESEARCH_FIXTURE':str(ROOT/'tests/fixtures/research_widget_lifecycle.json')},
        capture_output=True,text=True,timeout=30)
    assert result.returncode == 0, result.stdout[-1000:]+result.stderr[-4500:]
    assert 'PAID_RESEARCH_RESULT=passed' in result.stdout


@pytest.mark.parametrize('case', ['ordinary_control','initial_processing_control','browser_report',
    'restart_runner','restart_browser','invalid_wrong_parent','invalid_wrong_tool','invalid_wrong_session',
    'invalid_running','invalid_hidden_report','invalid_failed_report','invalid_http_error',
    'foreign_owner','foreign_account','quota_denial','stopped_after_start','pro_quota_denial','pro_stopped_after_start','pro_restart_runner'])
def test_tc_014_paid_research_converges_without_another_task(tmp_path,case):
    for name in ('templates','static'):
        (tmp_path/name).symlink_to(ROOT/name,target_is_directory=True)
    (tmp_path/'version.txt').write_text('1.8.8-test\n')
    (tmp_path/'data').mkdir()
    _run(tmp_path,case,'start')
    if case in ('restart_runner','restart_browser','pro_restart_runner'):
        _run(tmp_path,case,'resume')
