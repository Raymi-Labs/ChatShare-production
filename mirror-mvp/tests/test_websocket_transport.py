"""Real long-lived sockets cannot consume document/research HTTP capacity."""
import asyncio

from websockets.asyncio.server import serve

from mirror.config import Settings
from mirror.upstream import Gate


async def test_open_websockets_cannot_starve_navigation():
    release = asyncio.Event()
    ready = asyncio.Event()
    accepted = 0

    async def socket(ws):
        nonlocal accepted
        accepted += 1
        if accepted >= 10:
            ready.set()
        await ws.wait_closed()

    async def http(reader, writer):
        try:
            await reader.readuntil(b'\r\n\r\n')
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}')
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(http, '127.0.0.1', 0)
    origin = f'http://127.0.0.1:{server.sockets[0].getsockname()[1]}'
    gate = Gate(Settings(upstream_origin=origin, proxy=None, cookies={},
                         user_agent='synthetic-test', originator=''))
    navigation = None
    async with serve(socket, '127.0.0.1', 0) as ws_server:
        url = f'ws://127.0.0.1:{ws_server.sockets[0].getsockname()[1]}/'

        async def connection():
            async with gate.ws_connect(url, {}):
                await release.wait()

        sockets = [asyncio.create_task(connection()) for _ in range(10)]
        try:
            await asyncio.wait_for(ready.wait(), 3)
            await asyncio.sleep(.1)
            navigation = asyncio.create_task(gate.open(method='GET',
                url=origin + '/c/synthetic', headers={}, body=b''))
            done, _ = await asyncio.wait([navigation], timeout=.3)
            assert done, 'live WebSockets consumed all ten HTTP handles'
            assert await navigation.result().read() == b'{}'
            assert not release.is_set()
            assert accepted == 10
        finally:
            release.set()
            await asyncio.gather(*sockets, return_exceptions=True)
            if navigation:
                result = await navigation
                await result.close()
            await gate.aclose()
            server.close()
            await server.wait_closed()
    assert gate._leases == 0
