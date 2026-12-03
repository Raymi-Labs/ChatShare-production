"""A dependency swallowing cancellation must not keep Reporter alive."""
import asyncio
from types import SimpleNamespace

import pytest
import curl_cffi.requests

from mirror.observability import Reporter, install


@pytest.fixture
def swallowing_session(monkeypatch):
    class Session:
        exiting = None
        swallowed = 0
        posts = 0
        status = 200

        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def post(self, *args, **kwargs):
            type(self).posts += 1
            return SimpleNamespace(status_code=type(self).status)

        async def __aexit__(self, *args):
            type(self).exiting.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # Model AsyncCurl.close suppressing cancellation while awaiting
                # its timeout-checker task; it returns without Task.uncancel().
                type(self).swallowed += 1
            return False

    Session.exiting = asyncio.Event()
    monkeypatch.setattr(curl_cffi.requests, 'AsyncSession', Session)
    return Session


def reporter():
    result = Reporter(SimpleNamespace(control_key='synthetic',
                                      control_origin='http://local.fixture'))
    result.add({'event': 'cancellation.probe', 'seq': 1})
    return result


@pytest.mark.parametrize('status', [200, 503])
async def test_reporter_loop_exits_when_session_close_swallows_cancel(swallowing_session, status):
    session = swallowing_session
    session.status = status
    task = asyncio.create_task(reporter().loop())
    try:
        await asyncio.wait_for(session.exiting.wait(), 1)
        task.cancel()
        done, _ = await asyncio.wait([task], timeout=.05)
        assert task in done, 'Reporter loop survived its shutdown cancellation'
        assert task.cancelled()
        assert session.swallowed == 1
        assert session.posts == 1
    finally:
        # Deterministic RED cleanup: a second cancellation hits loop/backoff
        # sleep, not the fake session exit. Never leave a failed-test task live.
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize('status', [200, 503])
async def test_flush_wait_for_timeout_survives_swallowed_cancel(swallowing_session, status):
    session = swallowing_session
    session.status = status
    flush = asyncio.create_task(reporter().flush())
    try:
        await asyncio.wait_for(session.exiting.wait(), 1)
        # Use wait_for's real child cancellation, as production shutdown does.
        timeout = asyncio.create_task(asyncio.wait_for(flush, .02))
        done, _ = await asyncio.wait([timeout], timeout=.08)
        assert timeout in done, 'flush swallowed wait_for cancellation and kept retrying'
        with pytest.raises(TimeoutError):
            await timeout
        assert session.swallowed == 1
        assert session.posts == 1
    finally:
        if not flush.done():
            flush.cancel()
        await asyncio.gather(flush, return_exceptions=True)
        if 'timeout' in locals():
            await asyncio.gather(timeout, return_exceptions=True)


async def test_install_lifespan_shutdown_joins_cancelled_reporter(swallowing_session):
    from fastapi import FastAPI
    app = FastAPI()
    pool = SimpleNamespace(template=SimpleNamespace(
        control_key='synthetic', control_origin='http://local.fixture'))
    install(app, pool)
    context = app.router.lifespan_context(app)
    await context.__aenter__()
    app.state.event_reporter.add({'event': 'shutdown.probe', 'seq': 1})
    await asyncio.wait_for(swallowing_session.exiting.wait(), 1)
    shutdown = asyncio.create_task(context.__aexit__(None, None, None))
    try:
        done, _ = await asyncio.wait([shutdown], timeout=.1)
        assert shutdown in done, 'lifespan still waiting for swallowed loop cancellation'
        await shutdown
        assert swallowing_session.swallowed == 1
    finally:
        if not shutdown.done():
            shutdown.cancel()
        await asyncio.gather(shutdown, return_exceptions=True)


async def test_non_cancelled_reporter_retains_retry_policy(monkeypatch):
    delays = []
    posts = []
    class Session:
        def __init__(self, **kwargs):
            assert kwargs == {'timeout': 5, 'trust_env': False}
        async def __aenter__(self):
            return self
        async def __aexit__(self, *args):
            return False
        async def post(self, url, **kwargs):
            posts.append(url)
            return SimpleNamespace(status_code=200 if len(posts) == 4 else 503)
    async def delay(seconds):
        delays.append(seconds)
    monkeypatch.setattr(curl_cffi.requests, 'AsyncSession', Session)
    monkeypatch.setattr(asyncio, 'sleep', delay)
    await reporter().flush()
    assert delays == [1, 5, 15]
    assert posts == ['http://local.fixture/internal/log'] * 4
