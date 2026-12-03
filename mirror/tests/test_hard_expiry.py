import asyncio
import time

import pytest
from mirror.lifetime import current, request_lifetime
from mirror.public_tasks import DetachedStream
from starlette.responses import Response, StreamingResponse

from mirror import seats


@pytest.mark.asyncio
async def test_expiry_closes_browser_stream_but_drains_accepted_work():
    completed=asyncio.Event();released=[]
    @request_lifetime
    async def endpoint():
        resources=current.get();resources.expires_at=time.time()+0.04
        resources.releases.append(lambda:released.append('released'))
        async def upstream():
            yield b'before'
            await asyncio.sleep(0.09)
            yield b'after'
            completed.set()
        detached=DetachedStream(upstream(),on_finished=resources.retain())
        return StreamingResponse(detached)
    response=await endpoint()
    chunks=[c async for c in response.body_iterator]
    assert chunks==[b'before']
    assert not completed.is_set()
    await asyncio.wait_for(completed.wait(),1)
    await asyncio.sleep(0)
    assert released==['released']

@pytest.mark.asyncio
async def test_buffered_result_after_deadline_is_denied_and_released():
    released=[]
    @request_lifetime
    async def endpoint():
        current.get().expires_at=time.time()-1
        current.get().releases.append(lambda:released.append(1))
        return Response(b'private result')
    response=await endpoint()
    assert response.status_code==403
    assert b'private result' not in response.body
    assert released==[1]

def test_deadline_requires_signed_unexpired_cookie():
    key=b'synthetic-test-key';expiry=int(time.time())+60
    value,_=seats.issue_pass(key,'account','seat',expiry)
    assert seats.deadline(key,value)==expiry
    assert seats.deadline(key,value+'x') is None


@pytest.mark.asyncio
@pytest.mark.parametrize('media_type', ['text/event-stream', 'application/octet-stream'])
async def test_real_http_connection_stops_output_at_deadline(media_type):
    """Verify expiry on actual HTTP bytes for SSE and streaming downloads."""
    import httpx
    from starlette.applications import Starlette
    from starlette.routing import Route

    from tests.conftest import _serve

    completed = asyncio.Event()
    released = []

    @request_lifetime
    async def endpoint(request):
        resources = current.get()
        resources.expires_at = time.time() + .15
        resources.releases.append(lambda: released.append(True))

        async def upstream():
            yield b'before-expiry'
            await asyncio.sleep(.3)
            yield b'private-after-expiry'
            completed.set()

        return StreamingResponse(
            DetachedStream(upstream(), on_finished=resources.retain()),
            media_type=media_type)

    async with _serve(Starlette(routes=[Route('/result', endpoint)])) as (base, _):
        async with httpx.AsyncClient(trust_env=False) as client:
            response = await client.get(base + '/result')
            assert response.status_code == 200
            assert response.content == b'before-expiry'
        await asyncio.wait_for(completed.wait(), 2)
        await asyncio.sleep(0)
        assert released == [True]
