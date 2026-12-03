"""Real socket regression: slow telemetry must not own research's curl slots."""
import asyncio
from contextlib import asynccontextmanager

import pytest

from mirror.config import Settings
from mirror.upstream import Gate


@asynccontextmanager
async def delayed_telemetry():
    release = asyncio.Event()
    started = asyncio.Event()
    handlers = set()
    seen = []

    async def handle(reader, writer):
        handlers.add(asyncio.current_task())
        try:
            head = await reader.readuntil(b'\r\n\r\n')
            path = head.split(b' ')[1].decode()
            seen.append(path)
            if path.startswith('/ces/'):
                started.set()
                await release.wait()
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\n'
                         b'Content-Type: application/json\r\nConnection: close\r\n\r\n{}')
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()
            handlers.discard(asyncio.current_task())

    server = await asyncio.start_server(handle, '127.0.0.1', 0)
    origin = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}'
    try:
        yield origin, started, release, seen
    finally:
        release.set()
        server.close()
        await server.wait_closed()
        await asyncio.gather(*handlers, return_exceptions=True)


@pytest.mark.parametrize('path', ['/ces/v1/rgstr', '/ces/v1/telemetry/intake'])
async def test_slow_telemetry_cannot_starve_widget_transport(path):
    async with delayed_telemetry() as (origin, started, release, seen):
        gate = Gate(Settings(upstream_origin=origin, proxy=None, cookies={},
                             user_agent='synthetic-test', originator=''))

        async def fetch(route):
            response = await gate.open(method='GET', url=origin + route,
                                       headers={}, body=b'')
            return await response.read()

        noise = [asyncio.create_task(fetch(path)) for _ in range(10)]
        widget = None
        try:
            await asyncio.wait_for(started.wait(), 1)
            # Let all concurrent opens reach their actual curl pool. This is a
            # controlled blocked-upstream test, not a production latency claim.
            await asyncio.sleep(.1)
            widget = asyncio.create_task(fetch('/backend-api/ecosystem/widget'))
            done, _ = await asyncio.wait([widget], timeout=.3)
            assert done, '10 stalled telemetry headers consumed every research curl slot'
            assert widget.result() == b'{}'
            assert not release.is_set()
            assert '/backend-api/ecosystem/widget' in seen
        finally:
            release.set()
            await asyncio.gather(*noise, *([widget] if widget else []), return_exceptions=True)
            await gate.aclose()
        assert gate._leases == 0


async def test_telemetry_partition_is_exact_and_account_local():
    settings = Settings(upstream_origin='https://chatgpt.com', proxy=None,
                        cookies={}, user_agent='synthetic-test', originator='')
    gate, other = Gate(settings), Gate(settings)
    try:
        assert gate._telemetry_session is None  # no unused connection at boot
        core = gate._transport('https://chatgpt.com/backend-api/ecosystem/widget')
        analytics = gate._transport('https://chatgpt.com/ces/v1/rgstr?version=1')
        assert core is gate._session
        assert analytics is not core
        assert analytics.max_clients == 2
        assert gate._transport('https://chatgpt.com/ces/v1/telemetry/intake') is analytics
        for url in ('https://evil.test/ces/v1/rgstr',
                    'https://chatgpt.com/ces/v1/rgstr/extra',
                    'https://chatgpt.com/backend-api/apps/research/get_state'):
            assert gate._transport(url) is core
        assert other._transport('https://chatgpt.com/ces/v1/rgstr') is not analytics
    finally:
        await gate.aclose()
        await other.aclose()
    assert analytics._closed
    assert core._closed


async def test_retirement_drains_telemetry_before_closing_both_transports():
    async with delayed_telemetry() as (origin, started, release, _):
        gate = Gate(Settings(upstream_origin=origin, proxy=None, cookies={},
                             user_agent='synthetic-test', originator=''))
        task = asyncio.create_task(gate.open(method='GET',
            url=origin + '/ces/v1/rgstr', headers={}, body=b''))
        try:
            await asyncio.wait_for(started.wait(), 1)
            gate.retire()
            await asyncio.sleep(0)
            assert not gate._closed
            with pytest.raises(RuntimeError):
                await gate.open(method='GET', url=origin + '/backend-api/ecosystem/widget',
                                headers={}, body=b'')
            release.set()
            response = await task
            assert await response.read() == b'{}'
            await asyncio.wait_for(gate._retirement, 1)
            assert gate._closed and gate._telemetry_session._closed
            assert gate._leases == 0
        finally:
            release.set()
            await asyncio.gather(task, return_exceptions=True)
            await gate.aclose()
