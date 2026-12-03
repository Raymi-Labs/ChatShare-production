"""An interrupted upstream connection must not outlive its owning request."""
import asyncio

import pytest

from gateway.reverseProxy import _request_with_retry


def test_cancelled_request_discards_client_without_retry():
    async def exercise():
        started = asyncio.Event()
        discarded = []
        created = []

        class Client:
            async def request(self, *args, **kwargs):
                started.set()
                await asyncio.Future()

            async def discard(self):
                discarded.append(self)

        def factory():
            client = Client()
            created.append(client)
            return client

        task = asyncio.create_task(_request_with_retry(
            'GET', 'https://example.test/assets/test.js', params={}, headers={},
            cookies={}, data=None, max_attempts=3, client_factory=factory))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(created) == 1
        assert discarded == created

    asyncio.run(exercise())


@pytest.mark.parametrize('outcome', ['complete', 'send_error', 'cancel', 'handler_error'])
def test_streamed_response_owns_client_until_asgi_exit(outcome):
    from fastapi import Request
    from fastapi.responses import StreamingResponse
    from gateway.generation import generation_lifetime, track_generation_client

    async def exercise():
        cleanup = []

        class Client:
            async def close(self):
                cleanup.append('close')

            async def discard(self):
                cleanup.append('discard')

        @generation_lifetime
        async def handler(request):
            client = Client()
            track_generation_client(request, client)
            if outcome == 'handler_error':
                raise ValueError('incomplete upstream body')
            async def body():
                yield b'public script'
            return StreamingResponse(body(), media_type='application/javascript')

        scope = {'type': 'http', 'method': 'GET', 'path': '/assets/test.js', 'headers': [], 'asgi': {'spec_version':'2.4'}}
        if outcome == 'handler_error':
            with pytest.raises(ValueError):
                await handler(Request(scope))
        else:
            response = await handler(Request(scope))
            assert not cleanup

            sending = asyncio.Event()
            async def receive():
                await asyncio.Future()

            async def send(message):
                assert not cleanup
                if outcome == 'send_error':
                    raise OSError('disconnected')
                if outcome == 'cancel':
                    sending.set()
                    await asyncio.Future()

            if outcome == 'complete':
                await response(scope, receive, send)
            elif outcome == 'cancel':
                task = asyncio.create_task(response(scope, receive, send))
                await sending.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(BaseExceptionGroup):
                    await response(scope, receive, send)
        assert cleanup == ['close' if outcome == 'complete' else 'discard']

    asyncio.run(exercise())


def test_repeated_real_curl_cancellation_leaves_no_timeout_tasks():
    from utils.Client import Client

    async def exercise():
        accepted = asyncio.Queue()
        handlers = set()

        async def hold(reader, writer):
            handlers.add(asyncio.current_task())
            try:
                await reader.readuntil(b'\r\n\r\n')
                accepted.put_nowait(True)
                await reader.read()
            finally:
                writer.close()
                await writer.wait_closed()
                handlers.discard(asyncio.current_task())

        server = await asyncio.start_server(hold, '127.0.0.1', 0)
        port = server.sockets[0].getsockname()[1]
        def timeout_tasks():
            return sum('_force_timeout' in repr(task.get_coro()) for task in asyncio.all_tasks())
        before = timeout_tasks()
        try:
            for _ in range(100):
                task = asyncio.create_task(_request_with_retry(
                    'GET', f'http://127.0.0.1:{port}/', params={}, headers={}, cookies={},
                    data=None, max_attempts=1, client_factory=lambda: Client(impersonate=None)))
                await asyncio.wait_for(accepted.get(), 5)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            if handlers:
                await asyncio.wait_for(asyncio.gather(*handlers), 5)
            await asyncio.sleep(0)
            assert timeout_tasks() == before
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(exercise())


def test_buffered_response_consumed_internally_releases_transport():
    from fastapi import Request
    from fastapi.responses import Response
    from gateway.generation import generation_lifetime, track_generation_client

    async def exercise():
        cleanup = []
        class Client:
            async def close(self):
                cleanup.append('close')
            async def discard(self):
                cleanup.append('discard')
        @generation_lifetime
        async def handler(request):
            track_generation_client(request, Client())
            return Response(b'{"upstream":"fully buffered"}')
        response = await handler(Request({'type':'http', 'method':'GET', 'path':'/subscriptions', 'headers':[]}))
        assert response.body == b'{"upstream":"fully buffered"}'
        # Several routes project this body into a different response and never
        # run the original response's ASGI callable or background task.
        assert cleanup == ['close']
    asyncio.run(exercise())
