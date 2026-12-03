"""Paid Chat companion HTTP routes use the selected entitlement and durable history.

Shares the real ENABLE_GATEWAY app/SQLite/session fixture; only upstream token
verification and transport are synthetic. Sidebar reloads run in a new process
against the same SQLite files, so globals-only fixes cannot satisfy persistence.
This does not claim browser, WebSocket, trial or live-upstream evidence.
"""
import os
from pathlib import Path
import subprocess
import sys

import pytest

from test_tc_007_chat_gateway import HARNESS


ROOT = Path(__file__).resolve().parents[3]

COMPANIONS = HARNESS.rsplit("asyncio.run(run(sys.argv[1]))", 1)[0] + r'''
import subprocess
from gateway import account, chat_access

# This module holds a separate imported reference to the remote verifier.
account.verify_token = verify

OWNED = '11111111-1111-4111-8111-111111111111'
FOREIGN = '22222222-2222-4222-8222-222222222222'
GIZMO = '/g/g-example?_routes=routes/g.$gizmoId._index'

def selected(tier):
    context = chat_sessions.authorize_session(sessions[tier], HOSTS[tier], now=clock[0])
    assert context
    return chat_access.ChatAccess(**context)

def seed_history(tier='plus'):
    context = selected(tier)
    store.upsert_conversation(OWNED, context.owner, context.account_id,
                              'Before rename', str(clock[0]), str(clock[0]))
    store.upsert_conversation(FOREIGN, 'chat:another-customer', context.account_id,
                              'Other customer private title', str(clock[0]), str(clock[0]))
    assert not globals.conversation_map and not globals.seed_map
    return context

def durable_sidebar(tier='plus', suffix=''):
    # A fresh app interpreter, not a helper call or an in-memory projection.
    script = r"""
import asyncio, json, sys, time
time.time = lambda: 1800000000
import httpx, app
async def read():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app)) as client:
        response = await client.get(sys.argv[1], headers={'cookie':sys.argv[2]})
        assert response.status_code == 200, (response.status_code,response.text)
        print('SIDEBAR=' + json.dumps(response.json()),flush=True)
asyncio.run(read())
"""
    result = subprocess.run([sys.executable, '-c', script,
                             ORIGINS[tier] + '/backend-api/conversations' + suffix,
                             COOKIE + '=' + sessions[tier]],
                            capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stdout[-1000:] + result.stderr[-2000:]
    line = next(line for line in result.stdout.splitlines() if line.startswith('SIDEBAR='))
    return json.loads(line[len('SIDEBAR='):])['items']

async def mutate(client, conversation_id, payload, prefix='/backend-api'):
    return await client.patch(ORIGINS['plus'] + prefix + '/conversation/' + conversation_id,
                              headers={'cookie':COOKIE + '=' + sessions['plus'],
                                       'origin':ORIGINS['plus']}, json=payload)

async def companions(case):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app, raise_app_exceptions=False),
                                 follow_redirects=False) as client:
        if case.startswith('gizmo_'):
            kind = case.removeprefix('gizmo_')
            tier = kind if kind in HOSTS else 'plus'
            # GPT access is now exclusive-only; retain the identity projection oracle.
            with store._connect() as conn:
                conn.execute("UPDATE entitlement_seats SET density='solo'")
                conn.execute("UPDATE orders SET snapshot_density='solo',snapshot_seat_count=1")
                conn.commit()
            result = await request(client,tier,path=GIZMO,
                                   omit_cookie=kind=='missing_cookie',
                                   secret=sessions['pro'] if kind=='wrong_host' else None)
            if kind in HOSTS:
                assert result.status_code == 200, (result.status_code,result.text)
                assert result.headers['content-type'].startswith('text/x-script')
                payload = result.json()
                assert isinstance(payload,list) and 'routes/g.$gizmoId._index' in payload
                assert 'logged_in' in payload
                no_private(result)
                # Even the opaque cookie secret must remain cookie-only.
                assert sessions[tier] not in result.text
            else:
                denied(result,0)
        elif case.startswith('status_'):
            tier = case.removeprefix('status_')
            # Deliberately make the old permanent seed point at the other tier.
            other = 'pro' if tier=='plus' else 'plus'
            globals.seed_map[SEED] = {'token':TOKENS[other], 'plan_type':other}
            result = await request(client,tier,path='/api/account-status')
            assert result.status_code==200, (result.status_code,result.text)
            data=result.json()
            assert data['tier']==tier, data
            assert data['status']=='healthy', data
            assert data['identity']['plan_type']==tier, data
            no_private(result)
        elif case.startswith('switch_'):
            kind = case.removeprefix('switch_')
            tier = kind if kind in HOSTS else 'plus'
            if kind=='unhealthy':
                store.upsert_account(TOKENS[tier],plan_type=tier,status='unhealthy')
            with store._connect() as conn:
                before = conn.execute('SELECT * FROM entitlement_seats ORDER BY entitlement_id').fetchall()
            result=await request(client,tier,path='/api/switch-account',method='POST',origin=ORIGINS[tier])
            allowed = (401,403) if kind=='unhealthy' else (403,)
            assert result.status_code in allowed, (result.status_code,result.text)
            assert not calls, 'Denied account replacement reached upstream'
            assert not globals.seed_map, 'Paid self-switch created a legacy binding'
            with store._connect() as conn:
                after = conn.execute('SELECT * FROM entitlement_seats ORDER BY entitlement_id').fetchall()
            assert after==before, 'User replaced a paid seat without administrator confirmation'
            no_private(result)
        elif case.startswith('history_'):
            kind=case.removeprefix('history_')
            context=seed_history()
            baseline=await request(client,path='/backend-api/conversations')
            assert baseline.status_code==200, baseline.text
            assert [row['id'] for row in baseline.json()['items']]==[OWNED]
            assert not calls, 'Sidebar list must not fetch shared upstream history'
            if kind=='upstream_rejected':
                Response.status_code=500
                response=await mutate(client,OWNED,{'title':'Must not persist','is_visible':False})
                assert response.status_code==500, (response.status_code,response.text)
                rows=durable_sidebar()
                assert [(row['id'],row['title']) for row in rows]==[(OWNED,'Before rename')], rows
                assert store.list_seed_conversations(context.owner)[0]['title']=='Before rename'
                print(json.dumps({'case':case,'result':'passed','upstream_count':len(calls)}),flush=True)
                return
            payload={'title':{'title':'After rename'},'archive':{'is_archived':True},
                     'delete':{'is_visible':False}}[kind]
            response=await mutate(client,OWNED,payload)
            assert response.status_code==200, (response.status_code,response.text)
            assert len(calls)==1 and calls[0]['tier']=='plus' and calls[0]['method']=='PATCH'
            assert calls[0]['path']=='/backend-api/conversation/'+OWNED
            rows=durable_sidebar()
            if kind=='title':
                assert [(row['id'],row['title']) for row in rows]==[(OWNED,'After rename')], rows
                assert store.list_seed_conversations(context.owner)[0]['title']=='After rename'
            elif kind=='archive':
                assert rows==[], rows
                archived=durable_sidebar(suffix='?is_archived=true')
                assert [row['id'] for row in archived]==[OWNED], archived
                response=await mutate(client,OWNED,{'is_archived':False})
                assert response.status_code==200, response.text
                assert [row['id'] for row in durable_sidebar()]==[OWNED]
                assert durable_sidebar(suffix='?is_archived=true')==[]
            else:
                assert rows==[], rows
                response=await request(client,path='/backend-api/conversation/'+OWNED)
                assert response.status_code==404, (response.status_code,response.text)
                assert len(calls)==1, 'Deleted conversation remained accessible upstream'
            with store._connect() as conn:
                foreign=conn.execute('SELECT seed,title FROM conversations WHERE conv_id=?',(FOREIGN,)).fetchone()
            assert tuple(foreign)==('chat:another-customer','Other customer private title')
        elif case.startswith('foreign_'):
            seed_history()
            prefix='/backend-api' if case=='foreign_canonical' else '/backend-alt'
            response=await mutate(client,FOREIGN,{'is_visible':False},prefix)
            assert response.status_code==404, (response.status_code,response.text)
            assert not calls, 'Foreign conversation mutation reached upstream'
            with store._connect() as conn:
                assert conn.execute('SELECT title FROM conversations WHERE conv_id=?',(FOREIGN,)).fetchone()[0]=='Other customer private title'
            assert 'Other customer private title' not in response.text
        else:
            raise AssertionError(case)
    print(json.dumps({'case':case,'result':'passed','upstream_count':len(calls)}),flush=True)

asyncio.run(companions(sys.argv[1]))
'''


