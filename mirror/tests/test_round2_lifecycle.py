import asyncio
import json

import pytest
from mirror.admission import Sends
from mirror.config import Settings
from mirror.ledger_sync import LedgerSync
from mirror.lifetime import request_lifetime
from mirror.upstream import Gate
from starlette.requests import Request

from mirror import app, seats
from tests.conftest import as_seat, make_pool
from tests.test_ledger_sync import FakeSite, _serve


def settings():
    return Settings(upstream_origin='http://127.0.0.1:1',proxy=None,cookies={},user_agent='test',originator='')


async def test_retired_gate_rejects_release_reacquire_interleaving():
    gate=Gate(settings()); gate._hold(); gate.retire()
    await asyncio.sleep(0)
    gate._release()
    with pytest.raises(RuntimeError): gate._hold()
    await gate._retirement
    assert gate._closed and gate._leases==0


async def test_pool_request_lease_spans_worker_to_open_rotation(monkeypatch):
    pool=make_pool(settings())
    async def prime(self): pass
    monkeypatch.setattr(Gate,'prime',prime)
    @request_lifetime
    async def request():
        worker=await pool.worker('acc-test')
        worker.gate.retire()
        await asyncio.sleep(0)
        assert not worker.gate._closed
        worker.gate._hold(nested=True); worker.gate._release()
        return worker
    worker=await request()
    await worker.gate._retirement
    assert worker.gate._closed
    await pool.aclose()


@pytest.mark.parametrize('first', ['probe', 'stream'])
async def test_retirement_waits_for_both_probe_and_long_stream(first, monkeypatch):
    from types import SimpleNamespace

    from curl_cffi.requests import Headers
    gate = Gate(settings())
    probe_started, probe_finish = asyncio.Event(), asyncio.Event()
    stream_started, stream_finish = asyncio.Event(), asyncio.Event()
    closed = []

    async def get(url, **kwargs):
        if url.endswith('/'):
            probe_started.set()
            await probe_finish.wait()
        return SimpleNamespace(status_code=200, headers=Headers({}), text='{}', content=b'{}')

    class Response:
        status_code = 200
        headers = Headers({'content-type': 'text/event-stream'})

        async def aiter_content(self):
            yield b'data: {}\n\n'
            stream_started.set()
            await stream_finish.wait()
            yield b'data: [DONE]\n\n'

        async def aclose(self):
            closed.append(True)

    async def request(*args, **kwargs):
        return Response()

    async def consume():
        response = await gate.open(method='GET', url='http://127.0.0.1:1/stream', headers={}, body=b'')
        return b''.join([chunk async for chunk in response.stream()])

    monkeypatch.setattr(gate._session, 'get', get)
    monkeypatch.setattr(gate._session, 'request', request)
    tasks = {'probe': asyncio.create_task(gate.probe()), 'stream': asyncio.create_task(consume())}
    barriers = {'probe': probe_finish, 'stream': stream_finish}
    try:
        await asyncio.wait_for(probe_started.wait(), 1)
        await asyncio.wait_for(stream_started.wait(), 1)
        gate.retire()
        with pytest.raises(RuntimeError):
            await gate.probe()
        barriers[first].set()
        await asyncio.wait_for(tasks[first], 1)
        await asyncio.sleep(0)
        assert not gate._closed
        last = 'stream' if first == 'probe' else 'probe'
        barriers[last].set()
        await asyncio.wait_for(tasks[last], 1)
        await asyncio.wait_for(gate._retirement, 1)
        assert gate._closed and gate._leases == 0 and len(closed) == 1
        assert tasks['stream'].result().endswith(b'data: [DONE]\n\n')
    finally:
        probe_finish.set()
        stream_finish.set()
        await asyncio.gather(*tasks.values(), return_exceptions=True)
        await gate.aclose()


