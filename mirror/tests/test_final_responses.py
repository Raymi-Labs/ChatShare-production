import json

import pytest
from mirror.capabilities import application

from tests.conftest import ACCOUNT, as_seat
from tests.final_harness import Upstream, setup


def capability(route, *, scope='public', codec='bytes', method='GET'):
    return dict(origin='chat', app=application('chat',route), method=method, route=route,
                resource_scope=scope, response_codec=codec, query_keys=[], body_schema={})


@pytest.mark.parametrize('prefix,mime', [(b'\x89PNG\r\n\x1a\n','image/png'), (b'%PDF-1.7','application/pdf'), (b'PK\x03\x04','application/zip')])
@pytest.mark.parametrize('status', [200,206])
async def test_authorized_binary_bytes_exact(monkeypatch,prefix,mime,status):
    pool,c,calls,replies=setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('file_own','A')
    body=prefix+b'\xff\x00\\u https://chatgpt.com/ __Secure-next-auth.session-token'
    replies['/backend-api/files/download/file_own']=Upstream(body,mime,status,[('content-range','bytes 0-2/3')])
    try:
        r=await c.get('/backend-api/files/download/file_own',headers=as_seat('A'))
        assert r.status_code==status and r.content==body
        n=len(calls)
        assert (await c.get('/backend-api/files/download/file_own',headers=as_seat('B'))).status_code==403
        assert len(calls)==n
    finally: await c.aclose(); await pool.aclose()


async def test_public_icon_no_credentials_and_large_body(monkeypatch):
    cap=capability('backend-api/apps/research/icon')
    pool,c,calls,replies=setup(monkeypatch, capabilities=(cap,))
    body=b'\x89PNG\r\n\x1a\n'+b'\xff\\u https://chatgpt.com/'*1100000
    replies['/'+cap['route']]=Upstream(body,'image/png')
    try:
        r=await c.get('/'+cap['route'])
        assert r.status_code==200 and r.content==body
        assert calls and all(gate is pool.public_gate and url!='refresh' for url,gate in calls)
    finally: await c.aclose(); await pool.aclose()


async def test_compressed_transport_entity_is_not_decoded_twice(monkeypatch):
    # curl's stream contract supplies decompressed entity bytes while preserving
    # upstream headers. The proxy must drop wire lengths/encoding before delivery.
    import gzip
    pool,c,calls,replies=setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('file_gzip','A')
    entity=b'%PDF-1.7\xff\\u https://chatgpt.com/'*1000
    wire=gzip.compress(entity)
    replies['/backend-api/files/download/file_gzip']=Upstream(gzip.decompress(wire),'application/pdf',200,
        [('content-encoding','gzip'),('content-length',str(len(wire)))])
    try:
        r=await c.get('/backend-api/files/download/file_gzip',headers=as_seat('A'))
        assert r.content==entity and r.status_code==200
        assert 'content-encoding' not in r.headers and 'content-length' not in r.headers
    finally: await c.aclose();await pool.aclose()


@pytest.mark.parametrize('method,status', [('HEAD',200),('GET',204),('GET',304)])
async def test_no_entity_bypasses_decoding(monkeypatch,method,status):
    pool,c,calls,replies=setup(monkeypatch)
    replies['/backend-api/me']=Upstream(b'\xff\\u','image/png',status)
    try:
        r=await c.request(method,'/backend-api/me',headers=as_seat('A'))
        assert r.status_code==status and r.content==b''
    finally: await c.aclose(); await pool.aclose()


async def test_binary_mime_cannot_exempt_private_json(monkeypatch,capsys):
    pool,c,calls,replies=setup(monkeypatch)
    replies['/api/auth/session']=Upstream(b'{"accessToken":"synthetic-secret","sessionToken":"private-session-fixture"}','image/png')
    try:
        r=await c.get('/api/auth/session',headers=as_seat('A'))
        assert b'synthetic-secret' not in r.content and b'private-session-fixture' not in r.content
        replies['/api/auth/session']=Upstream(b'\xff\\u','image/png')
        r=await c.get('/api/auth/session',headers=as_seat('A'))
        assert r.status_code==502
        logs=capsys.readouterr().out
        assert 'decode' in logs and r.headers['x-cs-trace'] in logs
        assert 'synthetic-secret' not in logs
    finally: await c.aclose(); await pool.aclose()


