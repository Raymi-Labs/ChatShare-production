"""TC009/018: observed research iframe Origin may use its parent's issued relay.

Full ASGI handshake, persistent paid sessions/research linkage, opaque refs and
bidirectional production pump run. Only external HTTP/WS transports are fake.
The observed origin is the exact deep-research connector on the same tier and
configured HTTPS port; this does not authorize arbitrary same-site subdomains.
"""
import os
from pathlib import Path
import subprocess
import sys

import pytest

from test_tc_009_control_socket import HARNESS as CONTROL_HARNESS

ROOT = Path(__file__).resolve().parents[3]
HARNESS = CONTROL_HARNESS.split('async def run_control(case):', 1)[0].replace(
    "HOSTS = {'plus': 'plus.chatshare.test', 'pro': 'pro.chatshare.test'}",
    "HOSTS = {'plus': 'plus.chatshare.test:8795', 'pro': 'pro.chatshare.test:8795'}",
) + r'''

RESEARCH_CONNECT=json.dumps([{'id':7,'command':{'type':'connect'}}])
RESEARCH_SUBSCRIBE=json.dumps([{'id':8,'command':{'type':'subscribe',
    'topic_id':'synthetic-authorized-research-topic','offset':'synthetic-offset'}}])

async def expect_echo(socket,frame):
    await socket.send(frame)
    event=await socket.event()
    assert event['type']=='websocket.send' and json.loads(event.get('text','null'))==json.loads(ACK),event

def connector_origin(tier):
    return 'https://connector-openai-deep-research.'+HOSTS[tier]

async def deny_socket(url,secret,origin,extra_origins=(),omit_origin=False):
    socket=BrowserSocket(url,secret,origin)
    if omit_origin:
        socket.scope['headers']=[(k,v) for k,v in socket.scope['headers'] if k!=b'origin']
    socket.scope['headers'].extend((b'origin',value.encode()) for value in extra_origins)
    before_http,before_ws=len(calls),len(opened)
    event=await socket.start()
    assert event['type']=='websocket.close' and event['code']==1008, event
    assert len(opened)==before_ws, 'Forbidden connector handshake opened an upstream connection'
    assert len(calls)==before_http, 'Forbidden connector handshake made an upstream HTTP request'

async def run_connector(case,tier):
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app,raise_app_exceptions=False)) as client:
            url=relay_urls(await subscribe(client,tier),tier)[0]
            if case in ('connector_roundtrip_revoke','parent_control'):
                origin=connector_origin(tier) if case=='connector_roundtrip_revoke' else ORIGINS[tier]
                socket=await BrowserSocket(url,sessions[tier],origin).accepted()
                await socket.roundtrip()
                remote=opened[-1]
                assert remote.url==UPSTREAM_URLS[tier] and remote.sent==[CONNECT]
                if case=='connector_roundtrip_revoke':
                    store.revoke_user_session(SID,email=EMAIL,now=clock[0])
                    await socket.send(CONNECT)
                    await expect_closed(socket)
                    assert remote.sent==[CONNECT], 'Revoked iframe command reached upstream'
                else:
                    await socket.roundtrip()
                    assert remote.sent==[CONNECT,CONNECT]
            elif case=='minimal_connect_revoke':
                socket=await BrowserSocket(url,sessions[tier],connector_origin(tier)).accepted()
                await expect_echo(socket,RESEARCH_CONNECT)
                remote=opened[-1]
                await expect_echo(socket,RESEARCH_SUBSCRIBE)
                assert remote.url==UPSTREAM_URLS[tier]
                assert remote.sent==[RESEARCH_CONNECT,RESEARCH_SUBSCRIBE]
                store.revoke_user_session(SID,email=EMAIL,now=clock[0])
                await socket.send(RESEARCH_SUBSCRIBE)
                await expect_closed(socket)
                assert remote.sent==[RESEARCH_CONNECT,RESEARCH_SUBSCRIBE], 'Revoked research command reached upstream'
            elif case=='malformed_connect_batch':
                bad_commands=[{}, {'presence':{'type':'presence','state':'foreground'}},
                    {'type':'connect','extra':True}, {'type':'connect','presence':None},
                    {'type':'connect','presence':{'type':'presence','state':'invalid'}},
                    {'type':'connect','presence':{'type':'presence','state':'foreground','model':'work'}},
                    {'type':'work'}, {'type':'generate'}, {'type':'connect','messages':[]}]
                for command in bad_commands:
                    socket=await BrowserSocket(url,sessions[tier],connector_origin(tier)).accepted()
                    # Existing valid frame first establishes that transport works;
                    # a later mixed batch must be rejected atomically.
                    await socket.roundtrip()
                    remote=opened[-1]
                    await socket.send(json.dumps(json.loads(CONNECT)+[{'id':9,'command':command}]))
                    await expect_closed(socket)
                    assert remote.sent==[CONNECT], 'Malformed mixed batch partially reached upstream'
                    await socket.cleanup()
            elif case=='origin_boundary':
                origin=connector_origin(tier)
                other='pro' if tier=='plus' else 'plus'
                forbidden=[
                    'https://connector-google-drive.'+HOSTS[tier],
                    'https://arbitrary.'+HOSTS[tier],
                    connector_origin(other),
                    origin.replace(':8795',':8796'),
                    origin.replace(':8795',''),
                    origin.replace('https://','http://'),
                    origin.replace('https://','wss://'),
                    origin.replace(':8795','.attacker.test:8795'),
                    'null',
                ]
                for denied_origin in forbidden:
                    await deny_socket(url,sessions[tier],denied_origin)
                await deny_socket(url,sessions[tier],origin,extra_origins=(origin,))
                await deny_socket(url,sessions[tier],origin,extra_origins=(ORIGINS[tier],))
                await deny_socket(url,sessions[tier],origin,omit_origin=True)
                assert not opened
            elif case=='session_reference_boundary':
                origin=connector_origin(tier)
                other='pro' if tier=='plus' else 'plus'
                parts=urlsplit(url)
                other_url=urlunsplit((parts.scheme,HOSTS[other],parts.path,'',''))
                await deny_socket(other_url,sessions[other],connector_origin(other))
                await deny_socket(url,chat_session(tier,'website-device-two'),origin)
                await deny_socket(url,sessions[other],origin)
                await deny_socket(url,'',origin)
                unknown=url.rsplit('/',1)[0]+'/unissued-synthetic-reference'
                await deny_socket(unknown,sessions[tier],origin)
                wrong_port=urlunsplit((parts.scheme,parts.netloc.replace(':8795',':8796'),parts.path,'',''))
                await deny_socket(wrong_port,sessions[tier],origin)
                assert not opened
            else:
                raise AssertionError(case)
            assert all(call['path']==CONTROL for call in calls), 'Socket flow must not generate a turn'
            with store._connect() as conn:
                assert conn.execute('SELECT COUNT(*) FROM trial_reservations').fetchone()[0]==0
                assert conn.execute("SELECT COUNT(*) FROM usage_details WHERE outcome<>'processing'").fetchone()[0]==0
        print(json.dumps({'case':case,'tier':tier,'result':'passed','upstream_connects':len(opened)}),flush=True)
    finally:
        await asyncio.gather(*(socket.cleanup() for socket in sockets))
asyncio.run(run_connector(sys.argv[1],sys.argv[2]))
'''