@pytest.mark.parametrize('case', [
    'gizmo_plus', 'gizmo_pro', 'gizmo_missing_cookie', 'gizmo_wrong_host',
    'status_plus', 'status_pro', 'switch_plus', 'switch_pro', 'switch_unhealthy',
    'history_title', 'history_archive', 'history_delete', 'history_upstream_rejected',
    'foreign_canonical', 'foreign_alias',
])
def test_tc_007_chat_companion_routes(tmp_path, case):
    (tmp_path / 'templates').symlink_to(ROOT / 'templates', target_is_directory=True)
    (tmp_path / 'static').symlink_to(ROOT / 'static', target_is_directory=True)
    (tmp_path / 'version.txt').write_text('1.8.8-test\n')
    result = subprocess.run([sys.executable, '-c', COMPANIONS, case], cwd=tmp_path,
                            env={**os.environ, 'PYTHONPATH':str(ROOT), 'PYTHON_DOTENV_DISABLED':'1',
                                 'FLEET_DB_PATH':str(tmp_path / 'fleet.db'),
                                 'SESSION_DB_PATH':str(tmp_path / 'sessions.db'),
                                 'ENABLE_GATEWAY':'true', 'CHAT_WEBSITE_ORIGIN':'https://chatshare.test',
                                 'CHAT_PLUS_ORIGIN':'https://plus.chatshare.test',
                                 'CHAT_PRO_ORIGIN':'https://pro.chatshare.test',
                                 'CHATGPT_BASE_URL':'http://tc007-upstream.local',
                                 'ENABLE_ANTIBAN':'false','ENABLE_LIMIT':'false','NO_SENTINEL':'false'},
                            capture_output=True,text=True,timeout=40)
    assert result.returncode == 0, result.stdout[-2000:] + result.stderr[-5000:]
    assert '"result": "passed"' in result.stdout