@pytest.mark.parametrize('status,mime',[(500,'text/html'),(200,'application/json')])
@pytest.mark.parametrize('fault',['read','cancel','close'])
async def test_send_permit_released_on_body_failure(status,mime,fault,monkeypatch):
    pool=make_pool(settings())
    async def prime(self): pass
    class Broken:
        pairs=[('content-type',mime)]
        def header(self,name): return mime if name=='content-type' else ''
        async def stream(self):
            if fault=='cancel': raise asyncio.CancelledError()
            if fault=='read': raise ConnectionError('synthetic disconnect')
            yield b'{}'
        async def close(self):
            if fault=='close': raise OSError('synthetic close failure')
    Broken.status=status
    async def opening(self,**kwargs): return Broken()
    monkeypatch.setattr(Gate,'prime',prime); monkeypatch.setattr(Gate,'open',opening)
    monkeypatch.setattr(app,'sends',Sends())
    async def receive(): return {'type':'http.request','body':b'{}','more_body':False}
    scope={'type':'http','method':'POST','path':'/'+app.SEND_PATH,'raw_path':('/'+app.SEND_PATH).encode(),
        'query_string':b'','scheme':'http','server':('127.0.0.1',1),
        'headers':[(b'host',b'127.0.0.1'),(b'cookie',as_seat('seat-2')['Cookie'].encode())]}
    try:
        for _ in range(3):
            with pytest.raises((ConnectionError,OSError,asyncio.CancelledError)):
                await app._forward(Request(scope,receive),app.SEND_PATH,pool,seats.pass_key(''))
            assert app.sends.in_flight('acc-test/seat-2')==0
    finally: await pool.aclose()


def test_permit_double_release_does_not_release_another_send():
    sends=Sends(); one,two=sends.take('a'),sends.take('a')
    one.release(); one.release()
    assert sends.in_flight('a')==1
    two.release(); assert sends.in_flight('a')==0


@pytest.mark.parametrize('failure',['write','rename'])
async def test_outbox_storage_recovery_needs_no_new_claim(tmp_path,monkeypatch,failure):
    fake=FakeSite()
    async def asgi(scope,receive,send): await fake.app(scope,receive,send)
    async with _serve(asgi) as (origin,_):
        sync=LedgerSync(origin,'key',str(tmp_path/'outbox.json'))
        book=seats.SeatBook(str(tmp_path/'ledger.json'),on_claim=lambda seat,conv:sync.claim('a',seat,conv))
        from pathlib import Path
        method = 'open' if failure == 'write' else 'replace'
        original = getattr(Path, method)
        def broken(path, *args, **kwargs):
            if path == sync._path.with_suffix('.tmp'):
                raise OSError(failure)
            return original(path, *args, **kwargs)
        monkeypatch.setattr(Path, method, broken)
        try:
            with pytest.raises(OSError): book.claim('c','seat-1@b-1')
            assert book.owner_of('c')==seats.OWNER
            monkeypatch.setattr(Path, method, original)
            await asyncio.wait_for(sync._queue.join(),3)
            assert len(fake.writes)==1
            assert json.loads((tmp_path/'outbox.json').read_text())==[]
        finally: await sync.aclose()


def test_sync_constructed_outside_loop_starts_in_lifespan(tmp_path):
    path=tmp_path/'outbox.json'
    path.write_text(json.dumps([['conversations/claim',{'account_id':'a','seat':'seat-1','conv_id':'c'}]]))
    sync=LedgerSync('http://unused','key',str(path)); assert sync._task is None
    async def run():
        fake=FakeSite()
        async def asgi(scope,receive,send): await fake.app(scope,receive,send)
        async with _serve(asgi) as (origin,_):
            sync._origin=origin; pool=make_pool(settings()); pool._sync=sync
            application=app.create_app(pool)
            async with application.router.lifespan_context(application):
                await asyncio.wait_for(sync._queue.join(),3)
                assert len(fake.writes)==1
    asyncio.run(run())