@pytest.mark.parametrize('case,tier', [
    ('connector_roundtrip_revoke', 'plus'),
    ('connector_roundtrip_revoke', 'pro'),
    ('minimal_connect_revoke', 'plus'),
    ('minimal_connect_revoke', 'pro'),
    ('malformed_connect_batch', 'plus'),
    ('parent_control', 'plus'),
    ('parent_control', 'pro'),
    ('origin_boundary', 'plus'),
    ('session_reference_boundary', 'plus'),
])
def test_research_connector_uses_only_its_authorized_parent_socket(tmp_path, case, tier):
    (tmp_path/'data').mkdir()
    (tmp_path/'templates').symlink_to(ROOT/'templates', target_is_directory=True)
    (tmp_path/'version.txt').write_text('test')
    result = subprocess.run([sys.executable, '-c', HARNESS, case, tier], cwd=tmp_path,
        env={**os.environ, 'PYTHONPATH':str(ROOT), 'PYTHON_DOTENV_DISABLED':'1',
             'FLEET_DB_PATH':str(tmp_path/'fleet.db'), 'SESSION_DB_PATH':str(tmp_path/'sessions.db'),
             'ENABLE_GATEWAY':'true', 'CHAT_WEBSITE_ORIGIN':'https://chatshare.test:8795',
             'CHAT_PLUS_ORIGIN':'https://plus.chatshare.test:8795',
             'CHAT_PRO_ORIGIN':'https://pro.chatshare.test:8795',
             'CHATGPT_BASE_URL':'http://tc007-upstream.local', 'ENABLE_ANTIBAN':'false',
             'ENABLE_LIMIT':'false', 'NO_SENTINEL':'false'},
        capture_output=True, text=True, timeout=25)
    assert result.returncode == 0, result.stdout[-1500:]+result.stderr[-2200:]
    assert '"result": "passed"' in result.stdout
