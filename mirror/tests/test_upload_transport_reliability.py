import asyncio
from types import SimpleNamespace

import pytest
from mirror.config import Settings
from mirror.upstream import Gate

from mirror import transport_timing


async def test_upload_progresses_when_all_core_handles_are_occupied():
    gate=Gate(Settings(upstream_origin='https://chatgpt.com',proxy=None,cookies={},user_agent='test',originator=''))
    held=[await gate._session.pop_curl() for _ in range(10)]
    try:
        upload=gate._transport('https://chatgpt.com/backend-api/files/upload_reservations', 'POST')
        assert upload is not gate._session
        assert gate._transport('https://blob.oaiusercontent.com/files/x', 'GET') is gate._session
        handle=await asyncio.wait_for(upload.pop_curl(),.2)
        upload.push_curl(handle)
        assert gate._transport('https://chatgpt.com/backend-api/files/process_upload_stream', 'POST') is upload
        assert gate._transport('https://chatgpt.com/backend-api/files/upload_reservations/f1/claim_and_finish', 'POST') is upload
        assert gate._transport('https://blob.oaiusercontent.com/files/x', 'PUT') is upload
        assert gate._transport('https://evil.test/backend-api/files', 'POST') is gate._session
    finally:
        for h in held:gate._session.push_curl(h)
        await gate.aclose()

async def test_upload_timing_observes_queue_without_signed_query(monkeypatch):
    rows=[]
    monkeypatch.setattr(transport_timing,'emit',lambda *a,**k:rows.append(k))
    async def req(**kwargs):return SimpleNamespace(status_code=201,infos={})
    await transport_timing.request(SimpleNamespace(request=req),method='PUT',url='https://blob.oaiusercontent.com/files/private?sig=SECRET',stream=True)
    assert rows
    assert 'SECRET' not in str(rows) and 'private' not in str(rows)

async def test_upload_pool_wait_is_bounded_without_upstream_dispatch():
    from mirror.transport_timing import PoolAcquireTimeout
    session=transport_timing.TimedAsyncSession(max_clients=1)
    held=await session.pop_curl();session.acquire_timeout=.01
    try:
        with pytest.raises(PoolAcquireTimeout):await session.pop_curl()
        session.push_curl(held);held=None
        handle=await session.pop_curl();session.push_curl(handle)
    finally:
        if held is not None:session.push_curl(held)
        await session.close()

async def test_upload_429_cools_same_account_without_replaying(monkeypatch):
    from tests.conftest import as_seat
    from tests.final_harness import Upstream, setup
    pool,client,calls,replies=setup(monkeypatch)
    path='/backend-api/files/upload_reservations'
    replies[path]=Upstream(b'{"error":"limited"}',status=429,headers=[('retry-after','90')])
    try:
        first=await client.post(path,json={},headers=as_seat('A'))
        assert first.status_code==429 and first.headers.get('x-chatshare-upload-state')=='cooldown'
        n=len([u for u,g in calls if u.endswith(path)])
        second=await client.post(path,json={},headers=as_seat('A'))
        assert second.status_code==429
        assert 0<int(second.headers['retry-after'])<=90
        assert len([u for u,g in calls if u.endswith(path)])==n
    finally:await client.aclose();await pool.aclose()

async def test_client_disconnect_is_not_an_internal_error():
    from mirror.boundary import checked_path
    from starlette.requests import ClientDisconnect
    @checked_path
    async def handler(request,path):raise ClientDisconnect()
    response=await handler(SimpleNamespace(scope={}), 'backend-api/files')
    assert response.status_code==499


@pytest.mark.parametrize('path', ['/backend-api/files', '/backend-api/files/upload_reservations'])
async def test_upload_proxy_failure_reports_transport_without_replaying(monkeypatch, capsys, path):
    import json

    from curl_cffi.const import CurlECode
    from curl_cffi.requests import RequestsError

    from tests.conftest import as_seat
    from tests.final_harness import setup

    pool, client, calls, replies = setup(monkeypatch)

    def failed_open():
        raise RequestsError('synthetic proxy detail must stay private', CurlECode.PROXY)

    replies[path] = failed_open
    try:
        reply = await client.post(path, json={}, headers=as_seat('A'))
        assert reply.status_code == 502
        assert reply.json()['code'] == 'upload_proxy_failed'
        assert reply.headers['x-chatshare-upload-state'] == 'proxy'
        assert reply.headers['cache-control'] == 'no-store'
        assert 'synthetic proxy detail' not in reply.text
        assert sum(url.endswith(path) for url, _ in calls) == 1
        rows = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith('{')]
        completed = next(row for row in rows if row['event'] == 'client.complete')
        assert completed['request_id'] == reply.headers['x-request-id']
        assert completed['reason'] == 'upload_proxy_failed'
        assert completed['error_class'] == 'network_proxy'
        assert completed['upstream_status'] == 0
    finally:
        await client.aclose()
        await pool.aclose()


def test_storage_diagnostics_never_return_arbitrary_error_text():
    from mirror.upload_flow import expiry_seconds, storage_code
    assert storage_code(lambda _: '',b'<Code>AuthenticationFailed</Code><Message>SECRET</Message>')=='AuthenticationFailed'
    assert storage_code(lambda _: 'SECRET',b'<Code>SECRET</Code>')=='unclassified'
    assert expiry_seconds('https://blob.oaiusercontent.com/files/x?sig=SECRET') is None

async def test_waiting_upload_checks_cooldown_after_handle_available():
    from mirror import upload_flow
    session=transport_timing.TimedAsyncSession(max_clients=1)
    gate=SimpleNamespace();held=await session.pop_curl()
    marker=transport_timing.BEFORE_DISPATCH.set(lambda:upload_flow.check(gate))
    task=asyncio.create_task(session.pop_curl())
    transport_timing.BEFORE_DISPATCH.reset(marker)
    try:
        await asyncio.sleep(0)
        upload_flow.observe(gate,'60')
        session.push_curl(held);held=None
        with pytest.raises(upload_flow.Cooling):await task
        assert session.pool.qsize()==1
    finally:
        if held is not None:session.push_curl(held)
        await session.close()


def test_cooldown_survives_gate_replacement_but_not_other_account(monkeypatch):
    from mirror import upload_flow
    class Pool:pass
    pool=Pool();a=SimpleNamespace();replacement=SimpleNamespace();other=SimpleNamespace()
    upload_flow.bind(pool,a,'a');upload_flow.bind(pool,replacement,'a');upload_flow.bind(pool,other,'b')
    upload_flow.observe(a,'120')
    assert 0<upload_flow.remaining(replacement)<=120
    assert upload_flow.remaining(other)==0

async def test_real_socket_upload_not_blocked_by_busy_core():
    handlers=set()
    async def serve(reader,writer):
        handlers.add(asyncio.current_task())
        try:
            await reader.readuntil(b'\r\n\r\n')
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}')
            await writer.drain()
        finally:
            writer.close();await writer.wait_closed();handlers.discard(asyncio.current_task())
    server=await asyncio.start_server(serve,'127.0.0.1',0)
    origin=f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}'
    gate=Gate(Settings(upstream_origin=origin,proxy=None,cookies={},user_agent='test',originator=''))
    held=[await gate._session.pop_curl() for _ in range(10)]
    try:
        response=await asyncio.wait_for(gate.open(method='POST',url=origin+'/backend-api/files',headers={},body=b''),1)
        assert await response.read()==b'{}'
    finally:
        for h in held:gate._session.push_curl(h)
        await gate.aclose();server.close();await server.wait_closed()
        await asyncio.gather(*handlers,return_exceptions=True)