def test_only_authoritative_current_binding_upgrades_legacy_claim(tmp_path):
    path = str(tmp_path/'ledger.json')
    book=seats.SeatBook(path); book.claim('historical','seat-1')
    book=seats.SeatBook(path)  # Load the old on-disk format before hydration.
    book.merge({'historical':'seat-1@b-1'},{},{'seat-1':'b-2'})
    assert not book.scoped('seat-1','b-2').owns('historical','seat-1')
    book.merge({'historical':'seat-1@b-1'},{},{'seat-1':'b-1'})
    book=seats.SeatBook(path)  # The migrated binding must survive another restart.
    assert book.scoped('seat-1','b-1').owns('historical','seat-1')
    book.merge({},{},{'seat-1':'b-2'})
    assert not book.scoped('seat-1','b-2').owns('historical','seat-1')


@pytest.mark.parametrize('entrypoint',['probe','limits','refresh'])
@pytest.mark.parametrize('cookie',['cf_clearance=new; Path=/','cf_clearance=x; Path=/; Max-Age=0'])
async def test_every_http_entry_learns_cookie_and_next_request_rebuilds(entrypoint,cookie,monkeypatch):
    from types import SimpleNamespace

    from curl_cffi.requests import Headers
    gate=Gate(Settings(upstream_origin='https://chatgpt.com',proxy=None,
        cookies={'cf_clearance':'old'},user_agent='test',originator='',access_token='synthetic'))
    seen=[]
    async def response(url,headers,**kwargs):
        seen.append(headers['Cookie'])
        return SimpleNamespace(status_code=200,headers=Headers({'set-cookie':cookie}),
            text='{}',content=b'{}',json=lambda:{})
    monkeypatch.setattr(gate._session,'get',response)
    monkeypatch.setattr(gate._session,'post',response)
    try:
        if entrypoint=='probe':
            await gate.probe()
            assert all('old' not in h for h in seen[1:])
        elif entrypoint=='limits': await gate.limits('limits','items')
        else:
            gate._token=''; gate._expires_at=0
            await gate.access_token()
        assert 'old' not in gate.cookies()
        assert ('cf_clearance=new' in gate.cookies())==('Max-Age' not in cookie)
    finally: await gate.aclose()


@pytest.mark.parametrize('initial,cookie,expected', [
    ({}, 'cf_clearance=new; Domain=.chatgpt.com; Path=/', 'new'),
    ({'cf_clearance': 'old'}, 'cf_clearance=new; Domain=.chatgpt.com; Path=/', 'new'),
    ({'cf_clearance': 'old'}, 'cf_clearance=x; Domain=.chatgpt.com; Path=/; Max-Age=0', ''),
])
async def test_ws_handshake_learns_cookie_before_next_http(monkeypatch, initial, cookie, expected):
    from contextlib import asynccontextmanager

    from curl_cffi.const import CurlOpt
    gate=Gate(Settings(upstream_origin='https://chatgpt.com',proxy=None,cookies=initial,user_agent='test',originator=''))
    @asynccontextmanager
    async def connect(uri,**kw):
        kw['curl_options'][CurlOpt.HEADERFUNCTION](('Set-Cookie: '+cookie+'\r\n').encode())
        gate.retire()
        yield object()
        assert not gate._closed
    # This cookie-checkpoint fixture must mock the newly isolated socket lane,
    # not leave it reaching a real external host during the unit test.
    gate._websocket_session = gate._new_session(max_clients=10)
    monkeypatch.setattr(gate._websocket_session, 'ws_connect', connect)
    async with gate.ws_connect('wss://ws.chatgpt.com/p2/ws/x',{}):
        assert gate.jar.get('cf_clearance') == expected
        assert ('cf_clearance=' in gate.cookies()) == bool(expected)
    await gate._retirement
    assert gate._closed


def test_foreign_upload_cookie_cannot_pollute_account_jar():
    from mirror.cookies import Jar
    jar=Jar({'cf_clearance':'old'})
    jar.learn(['cf_clearance=foreign; Path=/'], 'https://files.oaiusercontent.com/upload')
    assert jar.get('cf_clearance')=='old'
