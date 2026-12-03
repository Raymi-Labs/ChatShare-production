"""TC-007 full-app paid Chat WebSocket routing and device revocation.

Real SQLite, session exchange, app middleware and relay. Only the remote HTTP
adapter and curl AsyncSession's socket transport are synthetic. Commands use
the observed Celsius connect/presence envelope; no invented generation or
topic ownership protocol. Each subprocess has a 25-second hard bound.
"""
import os
from pathlib import Path
import subprocess
import sys

import pytest

from test_tc_007_chat_gateway import HARNESS


ROOT = Path(__file__).resolve().parents[3]

WS_HARNESS = HARNESS.rsplit("asyncio.run(run(sys.argv[1]))", 1)[0] + r'''
from contextlib import asynccontextmanager
from urllib.parse import urlsplit, urlunsplit
from gateway import ws_relay

CONNECT = json.dumps([{'id':1,'command':{'type':'connect',
    'presence':{'type':'presence','state':'foreground'}}}])
ACK = json.dumps([{'id':1,'type':'reply','reply':{'type':'connect','subscriptions':{}}}])
UPSTREAM_URLS = {tier:'wss://ws.tc007-upstream.local/p0/ws/user/private-'+tier+
                 '-user?verify=upstream-ws-secret-'+tier for tier in HOSTS}
PRIVATE += ['upstream-ws-secret-plus','upstream-ws-secret-pro']
opened, sockets = [], []

original_http_request = Client.request
async def remote_http(self, method, url, **kwargs):
    response = await original_http_request(self,method,url,**kwargs)
    if httpx.URL(url).path == '/backend-api/celsius/ws/user':
        response.body=json.dumps({'websocket_url':UPSTREAM_URLS[calls[-1]['tier']]}).encode()
    return response
Client.request = remote_http

class RemoteSocket:
    def __init__(self,url):
        self.url=url
        self.sent=[]
        self.incoming=asyncio.Queue()
    async def send_str(self,text):
        self.sent.append(text)
        await self.incoming.put(ACK.encode())
    async def recv(self,timeout=None):
        return await self.incoming.get(), 1
    async def close(self,*args,**kwargs):
        pass

class RemoteSession:
    def __init__(self,*args,**kwargs):
        pass
    async def __aenter__(self):
        return self
    async def __aexit__(self,*args):
        pass
    @asynccontextmanager
    async def ws_connect(self,url,**kwargs):
        assert url in UPSTREAM_URLS.values(), 'Client controlled upstream WebSocket destination'
        socket=RemoteSocket(url)
        opened.append(socket)
        yield socket

ws_relay.AsyncSession=RemoteSession

class BrowserSocket:
    def __init__(self,url,secret,origin=None):
        parts=urlsplit(url)
        self.incoming=asyncio.Queue()
        self.outgoing=asyncio.Queue()
        headers=[(b'host',parts.netloc.encode()),
                 (b'origin',(origin or 'https://'+parts.netloc).encode())]
        if secret:
            headers.append((b'cookie',(COOKIE+'='+secret).encode()))
        self.scope={'type':'websocket','asgi':{'version':'3.0','spec_version':'2.3'},
                    'scheme':parts.scheme,'path':parts.path,'raw_path':parts.path.encode(),
                    'query_string':parts.query.encode(),'root_path':'','headers':headers,
                    'client':('127.0.0.1',45000),'server':(parts.hostname,443),'subprotocols':[]}
        self.task=None
        sockets.append(self)
    async def start(self):
        await self.incoming.put({'type':'websocket.connect'})
        self.task=asyncio.create_task(app.app(self.scope,self.incoming.get,self.outgoing.put))
        return await self.event()
    async def event(self,timeout=2):
        return await asyncio.wait_for(self.outgoing.get(),timeout)
    async def send(self,text):
        await self.incoming.put({'type':'websocket.receive','text':text})
    async def accepted(self):
        result=await self.start()
        assert result['type']=='websocket.accept', ('Valid paid Chat socket rejected',result)
        return self
    async def roundtrip(self):
        await self.send(CONNECT)
        event=await self.event()
        assert event['type']=='websocket.send' and json.loads(event.get('text','null'))==json.loads(ACK),event
    async def cleanup(self):
        if self.task is None:
            return
        await self.incoming.put({'type':'websocket.disconnect','code':1000})
        try:
            await asyncio.wait_for(self.task,1)
        except (TimeoutError,asyncio.CancelledError):
            self.task.cancel()
            await asyncio.gather(self.task,return_exceptions=True)

async def advertise(client,tier='plus',secret=None):
    response=await request(client,tier,path='/backend-api/celsius/ws/user',secret=secret)
    assert response.status_code==200, (response.status_code,response.text)
    url=response.json()['websocket_url']
    parsed=urlsplit(url)
    assert parsed.scheme=='wss' and parsed.netloc==HOSTS[tier],url
    return url,response

async def connected(client,tier='plus',secret=None):
    url,_=await advertise(client,tier,secret)
    socket=await BrowserSocket(url,secret or sessions[tier]).accepted()
    await socket.roundtrip()
    assert opened[-1].url==UPSTREAM_URLS[tier]
    assert opened[-1].sent==[CONNECT]
    return socket,opened[-1]

async def expect_closed(socket,timeout=2):
    event=await socket.event(timeout)
    assert event['type']=='websocket.close', ('Revoked/forbidden socket still delivered data',event)

async def run_ws(case):
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app.app,raise_app_exceptions=False)) as client:
            if case.startswith('url_private_'):
                tier=case.removeprefix('url_private_')
                url,response=await advertise(client,tier)
                no_private(response)
                assert sessions[tier] not in url, 'Opaque cookie secret escaped into URL'
                assert 'tc007-upstream.local' not in url
            elif case.startswith('roundtrip_'):
                tier=case.removeprefix('roundtrip_')
                socket,remote=await connected(client,tier)
                await socket.roundtrip()
                assert remote.sent==[CONNECT,CONNECT]
                await socket.cleanup()
                await connected(client,tier)
                assert all(call['method']=='GET' for call in calls), 'Socket reconnect submitted a generation'
            elif case in ('missing_cookie','cross_host','cross_device','unissued_url','forged_origin'):
                url,_=await advertise(client)
                secret=sessions['plus']
                origin=None
                if case=='missing_cookie':
                    secret=''
                elif case=='cross_host':
                    parts=urlsplit(url)
                    url=urlunsplit((parts.scheme,HOSTS['pro'],parts.path,parts.query,''))
                    secret=sessions['pro']
                elif case=='cross_device':
                    secret=chat_session('plus','website-device-two')
                elif case=='unissued_url':
                    url='wss://'+HOSTS['plus']+ws_relay.RELAY_PATH_PREFIX+'/p0/ws/user/attacker?verify=forged&url=wss://attacker.test/'
                else:
                    origin='https://attacker.test'
                before=len(opened)
                socket=BrowserSocket(url,secret,origin)
                event=await socket.start()
                assert event['type']=='websocket.close' and event['code']==1008,event
                assert len(opened)==before, 'Invalid socket reached upstream'
            elif case.startswith('revoke_'):
                kind=case.removeprefix('revoke_')
                socket,remote=await connected(client)
                store.revoke_user_session(SID,email=EMAIL,now=clock[0])
                started=time.monotonic()
                if kind=='client':
                    await socket.send(CONNECT)
                elif kind=='upstream':
                    await remote.incoming.put(b'{"must_not_reach_revoked_browser":true}')
                await expect_closed(socket,5.5 if kind=='idle' else 2)
                assert time.monotonic()-started<=5.5
                assert remote.sent==[CONNECT], 'Client message forwarded after device revocation'
            elif case=='other_device_survives':
                other_secret=chat_session('plus','website-device-two')
                one,remote=await connected(client)
                two,other_remote=await connected(client,secret=other_secret)
                store.revoke_user_session(SID,email=EMAIL,now=clock[0])
                await one.send(CONNECT)
                await expect_closed(one)
                await two.roundtrip()
                assert remote.sent==[CONNECT]
                assert other_remote.sent==[CONNECT,CONNECT]
            elif case in ('plus_expired','plus_generation_changed','plus_unhealthy'):
                plus,plus_remote=await connected(client,'plus')
                pro,pro_remote=await connected(client,'pro')
                with store._connect() as conn:
                    if case=='plus_expired':
                        conn.execute('UPDATE orders SET expires_at=? WHERE order_id=?',(clock[0],'paid-plus'))
                    elif case=='plus_generation_changed':
                        conn.execute('UPDATE entitlement_seats SET generation=generation+1 WHERE entitlement_id=?',
                                     (entitlements['plus']['entitlement_id'],))
                    else:
                        conn.execute('UPDATE accounts SET status=? WHERE token=?',('unhealthy',TOKENS['plus']))
                await plus.send(CONNECT)
                await expect_closed(plus)
                assert plus_remote.sent==[CONNECT]
                await pro.roundtrip()
                assert pro_remote.sent==[CONNECT,CONNECT]
            elif case in ('unknown_command','work_command','binary_command'):
                socket,remote=await connected(client)
                if case=='binary_command':
                    await socket.incoming.put({'type':'websocket.receive','bytes':b'opaque'})
                else:
                    command={'type':'unknown'} if case=='unknown_command' else {'type':'codex','prompt':'run work'}
                    await socket.send(json.dumps([{'id':2,'command':command}]))
                await expect_closed(socket)
                assert remote.sent==[CONNECT], 'Unsupported command reached upstream'
            else:
                raise AssertionError(case)
            assert all(call['method']=='GET' for call in calls), 'WS flow submitted a generation'
    finally:
        await asyncio.gather(*(socket.cleanup() for socket in sockets))
    assert all(call['method']=='GET' for call in calls), 'Socket disconnect submitted a generation'
    print(json.dumps({'case':case,'result':'passed','opened':len(opened)}),flush=True)

asyncio.run(run_ws(sys.argv[1]))
'''


