"""Acceptance RED: new claims stay visible without a fourth native list call."""
import asyncio
from collections import deque
import time
from urllib.parse import urlsplit
import pytest
from starlette.requests import Request

from mirror import seats
from mirror.upstream import Gate
from mirror import app
from tests.test_history_budget_paths import passenger
from tests.test_multi import two, ACCOUNT, KEY, seat


async def test_new_claim_visible_and_fourth_source_read_waits_for_account_budget(
        passenger, monkeypatch):
    from types import SimpleNamespace
    client, base, upstream = passenger
    original = Gate.open
    attempts = []
    window = {'opened': False}
    clock = {'offset': 0}
    real_monotonic = time.monotonic
    monkeypatch.setattr(app, 'time', SimpleNamespace(
        monotonic=lambda: real_monotonic() + clock['offset'], time=time.time))

    async def limited(self, **kwargs):
        target = urlsplit(kwargs['url'])
        if target.path == '/backend-api/conversations':
            attempts.append(target.query)
            if len(attempts) > 3 and not window['opened']:
                upstream.fail_next(target.path, 429)
        return await original(self, **kwargs)

    monkeypatch.setattr(Gate, 'open', limited)
    shared = '&limit=20&offset=0&order=updated'
    normal = base + '/backend-api/conversations?exclude_conversation_origin=tpp' + shared
    work = base + '/backend-api/conversations?conversation_origin=tpp' + shared
    for url in [normal, work]:
        assert (await client.get(url)).status_code == 200
    sent = await client.post(base + '/backend-api/f/conversation', json={'messages': []})
    assert sent.status_code == 200 and '[DONE]' in sent.text
    fresh = await client.get(normal)
    assert fresh.status_code == 200
    assert 'c-new' in [row['id'] for row in fresh.json()['items']]
    # A cold query cannot be answered from the offset0 snapshot, nor may it
    # consume a fourth upstream call. It must wait for real account admission.
    pending = asyncio.create_task(client.get(work.replace('offset=0', 'offset=20')))
    try:
        await asyncio.sleep(.15)
        assert len(attempts) == 3, 'fourth native call must wait for rolling budget'
        assert not pending.done(), 'cold query must wait, not return fake200/local429'
        window['opened'] = True
        clock['offset'] = 61
        result = await asyncio.wait_for(pending, 2)
        assert result.status_code == 200 and result.json()['items']
        assert len(attempts) == 4
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


async def test_budget_lastgood_is_fast_and_refilters_current_ownership(passenger, two):
    client, base, upstream = passenger
    _, pool, _ = two
    url = base + '/backend-api/conversations?offset=0&limit=20'
    assert (await client.get(url)).status_code == 200
    pool.ledger(ACCOUNT).claim('c-new', 'seat-1')
    app._forget_lists(ACCOUNT, 'seat-1', preserve_lastgood=True)
    app._list_attempts[pool][ACCOUNT] = deque([time.monotonic()] * 3)
    count = len(upstream.seen)
    started = time.monotonic()
    response = await asyncio.wait_for(client.get(url), 1)
    elapsed = time.monotonic() - started
    assert elapsed < .5
    print(f'budget last-good real-handler latency={elapsed:.4f}s')
    assert [row['id'] for row in response.json()['items']] == ['c1', 'c-new']
    assert len(upstream.seen) == count


def cold_request(base):
    origin = urlsplit(base)
    async def receive():
        return {'type': 'http.request', 'body': b'', 'more_body': False}
    return Request({'type': 'http', 'method': 'GET', 'scheme': 'http',
                    'path': '/backend-api/conversations', 'query_string': b'offset=40&limit=20',
                    'headers': [(b'host', origin.netloc.encode()),
                                (b'cookie', seat('seat-1')['Cookie'].encode())],
                    'server': (origin.hostname, origin.port)}, receive)


