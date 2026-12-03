"""Observed bound research subscribe capabilities use the authenticated Chat relay.

Response field shape comes from research-control-sanitized.json. All values are
synthetic. Real full app, SQLite research linkage, chat sessions and WebSocket
authorization run; only external HTTP/socket transports are replaced.
"""
import os
from pathlib import Path
import subprocess
import sys

import pytest
from test_tc_007_chat_ws import WS_HARNESS

ROOT = Path(__file__).resolve().parents[3]
HARNESS = WS_HARNESS.split('async def run_ws(case):', 1)[0] + r'''
from gateway import chat_access
from utils import usage_details
UPSTREAM_URLS = {tier:'wss://ws.tc007-upstream.local/ws/synthetic-'+tier+
                 '?capability=upstream-ws-secret-'+tier for tier in HOSTS}
PARENTS = {'plus':'11111111-1111-4111-8111-111111111111', 'pro':'22222222-2222-4222-8222-222222222222'}
TOOLS = {'plus':'33333333-3333-4333-8333-333333333333', 'pro':'44444444-4444-4444-8444-444444444444'}
CONTROL = '/backend-api/ecosystem/call_mcp'
for tier in HOSTS:
    chat_context = chat_sessions.authorize_session(sessions[tier], HOSTS[tier], now=clock[0])
    owner = chat_access.ChatAccess(**chat_context).owner
    store.upsert_conversation(PARENTS[tier],owner,chat_context['account_id'],'Synthetic research','1','1')
    rid = usage_details.start(user_id=chat_context['user_id'],entitlement_id=chat_context['entitlement_id'],
        account_id=chat_context['account_id'],generation=chat_context['generation'],generation_kind='research',now=clock[0])
    usage_details.bind_research(rid,conversation_id=PARENTS[tier],tool_message_id=TOOLS[tier],upstream_task_id='synthetic-session-'+tier)

remote_base = Client.request
malicious = None
QUOTED = 'wss://ws.chatgpt.com/ws/quoted?capability=quoted-example'
async def research_control_http(self, method, url, **kwargs):
    response = await remote_base(self,method,url,**kwargs)
    if httpx.URL(url).path in (CONTROL,'/backend-api/settings/user'):
        tier=calls[-1]['tier']
        capability=malicious or UPSTREAM_URLS[tier]
        response.body=json.dumps({'_meta':{'websocket_url':capability},
            'meta':{'websocket_url':capability}, 'content':[{'type':'text','text':'Quoted '+QUOTED,
                'websocket_url':QUOTED}], 'structuredContent':{'websocket_url':QUOTED},
            'isError':False,'result':'synthetic'}).encode()
    return response
Client.request=research_control_http

async def subscribe(client,tier='plus',wrong_tool=False):
    body={'app_uri':'connectors://connector_openai_deep_research','method':'tools/call',
        'params':{'name':'subscribe','arguments':{}}, 'conversation_id':PARENTS[tier],
        'message_id':'55555555-5555-4555-8555-555555555555' if wrong_tool else TOOLS[tier]}
    return await client.post(ORIGINS[tier]+CONTROL,json=body,
        headers={'cookie':COOKIE+'='+sessions[tier],'origin':ORIGINS[tier]})

def relay_urls(response,tier):
    assert response.status_code==200,(response.status_code,response.text)
    urls=[response.json()[field]['websocket_url'] for field in ('_meta','meta')]
    for url in urls:
        parts=urlsplit(url)
        assert parts.scheme=='wss' and parts.netloc==HOSTS[tier], 'Control socket bypasses authenticated mirror relay'
        assert '/ref/' in parts.path and not parts.query
        assert 'upstream-ws-secret' not in url and sessions[tier] not in url
        reference=parts.path.rsplit('/',1)[-1]
        assert chat_sessions.resolve_socket_reference(reference,sessions[tier],HOSTS[tier])==UPSTREAM_URLS[tier]
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM chat_socket_refs').fetchone()[0] >= 1
    return urls

async def run_control(case):
    global malicious
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app,raise_app_exceptions=False)) as client:
            tier='pro' if case=='pro_roundtrip' else 'plus'
            if case=='skip_sleep':
                body={'app_uri':'connectors://connector_openai_deep_research','method':'tools/call',
                    'params':{'name':'skip_sleep','arguments':{'session_id':'synthetic-session-plus'}},
                    'conversation_id':PARENTS['plus'],'message_id':TOOLS['plus']}
                async def start(payload):
                    return await client.post(ORIGINS['plus']+CONTROL,json=payload,
                        headers={'cookie':COOKIE+'='+sessions['plus'],'origin':ORIGINS['plus']})
                for _ in range(2):
                    before=len(calls)
                    response=await start(body)
                    assert response.status_code==200,(response.status_code,response.text)
                    assert len(calls)==before+1
                for field,value in [('session_id','synthetic-session-pro'),('extra','new task')]:
                    bad=json.loads(json.dumps(body))
                    bad['params']['arguments'][field]=value
                    before=len(calls)
                    response=await start(bad)
                    assert response.status_code in (403,404),response.text
                    assert len(calls)==before
            elif case=='unbound_tool':
                before=len(calls)
                response=await subscribe(client,wrong_tool=True)
                assert response.status_code in (403,404),response.text
                assert len(calls)==before
            elif case=='scope_control':
                response=await subscribe(client)
                assert response.status_code==200,response.text
                payload=response.json()
                assert payload['content']==[{'type':'text','text':'Quoted '+QUOTED,'websocket_url':QUOTED}]
                assert payload['structuredContent']=={'websocket_url':QUOTED}
                unrelated=await request(client,path='/backend-api/settings/user')
                assert unrelated.status_code==200,unrelated.text
                assert unrelated.json()['_meta']['websocket_url']==UPSTREAM_URLS['plus']
                assert unrelated.json()['meta']['websocket_url']==UPSTREAM_URLS['plus']
            elif case=='malicious_capability':
                for malicious in ('wss://attacker.test/ws?capability=synthetic',
                                  'wss://ws.tc007-upstream.local.attacker.test/ws?capability=synthetic'):
                    response=await subscribe(client)
                    assert response.status_code==502,'Untrusted control capability must fail closed'
                    assert malicious not in response.text
                with store._connect() as conn:
                    assert conn.execute('SELECT COUNT(*) FROM chat_socket_refs').fetchone()[0]==0
                assert not opened
            else:
                urls=relay_urls(await subscribe(client,tier),tier)
                if case in ('plus_roundtrip','pro_roundtrip'):
                    for url in urls:
                        socket=await BrowserSocket(url,sessions[tier]).accepted()
                        await socket.roundtrip()
                        assert opened[-1].url==UPSTREAM_URLS[tier]
                elif case in ('cross_host','cross_device'):
                    url,secret=urls[0],sessions[tier]
                    if case=='cross_host':
                        parts=urlsplit(url)
                        url=urlunsplit((parts.scheme,HOSTS['pro'],parts.path,parts.query,''))
                        secret=sessions['pro']
                    else:
                        secret=chat_session(tier,'website-device-two')
                    event=await BrowserSocket(url,secret).start()
                    assert event['type']=='websocket.close' and event['code']==1008,event
                    assert not opened
                elif case=='device_revoke':
                    socket=await BrowserSocket(urls[0],sessions[tier]).accepted()
                    await socket.roundtrip()
                    remote=opened[-1]
                    store.revoke_user_session(SID,email=EMAIL,now=clock[0])
                    await socket.send(CONNECT)
                    await expect_closed(socket)
                    assert remote.sent==[CONNECT], 'Revoked device command reached upstream'
                else:
                    raise AssertionError(case)
            assert all(call['path'] in (CONTROL,'/backend-api/settings/user') for call in calls), 'Control or reconnect generated another turn'
            with store._connect() as conn:
                assert conn.execute('SELECT COUNT(*) FROM trial_reservations').fetchone()[0]==0
                assert conn.execute("SELECT COUNT(*) FROM usage_details WHERE outcome<>'processing'").fetchone()[0]==0
        print(json.dumps({'case':case,'result':'passed'}),flush=True)
    finally:
        await asyncio.gather(*(socket.cleanup() for socket in sockets))
asyncio.run(run_control(sys.argv[1]))
'''


