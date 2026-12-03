"""The proxy fixture, shared by every suite that drives the real thing.

Lifted out of `test_proxy.py` when the passenger-facing suites arrived: they need
the same harness — a real socket, a fake upstream that records what it received —
and a second copy of it would be a second place for the two to drift apart.
"""
from __future__ import annotations

import asyncio
import contextlib

import pytest
import pytest_asyncio
import uvicorn
from curl_cffi.requests import AsyncSession

from mirror import seats
from mirror.accounts import Account, StaticAccounts
from mirror.app import create_app
from mirror.config import Settings
from mirror.pool import Pool
from tests.fake_upstream import OUR_COOKIE, FakeUpstream

# The account every suite runs on unless it says otherwise. A pass names an
# account now — a seat number alone does not identify anybody — so the helpers
# below need a default to sign.
ACCOUNT = "acc-test"


def pass_for(seat: str, secret: str = "", ends_at: float | None = None,
             account: str = ACCOUNT) -> str:
    """A signed seat pass, as `/enter` would hand out.

    `secret` is the app's carpool key; empty matches an app built without one,
    which signs with the per-process key that this process shares.
    """
    import time
    value, _ = seats.issue_pass(seats.pass_key(secret), account, seat,
                                time.time() + 3600 if ends_at is None else ends_at)
    return value


def as_seat(seat: str, secret: str = "", account: str = ACCOUNT) -> dict[str, str]:
    return {"Cookie": f"{seats.COOKIE}={pass_for(seat, secret, account=account)}"}


def seat_of(response, secret: str = "", account: str = ACCOUNT) -> tuple[str, str] | None:
    """The (account, seat) the pass in this response's Set-Cookie names.

    Read back rather than string-matched: the pass is a signed body, and a test
    that greps for `seat-2` inside it would pass for a pass that named
    `seat-2` while opening a completely different account.
    """
    from curl_cffi.requests import Headers
    headers = response.headers
    values = (headers.get_list("set-cookie") if hasattr(headers, "get_list")
              else [headers.get("set-cookie", "")])
    for header in values or []:
        name, _, value = str(header).partition("=")
        if name.strip().lower() != seats.COOKIE:
            continue
        found = seats.read_pass(seats.pass_key(secret), value.split(";")[0].strip())
        return (found.account_id, found.seat) if found else None
    return None


def make_pool(settings: Settings, account_id: str = ACCOUNT) -> Pool:
    """A pool for a suite that builds its own app.

    One account, named the way `as_seat` signs. The suites that care about two
    accounts build their own `StaticAccounts` instead.
    """
    from dataclasses import replace
    from mirror.accounts import single_account
    return Pool(settings, StaticAccounts(
        [replace(single_account(settings), account_id=account_id)]))


@contextlib.asynccontextmanager
async def _serve(app, port=0):
    config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error")
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}", port
    finally:
        server.should_exit = True
        await task


@pytest.fixture(autouse=True)
def _clean_response_cache():
    """The response cache is module-level, because in production there is one
    process and therefore one of it.

    Across tests that is shared state, and it bit exactly once: a list filtered
    for seat-1 in one test was still in the cache when a later test asked as
    seat-1 again, so a passenger "saw" a conversation from a test that had
    already finished. Cleared here rather than worked around, because the next
    suite to use the same seat names would have to rediscover it.
    """
    from mirror import app as mirror_app
    mirror_app._cache.clear()
    yield
    mirror_app._cache.clear()


@pytest_asyncio.fixture
async def proxy():
    upstream = FakeUpstream()
    await upstream.start()
    settings = Settings(
        upstream_origin=upstream.origin,
        proxy=None,
        cookies={"__Secure-next-auth.session-token": OUR_COOKIE},
        user_agent="MirrorTest/1.0",
        originator="chatgpt.com",
        access_token="test-token",
        account_id=ACCOUNT,
        plan_type="free",
        sandbox_origin=upstream.origin,
    )
    # A pool with the one account the settings describe. This is the shape the
    # mirror runs in on a laptop, and it goes through the same `Pool` the
    # deployed one does — a second construction path here would let the two
    # drift, and the drift would only show up in production.
    pool = make_pool(settings)
    # The client walks in as the owner. Every suite written before passes
    # existed was written as the owner — that was what no cookie meant — and
    # what they test is the transport, not who is asking. A per-request Cookie
    # header replaces this one, which is how the seat suites ask as somebody
    # else; the suites about having no pass build a bare client.
    async with _serve(create_app(pool)) as (base, port):
        async with AsyncSession(headers=as_seat(seats.OWNER)) as client:
            yield client, base, port, upstream
    await pool.aclose()
    await upstream.stop()