@pytest.mark.parametrize('action', ['cancel', 'revoke'])
async def test_cold_wait_cancel_or_revoke_cannot_open_or_leak(two, action):
    base, pool, upstream = two
    app._list_attempts[pool] = {ACCOUNT: deque([time.monotonic()] * 3)}
    task = asyncio.create_task(app._forward(cold_request(base), 'backend-api/conversations',
                                          pool, seats.pass_key(KEY)))
    try:
        await asyncio.sleep(.1)
        assert not task.done() and not upstream.seen
        if action == 'cancel':
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            pool.ledger(ACCOUNT).bind('seat-1', 'b-2')
            result = await asyncio.wait_for(task, 1)
            assert result.status_code == 401
        assert not upstream.seen
        assert len(app._list_attempts[pool][ACCOUNT]) == 3
        assert all(not lock.locked() for lock in app._list_locks.values())
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_wait_rechecks_retry_after_without_consuming_admission(two, monkeypatch):
    base, pool, upstream = two
    original_worker = pool.worker
    async def delayed_worker(account_id):
        await asyncio.sleep(.08)  # reproduce a worker slower than the old 50ms guess
        return await original_worker(account_id)
    monkeypatch.setattr(pool, 'worker', delayed_worker)
    from types import SimpleNamespace
    checkpoints = asyncio.Queue()
    async def observed_sleep(delay):
        if asyncio.current_task() is task:
            checkpoints.put_nowait(delay)
        await asyncio.sleep(delay)
    monkeypatch.setattr(app, 'asyncio', SimpleNamespace(**{**vars(asyncio), 'sleep': observed_sleep}))
    app._list_attempts[pool] = {ACCOUNT: deque([time.monotonic()] * 3)}
    task = asyncio.create_task(app._forward(cold_request(base), 'backend-api/conversations',
                                          pool, seats.pass_key(KEY)))
    try:
        await asyncio.wait_for(checkpoints.get(), 2)
        app._cache[('list-cooldown', f'{id(pool)}|{ACCOUNT}')] = (
            time.monotonic(), 429, [('retry-after', '180')], b'{}')
        monkeypatch.setattr(app, 'LIST_WINDOW_SECONDS', 0)
        await asyncio.wait_for(checkpoints.get(), 2)
        assert not task.done() and not upstream.seen
        assert not app._list_attempts[pool][ACCOUNT]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_admission_isolated_by_pool_and_account(two):
    from curl_cffi.requests import AsyncSession
    from tests.test_multi import OTHER
    base, pool, upstream = two
    app._list_attempts[pool] = {ACCOUNT: deque([time.monotonic()] * 3)}
    async with AsyncSession() as client:
        result = await asyncio.wait_for(client.get(
            base + '/backend-api/conversations?limit=20', headers=seat('owner', OTHER)), 2)
        assert result.status_code == 200
    assert len(upstream.seen) == 1
    assert len(app._list_attempts[pool][ACCOUNT]) == 3
    assert len(app._list_attempts[pool][OTHER]) == 1


async def test_expired_lastgood_cannot_bypass_freshness_limit(passenger, two, monkeypatch):
    client, base, _ = passenger
    _, pool, _ = two
    url = base + '/backend-api/conversations?limit=20'
    assert (await client.get(url)).status_code == 200
    for key, item in list(app._cache.items()):
        if key[0] in ('list', 'list-source'):
            app._cache[key] = (time.monotonic() - 301, *item[1:])
    app._list_attempts[pool][ACCOUNT] = deque([time.monotonic()] * 3)
    pending = asyncio.create_task(client.get(url))
    try:
        await asyncio.sleep(.1)
        assert not pending.done(), 'expired real rows cannot be returned as fresh'
        monkeypatch.setattr(app, 'LIST_WINDOW_SECONDS', 0)
        result = await asyncio.wait_for(pending, 2)
        assert result.status_code == 200 and result.json()['items']
    finally:
        pending.cancel()
        await asyncio.gather(pending, return_exceptions=True)


async def test_separate_pool_has_separate_admission(two, proxy):
    _, pool, _ = two
    app._list_attempts[pool] = {ACCOUNT: deque([time.monotonic()] * 3)}
    client, base, _, upstream = proxy
    result = await asyncio.wait_for(client.get(base + '/backend-api/conversations?limit=20'), 2)
    assert result.status_code == 200 and len(upstream.seen) == 1
    assert len(app._list_attempts[pool][ACCOUNT]) == 3


async def test_wait_reauthorizes_business_grant_before_open(two, monkeypatch):
    from types import SimpleNamespace
    base, pool, upstream = two
    app._list_attempts[pool] = {ACCOUNT: deque([time.monotonic()] * 3)}
    task = asyncio.create_task(app._forward(cold_request(base), 'backend-api/conversations',
                                          pool, seats.pass_key(KEY)))
    checks = []
    async def revoked(found):
        checks.append(found.scope)
        return False
    try:
        await asyncio.sleep(.1)
        pool._sync = SimpleNamespace(authorize=revoked)
        monkeypatch.setattr(app, 'LIST_WINDOW_SECONDS', 0)
        result = await asyncio.wait_for(task, 2)
        assert result.status_code == 401 and checks == ['seat-1']
        assert not upstream.seen
    finally:
        pool._sync = None
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
