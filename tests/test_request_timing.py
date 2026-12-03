import asyncio
import re

from starlette.testclient import TestClient
from starlette.responses import StreamingResponse
from starlette.applications import Starlette
from starlette.routing import Route
from utils.request_timing import RequestTimingMiddleware, timed


def test_timing_covers_wait_and_does_not_buffer_stream_or_expose_input():
    @timed('upstream')
    async def upstream():
        await asyncio.sleep(.01)
    async def endpoint(request):
        await upstream()
        async def body():
            yield b'first'
            await asyncio.sleep(.01)
            yield b'second'
        return StreamingResponse(body())
    app = Starlette(routes=[Route('/private-user-id', endpoint)])
    app.add_middleware(RequestTimingMiddleware)
    with TestClient(app) as client:
        response = client.get('/private-user-id?token=secret')
    assert response.content == b'firstsecond'
    timing = response.headers['server-timing']
    assert 'secret' not in timing and 'private-user-id' not in timing
    assert float(re.search(r'upstream;dur=([\d.]+)', timing)[1]) >= 8
    assert 'app;dur=' in timing
