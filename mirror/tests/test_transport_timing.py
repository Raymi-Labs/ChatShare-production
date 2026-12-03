"""Timing-only diagnostics: handle acquisition is not inferred by subtraction."""
import asyncio
import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from curl_cffi.const import CurlInfo
from curl_cffi.requests import AsyncSession

from mirror import transport_timing as timing


async def test_acquisition_span_is_request_local_and_separate_from_curl(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    rows = []
    monkeypatch.setattr(timing, 'emit', lambda *a, **kw: rows.append(kw))

    async def pop(self):
        entered.set()
        await release.wait()
        return 'synthetic-handle'

    monkeypatch.setattr(AsyncSession, 'pop_curl', pop)
    session = timing.TimedAsyncSession(max_clients=1)

    async def request(**kwargs):
        await session.pop_curl()
        return SimpleNamespace(elapsed=timedelta(milliseconds=2), infos={
            CurlInfo.TOTAL_TIME: .002, CurlInfo.NUM_CONNECTS: 0,
            CurlInfo.STARTTRANSFER_TIME: .001}, status_code=200)

    monkeypatch.setattr(session, 'request', request)
    task = asyncio.create_task(timing.request(session, method='GET',
        url='https://example.test/c/synthetic?private=NEVER_LOG', headers={},
        data=None, stream=True, allow_redirects=False, discard_cookies=True))
    try:
        await entered.wait()
        await asyncio.sleep(.03)
        release.set()
        result = await task
        assert result.status_code == 200
        fields = json.loads(rows[0]['detail'])
        assert fields['acquire_ms'] >= 20
        assert fields['elapsed_ms'] == 2
        assert fields['curl_ms'] == 2
        assert fields['new_connections'] == 0
        assert rows[0]['path'] == '/c/synthetic'
        assert 'NEVER_LOG' not in json.dumps(rows)
        assert timing.CURRENT.get() is None
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        await session.close()


async def test_non_navigation_bypasses_observation(monkeypatch):
    rows = []
    monkeypatch.setattr(timing, 'emit', lambda *a, **kw: rows.append(kw))
    expected = object()
    async def request(**kwargs):
        assert timing.CURRENT.get()['route'] == 'send'
        return expected
    assert await timing.request(SimpleNamespace(request=request), method='POST',
        url='https://example.test/backend-api/f/conversation') is expected
    assert not rows


async def test_active_handle_snapshot_has_fixed_route_names_and_is_released():
    session = timing.TimedAsyncSession(max_clients=1)
    marker = timing.CURRENT.set({'route': 'images'})
    try:
        handle = await session.pop_curl()
        assert session.holders()[0]['route'] == 'images'
        assert session.holders()[0]['count'] == 1
        session.push_curl(handle)
        assert session.holders() == []
    finally:
        timing.CURRENT.reset(marker)
        await session.close()


async def test_cancellation_is_not_swallowed_and_emits_no_response_snapshot(monkeypatch):
    rows = []
    monkeypatch.setattr(timing, 'emit', lambda *a, **kw: rows.append(kw))
    async def request(**kwargs):
        raise asyncio.CancelledError
    with pytest.raises(asyncio.CancelledError):
        await timing.request(SimpleNamespace(request=request), method='GET',
                             url='https://example.test/c/synthetic')
    assert timing.CURRENT.get() is None
    assert not rows


async def test_real_socket_pool_wait_headers_body_gap_and_snapshot(monkeypatch):
    rows = []
    monkeypatch.setattr(timing, 'emit', lambda *a, **kw: rows.append(kw))
    headers_sent, body_release, tail_release = (asyncio.Event() for _ in range(3))
    handlers = set()

    async def serve(reader, writer):
        handlers.add(asyncio.current_task())
        try:
            await reader.readuntil(b'\r\n\r\n')
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n'
                         b'Connection: close\r\n\r\n')
            await writer.drain()
            headers_sent.set()
            await body_release.wait()
            writer.write(b'{')
            await writer.drain()
            await tail_release.wait()
            writer.write(b'}')
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            handlers.discard(asyncio.current_task())

    server = await asyncio.start_server(serve, '127.0.0.1', 0)
    session = timing.TimedAsyncSession(max_clients=1, proxy=None,
        curl_infos=list(timing.CURL_INFOS))
    handle = await session.pop_curl()  # Occupy the sole actual pool slot.
    task = asyncio.create_task(timing.request(session, method='GET',
        url=f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}/c/synthetic', stream=True))
    try:
        await asyncio.sleep(.04)
        assert not task.done() and not headers_sent.is_set()
        session.push_curl(handle)
        handle = None
        await asyncio.wait_for(headers_sent.wait(), 1)
        await asyncio.sleep(.04)
        assert not task.done(), 'stream request returns after body, not headers alone'
        body_release.set()
        response = await asyncio.wait_for(task, 1)
        fields = json.loads(rows[0]['detail'])
        assert fields['pool_empty'] is True
        assert fields['acquire_ms'] >= 20
        assert fields['elapsed_ms'] >= 20  # Excludes pool wait but includes body gap.
        assert fields['new_connections'] == 1
        snapshot = response.elapsed
        await asyncio.sleep(.03)
        tail_release.set()
        assert await response.acontent() == b'{}'
        assert response.elapsed == snapshot  # Snapshot does not track transfer end.
        assert len(rows[0]['detail']) <= 300
        assert 'primary_ip' not in fields and 'url' not in fields
    finally:
        body_release.set()
        tail_release.set()
        if handle is not None:
            session.push_curl(handle)
        await asyncio.gather(task, return_exceptions=True)
        await session.close()
        server.close()
        await server.wait_closed()
        await asyncio.gather(*handlers, return_exceptions=True)