async def test_unknown_and_exact_capability_no_prefix_expansion(monkeypatch,capsys):
    # The third path used to be `backend-api/spaces/v2`; spaces reads are now
    # deliberately allowed for the attachment flow, so it is no longer an
    # unknown family. Any unlisted family still fails closed here.
    cap=capability('v1/initialize',codec='json',method='POST')
    pool,c,calls,replies=setup(monkeypatch,capabilities=(cap,))
    try:
        for path,method in [('v1/initialize/extra','POST'),('v1/initialize','GET'),('backend-api/unlisted/v2','GET')]:
            r=await c.request(method,'/'+path,headers=as_seat('A'))
            assert r.status_code==403 and not calls
        r=await c.post('/v1/initialize',json={},headers=as_seat('A'))
        assert r.status_code==200 and all(g is pool.public_gate for _,g in calls)
        logs=capsys.readouterr().out
        denied=[json.loads(line) for line in logs.splitlines() if json.loads(line)['evt']=='request.denied']
        assert len(denied)==3
        assert all(d['stage']=='policy' and d['reason']=='capability_denied' and d['origin_class']=='chat'
                   and d['host']=='mirror.test' and d['status']==403 and d['upstream_status']==0
                   and d['trace_id'] and d['route_template'] and d['method'] for d in denied)
        assert all(d['detail']!='[redacted]' and 'reason capability_denied' in d['detail'] for d in denied)
    finally: await c.aclose(); await pool.aclose()


async def test_a_sandbox_label_is_the_credential_free_sandbox(monkeypatch):
    # The sandbox is served through names this process does not enumerate:
    # `connector-openai-*.<our host>` and `mcp-app-<id>.<chat domain>` are
    # production examples. A label under our apex keeps that meaning, and the
    # public connection never carries an account's credentials. A host outside
    # the apex is refused outright instead (see test_n8).
    pool,c,calls,_=setup(monkeypatch)
    try:
        r=await c.get('/v1/initialize',headers={'Host':'connector-openai-foreign.mirror.test','Cookie':'__secure-next-auth.session-token=synthetic'})
        assert r.status_code==200 and calls
        assert all(gate is pool.public_gate and url!='refresh' for url,gate in calls)
    finally: await c.aclose(); await pool.aclose()


async def test_sandbox_connector_round_trip_is_credential_free(monkeypatch):
    """The research connector posts from the sandbox host back through us. It is
    a public application call: bytes pass through and no account credential is
    attached, even when the browser sends its seat cookie."""
    from mirror.upstream import Gate
    pool,c,calls,replies=setup(monkeypatch)
    seen=[]
    async def opening(self, *, method, url, headers, body, learn):
        seen.append((method,url,dict(headers)))
        return Upstream(b'{"ok":true}','application/json')
    monkeypatch.setattr(Gate,'open',opening)
    try:
        r=await c.post('/connector/roundtrip',json={'tool':'x'},
                       headers={'Host':'connector-openai-deep-research.mirror.test',
                                'Cookie':'__secure-next-auth.session-token=synthetic'})
        assert r.status_code==200 and r.json()=={'ok':True}
        assert seen and seen[0][0]=='POST'
        names={k.lower() for k in seen[0][2]}
        assert 'cookie' not in names and 'authorization' not in names
    finally: await c.aclose(); await pool.aclose()


async def test_capability_app_identity_must_match_route(monkeypatch):
    cap=capability('v1/initialize',codec='json',method='POST');cap['app']='unrelated-app'
    pool,c,calls,_=setup(monkeypatch,capabilities=(cap,))
    try:
        response=await c.post('/v1/initialize',json={},headers=as_seat('A'))
        assert response.status_code==403 and not calls
    finally: await c.aclose();await pool.aclose()


# A passenger with the correct Origin is not refused here: the account's own
# pubsub is what the deep-research widget connects to, and its leakage is closed
# downstream by per-conversation filtering (tests/test_ws.py). What this test
# pins is the origin gate that runs before any upstream connection.
@pytest.mark.parametrize('seat,origin,reason,configured_origin', [
 ('A','https://untrusted.test','websocket_origin_denied','http://mirror.test'),
 ('A','http://mirror.test','websocket_origin_denied',None),
 ('owner','http://mirror.test','websocket_origin_denied',None),
 ('owner','','websocket_origin_denied',None),
 ('owner','','websocket_origin_denied','http://mirror.test')])
