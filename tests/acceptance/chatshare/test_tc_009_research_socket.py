"""TC009 measured research-history socket capability stays on the Chat host.

Real paid authorization, HTTP proxy, SQLite references and relay; only remote
HTTP/socket transport is synthetic. The nested SDK metadata shape was observed
in real parent history. Arbitrary quoted URLs in a report are not capabilities.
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
PARENTS = {'plus':'11111111-1111-4111-8111-111111111111', 'pro':'22222222-2222-4222-8222-222222222222'}
for tier in HOSTS:
    chat_context = chat_sessions.authorize_session(sessions[tier], HOSTS[tier], now=clock[0])
    owner = chat_access.ChatAccess(**chat_context).owner
    store.upsert_conversation(PARENTS[tier], owner, chat_context['account_id'], 'Synthetic research', '1', '1')

remote_base = Client.request
async def research_http(self, method, url, **kwargs):
    response = await remote_base(self, method, url, **kwargs)
    path = httpx.URL(url).path
    if path.startswith('/backend-api/conversations/'):
        tier = calls[-1]['tier']
        response.body = json.dumps({'messages':[{'id':'synthetic-tool', 'author':{'role':'tool'},
            'metadata':{'chatgpt_sdk':{'tool_response_metadata':{
                'websocket_url': UPSTREAM_URLS[tier],
                'async_task_conversation_id':'synthetic-research-session'}}},
            'content':{'parts':['quoted example '+UPSTREAM_URLS[tier]]}}]}).encode()
    return response
Client.request = research_http

async def run_research(case):
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app,raise_app_exceptions=False)) as client:
            tier = 'pro' if case == 'pro_roundtrip' else 'plus'
            response = await request(client,tier,path='/backend-api/conversations/'+PARENTS[tier]+'?num_turns=10')
            assert response.status_code == 200, (response.status_code,response.text)
            assert 'messages' in response.json(), (response.text, calls)
            message = response.json()['messages'][0]
            url = message['metadata']['chatgpt_sdk']['tool_response_metadata']['websocket_url']
            if case == 'quoted_url_control':
                assert message['content']['parts'][0] == 'quoted example '+UPSTREAM_URLS[tier]
            else:
                parsed = urlsplit(url)
                assert parsed.scheme == 'wss' and parsed.netloc == HOSTS[tier], 'Research socket bypasses mirror'
                assert 'upstream-ws-secret' not in url and sessions[tier] not in url
                assert message['id'] == 'synthetic-tool'
                assert message['metadata']['chatgpt_sdk']['tool_response_metadata']['async_task_conversation_id'] == 'synthetic-research-session'
                if case == 'cross_device':
                    second = chat_session(tier, 'website-device-two')
                    socket = BrowserSocket(url,second)
                    event = await socket.start()
                    assert event['type'] == 'websocket.close'
                    assert not opened
                elif case == 'revoke_after_connect':
                    socket = await BrowserSocket(url,sessions[tier]).accepted()
                    await socket.roundtrip()
                    store.revoke_user_session(SID, email=EMAIL, now=clock[0])
                    await expect_closed(socket,timeout=3)
                else:
                    socket = await BrowserSocket(url,sessions[tier]).accepted()
                    await socket.roundtrip()
                    assert opened[-1].url == UPSTREAM_URLS[tier]
                assert all(call['method']=='GET' for call in calls), 'Recovery caused generation'
        print(json.dumps({'result':'passed','case':case}))
    finally:
        for socket in sockets:
            await socket.cleanup()
asyncio.run(run_research(sys.argv[1]))
'''


@pytest.mark.parametrize('case', ['plus_roundtrip','pro_roundtrip','cross_device',
                                   'revoke_after_connect','quoted_url_control'])
def test_tc_009_nested_research_socket(tmp_path, case):
    (tmp_path / 'data').mkdir()
    (tmp_path / 'templates').symlink_to(ROOT / 'templates', target_is_directory=True)
    (tmp_path / 'version.txt').write_text('test')
    result = subprocess.run([sys.executable, '-c', HARNESS, case], cwd=tmp_path,
        env={**os.environ, 'PYTHONPATH':str(ROOT), 'PYTHON_DOTENV_DISABLED':'1',
             'FLEET_DB_PATH':str(tmp_path/'fleet.db'), 'SESSION_DB_PATH':str(tmp_path/'sessions.db'),
             'ENABLE_GATEWAY':'true', 'CHAT_WEBSITE_ORIGIN':'https://chatshare.test',
             'CHAT_PLUS_ORIGIN':'https://plus.chatshare.test', 'CHAT_PRO_ORIGIN':'https://pro.chatshare.test',
             'CHATGPT_BASE_URL':'http://tc007-upstream.local', 'ENABLE_ANTIBAN':'false',
             'ENABLE_LIMIT':'false', 'NO_SENTINEL':'false'}, capture_output=True,text=True,timeout=25)
    assert result.returncode == 0, result.stdout[-1500:] + result.stderr[-2200:]
    assert '"result": "passed"' in result.stdout