@pytest.mark.parametrize('case', ['skip_sleep','plus_roundtrip','pro_roundtrip','cross_host','cross_device',
                                   'device_revoke','scope_control','unbound_tool','malicious_capability'])
def test_bound_research_control_socket(tmp_path, case):
    (tmp_path/'data').mkdir()
    (tmp_path/'templates').symlink_to(ROOT/'templates',target_is_directory=True)
    (tmp_path/'version.txt').write_text('test')
    result=subprocess.run([sys.executable,'-c',HARNESS,case],cwd=tmp_path,
        env={**os.environ,'PYTHONPATH':str(ROOT),'PYTHON_DOTENV_DISABLED':'1',
             'FLEET_DB_PATH':str(tmp_path/'fleet.db'),'SESSION_DB_PATH':str(tmp_path/'sessions.db'),
             'ENABLE_GATEWAY':'true','CHAT_WEBSITE_ORIGIN':'https://chatshare.test',
             'CHAT_PLUS_ORIGIN':'https://plus.chatshare.test','CHAT_PRO_ORIGIN':'https://pro.chatshare.test',
             'CHATGPT_BASE_URL':'http://tc007-upstream.local','ENABLE_ANTIBAN':'false',
             'ENABLE_LIMIT':'false','NO_SENTINEL':'false'},capture_output=True,text=True,timeout=25)
    assert result.returncode==0,result.stdout[-1500:]+result.stderr[-2200:]
    assert '"result": "passed"' in result.stdout