async def test_websocket_rejects_before_upstream_and_logs_reason(monkeypatch,capsys,seat,origin,reason,configured_origin):
    from contextlib import asynccontextmanager
    from dataclasses import replace

    from mirror.app import create_app
    from mirror.upstream import Gate
    pool,c,calls,_=setup(monkeypatch)
    pool.template=replace(pool.template,public_origin=configured_origin)
    @asynccontextmanager
    async def opening_ws(gate, *args):
        calls.append(('ws',gate))
        raise AssertionError('unauthorized websocket reached transport')
        yield
    monkeypatch.setattr(Gate,'ws_connect',opening_ws)
    scope={'type':'websocket','path':'/p3/ws/user/private-id','raw_path':b'/p3/ws/user/private-id',
           'scheme':'ws','query_string':b'', 'root_path':'','server':('mirror.test',80),'client':('127.0.0.1',1234),
           'headers':[(b'host',b'mirror.test'),(b'origin',origin.encode()),
                      *[(k.lower().encode(),v.encode()) for k,v in as_seat(seat).items()]],'subprotocols':[]}
    sent=[]
    async def receive(): return {'type':'websocket.connect'}
    async def send(message): sent.append(message)
    try:
        await create_app(pool)(scope,receive,send)
        assert sent==[{'type':'websocket.close','code':4403,'reason':''}]
        assert not calls
        rows=[json.loads(x) for x in capsys.readouterr().out.splitlines()]
        assert any(r.get('reason')==reason and r['upstream_status']==0 and r['status']==403 for r in rows)
    finally: await c.aclose();await pool.aclose()


async def test_declared_object_sse_delivers_before_completion(monkeypatch):
    import asyncio

    from mirror.app import create_app
    cap=capability('backend-api/research/{conversation_id}/events',scope='conversation',codec='sse')
    pool,c,calls,replies=setup(monkeypatch,capabilities=(cap,))
    pool.ledger(ACCOUNT).claim('owned-conversation','A')
    delivered=asyncio.Event();finished=False
    class Slow(Upstream):
        async def stream(self):
            nonlocal finished
            yield b'data: {"progress":1}\n\n'
            await delivered.wait()
            finished=True
            yield b'data: [DONE]\n\n'
    path='/backend-api/research/owned-conversation/events'
    replies[path]=Slow(content_type='text/event-stream')
    scope={'type':'http','asgi':{'version':'3.0','spec_version':'2.4'},'http_version':'1.1','method':'GET',
           'path':path,'raw_path':path.encode(),'scheme':'http','query_string':b'','root_path':'',
           'server':('mirror.test',80),'client':('127.0.0.1',1234),
           'headers':[(b'host',b'mirror.test'),*[(k.lower().encode(),v.encode()) for k,v in as_seat('A').items()]]}
    sent=[]
    received_request=False
    async def receive():
        nonlocal received_request
        if not received_request:
            received_request=True
            return {'type':'http.request','body':b'','more_body':False}
        await asyncio.Event().wait()  # No disconnect; yield to the response producer.
    async def send(message):
        sent.append(message)
        if message['type']=='http.response.body' and not delivered.is_set():
            assert not finished and b'progress' in message['body']
            delivered.set()
    try:
        async with asyncio.timeout(2):await create_app(pool)(scope,receive,send)
        assert delivered.is_set() and finished and sent[0]['status']==200
        count=len(calls)
        assert (await c.get(path,headers=as_seat('B'))).status_code==403
        assert len(calls)==count
    finally:await c.aclose();await pool.aclose()


def test_other_event_streams_stay_streams():
    """The send is not the only event stream. `files/process_upload_stream`
    answers as `text/event-stream`, and treating it as JSON failed the upload
    with 502 in production (2026-10-18). Pin that observed route contract.
    """
    from mirror.capabilities import Codec, response_plan
    stream='backend-api/files/process_upload_stream'
    assert response_plan(stream,'POST',200,'text/event-stream') is Codec.SSE
    assert response_plan(stream,'POST',200,'application/json') is Codec.JSON


