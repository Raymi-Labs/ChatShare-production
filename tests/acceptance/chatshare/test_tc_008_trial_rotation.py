"""TC008: a request authorized by stable account ID survives ST rotation.

Reuses the four-hop Chat-host ASGI fixture. Session renewal goes through the real
maintenance lease/atomic rotation; only remote session and generation responses
are synthetic. No alias lookup or admission/auth helper is replaced.
"""
import os
from pathlib import Path
import subprocess
import sys

import pytest

from test_tc_008_trial_host import TRIAL_HARNESS

ROOT = Path(__file__).resolve().parents[3]
HARNESS = TRIAL_HARNESS.rsplit('asyncio.run(run_trial(sys.argv[1]))', 1)[0] + r'''
from chatgpt import refreshToken
from gateway import chat_access, generation
from fastapi import HTTPException
from starlette.requests import Request

OLD=TOKENS['plus']
NEW='sess-synthetic-rotated-plus-session'
PRIVATE.append(NEW)
AID=store.get_account(OLD)['account_id']
session_calls=[]
identity_calls=[]

class SessionReply:
    status_code=200
    headers={'content-type':'application/json'}
    cookies={refreshToken.NEXTAUTH_COOKIE_NAME:NEW.removeprefix('sess-')}
    text=json.dumps({'accessToken':ACCESS['plus']})

class SessionClient:
    def __init__(self,**kwargs): pass
    async def get(self,url,**kwargs):
        assert url=='https://chatgpt.com/api/auth/session'
        assert kwargs['headers']['Cookie']=='__Secure-next-auth.session-token='+OLD.removeprefix('sess-')
        session_calls.append(url)
        return SessionReply()
    async def close(self): pass

refreshToken.Client=SessionClient
original_verify=verify
rotate_on_verify=True

async def renewing_verify(token):
    if token==OLD and rotate_on_verify:
        return await refreshToken.sess2ac(token,force_refresh=True)
    if token==NEW:
        return ACCESS['plus']
    return await original_verify(token)

async def observed_frontend(token,access,fp,**kwargs):
    identity_calls.append(('frontend',token))
    # Synthetic upstream HTML is identical before/after rotation. This adapter
    # does not resolve database identity: admission still uses real store code.
    return context(OLD if token==NEW else token,access)

def observed_fp(token):
    identity_calls.append(('fingerprint',token))
    return {}

def observed_cookie(token,*args):
    identity_calls.append(('cookie',token))
    return {}

fc.verify_token=renewing_verify
fc.refresh_cached_frontend=observed_frontend
fc.get_fp=observed_fp
fc.get_session_cookie=observed_cookie
fc._sentinel_cache[NEW]=dict(fc._sentinel_cache[OLD])

def account_current():
    row=store.get_account_snapshot(account_id=AID)
    assert row and row['token']==NEW
    assert store.get_account(OLD) is None, 'Rotation must not resurrect an old credential alias'
    return row

def fake_request():
    request=Request({'type':'http','method':'POST','path':'/backend-api/f/conversation',
                     'headers':[], 'query_string':b'', 'scheme':'https','server':('plus.chatshare.test',443)})
    request._body=json.dumps({'model':'gpt-5-6-thinking','messages':[]}).encode()
    return request

async def run_rotation(case):
    global mode,rotate_on_verify
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app,raise_app_exceptions=False),follow_redirects=False) as client:
        secret=await enter(client)
        authorization=chat_sessions.authorize_session(secret,HOSTS['plus'],now=clock[0])
        assert authorization['account_id']==AID
        before=formal_inventory()
        if case in ('success','failure','no_rotation'):
            rotate_on_verify=case!='no_rotation'
            mode='failure' if case=='failure' else 'chat'
            result=await generate(client,secret)
            if rotate_on_verify:
                account_current()
                assert len(session_calls)==1
            assert result.status_code==200,(result.status_code,result.text)
            assert len(submissions)==1,'One admitted turn must produce exactly one upstream submission'
            balance(0 if case=='failure' else 1,0)
            attempts=experience_tasks.list_tasks(seed=SEED)
            assert len(attempts)==1 and attempts[0].account_id==AID
            assert attempts[0].submission_count==1
            assert attempts[0].settlement==('released' if case=='failure' else 'settled')
            assert not experience_tasks.finish_delivery(attempts[0].attempt_id,complete=True,now=clock[0])
            balance(0 if case=='failure' else 1,0)
            if rotate_on_verify:
                account_current()
                assert len(session_calls)==1
                assert chat_sessions.authorize_session(secret,HOSTS['plus'],now=clock[0])['account_id']==AID
            else:
                assert not session_calls
        elif case=='context_rebind':
            token=chat_access._current.set(chat_access.ChatAccess(**authorization))
            try:
                await fc._upstream_context(fake_request(),OLD,'http://tc007-upstream.local')
            finally:
                chat_access._current.reset(token)
            account_current()
            assert len(session_calls)==1
            assert {kind for kind,key in identity_calls}=={'fingerprint','frontend','cookie'}
            assert all(key==NEW for kind,key in identity_calls), identity_calls
            balance(0,0)
        elif case in ('wrong_account','wrong_tier','unhealthy','unknown_credential','no_context_old_key'):
            await refreshToken.sess2ac(OLD,force_refresh=True)
            account_current()
            supplied=NEW
            if case=='wrong_account':
                supplied='sess-other-healthy-account'
                store.upsert_account(supplied,plan_type='plus',status='healthy')
                store.set_memory_policy(supplied,{'status':'ok','reason':'ok','settings':{'sunshine':False,'moonshine':False}},clock[0])
            elif case=='wrong_tier':
                store.upsert_account(NEW,plan_type='pro')
            elif case=='unhealthy':
                store.upsert_account(NEW,status='unhealthy')
            elif case=='unknown_credential':
                supplied='sess-unrecognized-request-token'
            else:
                supplied=OLD
            token=chat_access._current.set(None if case=='no_context_old_key' else chat_access.ChatAccess(**authorization))
            req=fake_request()
            denied=False
            try:
                await generation.admit_generation(req,supplied,SEED)
            except HTTPException as exc:
                assert exc.status_code in (401,402,403,409,503)
                denied=True
            finally:
                trial=getattr(req.state,'generation_trial',None)
                if trial:
                    trial.finish(False)
                ctx=getattr(req.state,'generation_admission',None)
                if ctx:
                    generation.guard.release_context(ctx)
                chat_access._current.reset(token)
            assert denied,'Unrelated or ineligible credentials cannot borrow the stable Chat identity'
            assert not experience_tasks.list_tasks(seed=SEED)
            assert not submissions
            assert store.get_account(OLD) is None
            balance(0,0)
        else:
            raise AssertionError(case)
        assert formal_inventory()==before,'Temporary trial admission must not allocate any formal Seat'
    print(json.dumps({'case':case,'result':'passed','session_refreshes':len(session_calls),'submissions':len(submissions)}),flush=True)

asyncio.run(run_rotation(sys.argv[1]))
'''