@pytest.mark.parametrize('case', [
    'url_private_plus', 'url_private_pro', 'roundtrip_plus', 'roundtrip_pro',
    'missing_cookie', 'cross_host', 'cross_device', 'unissued_url', 'forged_origin',
    'revoke_client', 'revoke_upstream', 'revoke_idle', 'other_device_survives',
    'plus_expired', 'plus_generation_changed', 'plus_unhealthy',
    'unknown_command', 'work_command', 'binary_command',
])
def test_tc_007_full_app_chat_websocket(tmp_path, case):
    (tmp_path / 'templates').symlink_to(ROOT / 'templates', target_is_directory=True)
    (tmp_path / 'static').symlink_to(ROOT / 'static', target_is_directory=True)
    (tmp_path / 'version.txt').write_text('1.8.8-test\n')
    result = subprocess.run([sys.executable, '-c', WS_HARNESS, case], cwd=tmp_path,
                            env={**os.environ, 'PYTHONPATH':str(ROOT), 'PYTHON_DOTENV_DISABLED':'1',
                                 'FLEET_DB_PATH':str(tmp_path / 'fleet.db'),
                                 'SESSION_DB_PATH':str(tmp_path / 'sessions.db'),
                                 'ENABLE_GATEWAY':'true', 'CHAT_WEBSITE_ORIGIN':'https://chatshare.test',
                                 'CHAT_PLUS_ORIGIN':'https://plus.chatshare.test',
                                 'CHAT_PRO_ORIGIN':'https://pro.chatshare.test',
                                 'CHATGPT_BASE_URL':'http://tc007-upstream.local',
                                 'ENABLE_ANTIBAN':'false','ENABLE_LIMIT':'false','NO_SENTINEL':'false'},
                            capture_output=True,text=True,timeout=25)
    assert result.returncode==0, result.stdout[-1500:]+result.stderr[-2500:]
    assert '"result": "passed"' in result.stdout