def test_private_json_cannot_choose_sse_by_mime():
    from mirror.capabilities import Codec, response_plan
    assert response_plan('api/auth/session','GET',200,'text/event-stream') is Codec.JSON


async def test_upload_processing_stream_round_trip(monkeypatch):
    pool,c,calls,replies=setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('file_upload','A')
    path='/backend-api/files/process_upload_stream'
    body=b'data: {"file_id":"file_upload","status":"ready"}\n\ndata: [DONE]\n\n'
    replies[path]=Upstream(body,'text/event-stream')
    try:
        r=await c.post(path,json={'file_id':'file_upload'},headers=as_seat('A'))
        assert r.status_code==200
        events=[line[6:] for line in r.text.splitlines() if line.startswith('data: ')]
        assert json.loads(events[0])=={'file_id':'file_upload','status':'ready'}
        assert events[1]=='[DONE]'
        count=len(calls)
        assert (await c.post(path,json={'file_id':'file_upload'},headers=as_seat('B'))).status_code==403
        assert len(calls)==count
    finally: await c.aclose();await pool.aclose()


async def test_upload_processing_json_lines_round_trip(monkeypatch):
    """Production uses JSON lines despite its text/event-stream MIME."""
    pool,c,calls,replies=setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('file_upload','A')
    path='/backend-api/files/process_upload_stream'
    rows=[{'file_id':'file_upload','status':state,'sessionToken':'upload-secret-canary'}
          for state in ('processing','processed','ready')]
    replies[path]=Upstream(b''.join(json.dumps(row).encode()+b'\n' for row in rows),'text/event-stream')
    try:
        r=await c.post(path,json={'file_id':'file_upload'},headers=as_seat('A'))
        assert r.status_code==200
        assert 'upload-secret-canary' not in r.text
        parsed=[json.loads(line) for line in r.content.splitlines()]
        assert [row['status'] for row in parsed]==['processing','processed','ready']
        assert all(row['file_id']=='file_upload' for row in parsed)
        count=len(calls)
        assert (await c.post(path,json={'file_id':'file_upload'},headers=as_seat('B'))).status_code==403
        assert len(calls)==count
    finally: await c.aclose();await pool.aclose()


async def test_file_download_json_descriptor_is_screened_and_rewritten(monkeypatch):
    pool,c,calls,replies=setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('file_preview','A')
    path='/backend-api/files/download/file_preview'
    replies[path]=Upstream(json.dumps({
        'download_url':'https://chatgpt.com/backend-api/estuary/content?id=file_preview',
        'sessionToken':'preview-secret-canary',
    }).encode(),'application/json')
    try:
        r=await c.get(path,headers=as_seat('A'))
        assert r.status_code==200
        assert 'preview-secret-canary' not in r.text
        assert 'chatgpt.com' not in r.json()['download_url']
        assert '/backend-api/estuary/content?id=file_preview' in r.json()['download_url']
        count=len(calls)
        assert (await c.get(path,headers=as_seat('B'))).status_code==403
        assert len(calls)==count
    finally: await c.aclose();await pool.aclose()


@pytest.mark.parametrize('json_lines', [False, True])
async def test_reserved_upload_finish_stream_is_screened_and_owner_scoped(monkeypatch, json_lines):
    pool, client, calls, replies = setup(monkeypatch)
    pool.ledger(ACCOUNT).claim('file_reserved', 'A')
    path = '/backend-api/files/upload_reservations/file_reserved/claim_and_finish'
    event = json.dumps({'file_id': 'file_reserved', 'status': 'ready',
                        'sessionToken': 'reservation-secret-canary'}).encode()
    payload = event + b'\n' if json_lines else b'data: ' + event + b'\n\n'
    replies[path] = Upstream(payload, 'text/event-stream')
    try:
        response = await client.post(path, json={}, headers=as_seat('A'))
        assert response.status_code == 200
        assert 'reservation-secret-canary' not in response.text
        data = response.content.strip() if json_lines else response.content[6:].strip()
        assert json.loads(data)['status'] == 'ready'
        before = len(calls)
        assert (await client.post(path, json={}, headers=as_seat('B'))).status_code == 403
        assert len(calls) == before
    finally:
        await client.aclose()
        await pool.aclose()