@pytest.mark.parametrize('case', ['success','failure','no_rotation','context_rebind',
                                 'wrong_account','wrong_tier','unhealthy','unknown_credential','no_context_old_key'])
def test_trial_admission_and_upstream_context_survive_only_authorized_rotation(tmp_path,case):
    (tmp_path/'templates').symlink_to(ROOT/'templates',target_is_directory=True)
    (tmp_path/'static').symlink_to(ROOT/'static',target_is_directory=True)
    (tmp_path/'version.txt').write_text('1.8.8-test\n')
    result=subprocess.run([sys.executable,'-c',HARNESS,case],cwd=tmp_path,
        env={**os.environ,'PYTHONPATH':str(ROOT),'PYTHON_DOTENV_DISABLED':'1',
             'FLEET_DB_PATH':str(tmp_path/'fleet.db'),'SESSION_DB_PATH':str(tmp_path/'sessions.db'),
             'ENABLE_GATEWAY':'true','CHAT_WEBSITE_ORIGIN':'https://chatshare.test',
             'CHAT_PLUS_ORIGIN':'https://plus.chatshare.test','CHAT_PRO_ORIGIN':'https://pro.chatshare.test',
             'CHATGPT_BASE_URL':'http://tc007-upstream.local','USER_SESSION_SECRET':'synthetic-rotation-test-key',
             'ENABLE_ANTIBAN':'false','ENABLE_LIMIT':'false','NO_SENTINEL':'false'},
        capture_output=True,text=True,timeout=25)
    assert result.returncode==0,result.stdout[-1200:]+result.stderr[-2200:]
    assert '"result": "passed"' in result.stdout
