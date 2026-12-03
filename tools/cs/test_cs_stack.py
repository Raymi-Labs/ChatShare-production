"""Smoke test for cs up: stack starts and stops cleanly.

The mirror needs a signed seat pass before it proxies to upstream, so these
tests only assert the parts that don't require one:
- The stack starts without raising.
- The mirror answers on a port (401 for chat, not 5xx or connection refused).
- The fake upstream records no requests (mirror turned the client away first).
- The stack shuts down cleanly.
"""
import asyncio
import sys
from dataclasses import replace
from pathlib import Path

import pytest
import uvicorn

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'mirror'))

from mirror.accounts import StaticAccounts, single_account
from mirror.app import create_app
from mirror.config import Settings
from mirror.pool import Pool
from tests.fake_upstream import OUR_COOKIE, FakeUpstream


async def _start_stack():
    upstream = FakeUpstream()
    await upstream.start()
    settings = Settings(
        upstream_origin=upstream.origin,
        proxy=None,
        cookies={"__Secure-next-auth.session-token": OUR_COOKIE},
        user_agent="cs/1.0",
        originator="chatgpt.com",
        access_token="test-token",
        account_id="test-account",
        plan_type="free",
        sandbox_origin=upstream.origin,
    )
    account = replace(single_account(settings), account_id="test-account")
    pool = Pool(settings, StaticAccounts([account]))
    app = create_app(pool)
    config = uvicorn.Config(app, host="127.0.0.1", port=0, log_level="error")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    return upstream, pool, server, task, f"http://127.0.0.1:{port}"


@pytest.mark.asyncio
async def test_stack_starts_and_stops():
    """The stack boots and shuts down without error."""
    upstream, pool, server, task, base = await _start_stack()
    server.should_exit = True
    await task
    await pool.aclose()
    await upstream.stop()


@pytest.mark.asyncio
async def test_mirror_rejects_unsigned_request_not_5xx():
    """An unsigned request gets 401, not 500. The stack is healthy."""
    import httpx
    upstream, pool, server, task, base = await _start_stack()
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(base + "/")
        assert resp.status_code == 401, f"expected 401 for unsigned request, got {resp.status_code}"
        # Mirror rejected at the seat layer without calling upstream.
        assert len(upstream.seen) == 0
    finally:
        server.should_exit = True
        await task
        await pool.aclose()
        await upstream.stop()
