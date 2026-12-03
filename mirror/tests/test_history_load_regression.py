"""Real socket regressions for sidebar retry amplification, not UI masking."""
import asyncio
import json
import time
from email.utils import formatdate
import pytest

from mirror import app
from mirror.upstream import Gate
from tests.conftest import as_seat
from tests.test_multi import two, seat, ACCOUNT, OTHER, KEY

LIST = '/backend-api/conversations?offset=0&limit=28&order=updated'


async def test_parallel_cold_history_loads_open_upstream_once(proxy, monkeypatch):
    client, base, _, upstream = proxy
    original = Gate.open
    async def delayed(self, **kwargs):
        if '/backend-api/conversations' in kwargs['url']:
            await asyncio.sleep(.05)
        return await original(self, **kwargs)
    monkeypatch.setattr(Gate, 'open', delayed)
    rows = await asyncio.gather(*(client.get(base + LIST) for _ in range(4)))
    assert all(r.status_code == 200 for r in rows)
    assert len([s for s in upstream.seen if s.target.startswith('/backend-api/conversations')]) == 1


async def test_stale_owned_history_survives_rate_limit_and_retries(proxy):
    client, base, _, upstream = proxy
    first = await client.get(base + LIST)
    for key, value in list(app._cache.items()):
        app._cache[key] = (time.monotonic() - app.LIST_TTL_SECONDS - 10, *value[1:])
    upstream.fail_next('/backend-api/conversations', 429)
    stale = await client.get(base + LIST)
    assert stale.status_code == 200
    assert stale.content == first.content
    again = await client.get(base + LIST)
    assert again.content == first.content
    assert len([s for s in upstream.seen if s.target.startswith('/backend-api/conversations')]) == 2


async def test_cold_rate_limit_is_explicit_and_does_not_retry_upstream(proxy):
    client, base, _, upstream = proxy
    upstream.fail_next('/backend-api/conversations', 429)
    first = await client.get(base + LIST)
    again = await client.get(base + LIST)
    assert first.status_code == again.status_code == 429
    assert first.headers.get('retry-after')
    assert 'items' not in first.json(), 'do not invent an empty history'
    assert len([s for s in upstream.seen if s.target.startswith('/backend-api/conversations')]) == 1


async def test_browser_auth_variants_cannot_bypass_list_cache(proxy):
    client, base, _, upstream = proxy
    first = await client.get(base + LIST, headers={**as_seat('seat-1'), 'authorization': 'Bearer standin-one'})
    second = await client.get(base + LIST, headers={**as_seat('seat-1'), 'authorization': 'Bearer standin-two'})
    assert first.status_code == second.status_code == 200
    assert first.content == second.content
    assert len([s for s in upstream.seen if s.target.startswith('/backend-api/conversations')]) == 1


@pytest.mark.parametrize('header', ['180', 'date'])
async def test_upstream_retry_after_is_not_shortened_or_pruned(proxy, monkeypatch, header):
    client, base, _, upstream = proxy
    original = Gate.open
    observed_gates = set()
    async def with_retry(self, **kwargs):
        observed_gates.add(self)
        response = await original(self, **kwargs)
        if response.status == 429:
            value = formatdate(time.time() + 180, usegmt=True) if header == 'date' else header
            response.pairs.append(('retry-after', value))
        return response
    monkeypatch.setattr(Gate, 'open', with_retry)
    upstream.fail_next('/backend-api/conversations', 429)
    first = await client.get(base + LIST)
    assert 179 <= int(first.headers['retry-after']) <= 180
    for key, value in list(app._cache.items()):
        if key[0] == 'list-cooldown':
            app._cache[key] = (time.monotonic() - 90, *value[1:])
    # Advance the shared account deadline as well as the legacy cache fixture.
    for gate in observed_gates:
        gate._history_cooldown_until -= 90
    again = await client.get(base + LIST)
    assert again.status_code == 429
    assert 88 <= int(again.headers['retry-after']) <= 90
    assert len(upstream.seen) == 1


async def test_upstream_exception_releases_history_lock(proxy, monkeypatch):
    client, base, _, _ = proxy
    original = Gate.open
    failed = False
    async def fail_once(self, **kwargs):
        nonlocal failed
        if '/backend-api/conversations' in kwargs['url'] and not failed:
            failed = True
            raise RuntimeError('synthetic history failure')
        return await original(self, **kwargs)
    monkeypatch.setattr(Gate, 'open', fail_once)
    assert (await client.get(base + LIST)).status_code == 500
    assert (await asyncio.wait_for(client.get(base + LIST), 2)).status_code == 200


async def test_cancelled_request_releases_history_lock(two, monkeypatch):
    # Invoke the actual decorated ASGI handler; cancelling a TCP client alone
    # does not guarantee the server task is cancelled.
    from starlette.requests import Request
    from mirror import seats
    from urllib.parse import urlsplit
    base, pool, _ = two
    ready = asyncio.Event()
    async def stalled(self, **kwargs):
        ready.set()
        await asyncio.Event().wait()
    monkeypatch.setattr(Gate, 'open', stalled)
    origin = urlsplit(base)
    async def receive():
        return {'type': 'http.request', 'body': b'', 'more_body': False}
    req = Request({'type': 'http', 'method': 'GET', 'scheme': 'http',
                   'path': '/backend-api/conversations', 'query_string': b'offset=0&limit=28&order=updated',
                   'headers': [(b'host', origin.netloc.encode()),
                               (b'cookie', seat('seat-1')['Cookie'].encode())],
                   'server': (origin.hostname, origin.port)}, receive)
    task = asyncio.create_task(app._forward(req, 'backend-api/conversations', pool, seats.pass_key(KEY)))
    await asyncio.wait_for(ready.wait(), 2)
    lock = next(iter(app._list_locks.values()))
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not lock.locked()


async def test_account_cooldown_does_not_block_other_account(two):
    from curl_cffi.requests import AsyncSession
    base, _, upstream = two
    async with AsyncSession() as client:
        upstream.fail_next('/backend-api/conversations', 429)
        denied = await client.get(base + LIST, headers=seat('owner', ACCOUNT))
        other = await client.get(base + LIST, headers=seat('owner', OTHER))
        assert denied.status_code == 429
        assert other.status_code == 200


async def test_account_shared_history_fetch_is_filtered_for_each_seat(two, monkeypatch):
    from curl_cffi.requests import AsyncSession
    base, pool, upstream = two
    book = pool.ledger(ACCOUNT)
    book.claim('c1', 'seat-1')
    book.claim('c2', 'seat-2')
    original = Gate.open
    async def delayed(self, **kwargs):
        if '/backend-api/conversations' in kwargs['url']:
            await asyncio.sleep(.05)
        return await original(self, **kwargs)
    monkeypatch.setattr(Gate, 'open', delayed)
    async with AsyncSession() as client:
        first, second = await asyncio.gather(*(
            client.get(base + LIST, headers=seat(name)) for name in ['seat-1', 'seat-2']))
    assert [i['id'] for i in first.json()['items']] == ['c1']
    assert [i['id'] for i in second.json()['items']] == ['c2']
    assert first.headers['cache-control'] == second.headers['cache-control'] == 'no-store'
    assert len([s for s in upstream.seen if s.target.startswith('/backend-api/conversations')]) == 1


async def test_source_owner_and_query_variants_are_rechecked(two, monkeypatch):
    # Exercise the real admission window without a60s wall-clock test. All
    # query isolation and real upstream call-count assertions remain intact.
    monkeypatch.setattr(app, 'LIST_WINDOW_SECONDS', .05)
    from curl_cffi.requests import AsyncSession
    base, pool, upstream = two
    pool.ledger(ACCOUNT).claim('c1', 'seat-1')
    async with AsyncSession() as client:
        owner = await client.get(base + LIST, headers=seat('owner'))
        passenger = await client.get(base + LIST, headers=seat('seat-1'))
        # Existing SeatBook owner contract is account-wide; sharing that
        # source must never hand its broader view to a passenger.
        assert {i['id'] for i in owner.json()['items']} == {'c1','c2','c3','c-new'}
        assert [i['id'] for i in passenger.json()['items']] == ['c1']
        assert len(upstream.seen) == 1
        for query in ['offset=28&limit=28&order=updated', 'offset=0&limit=10&order=updated',
                      'offset=0&limit=28&order=created']:
            response = await client.get(base + '/backend-api/conversations?' + query, headers=seat('seat-1'))
            assert response.status_code == 200
        assert len(upstream.seen) == 4


def test_unauthenticated_list_has_no_cache_key():
    from starlette.requests import Request
    request = Request({'type':'http','method':'GET','path':'/backend-api/conversations',
                       'query_string':b'', 'headers':[]})
    assert app._cache_key(request, 'backend-api/conversations', None) is None


async def test_warm_history_avoids_measured_slow_upstream(proxy, monkeypatch):
    client, base, _, upstream = proxy
    original = Gate.open
    async def slow(self, **kwargs):
        if '/backend-api/conversations' in kwargs['url']:
            await asyncio.sleep(.3)
        return await original(self, **kwargs)
    monkeypatch.setattr(Gate, 'open', slow)
    started = time.monotonic()
    first = await client.get(base + LIST)
    cold = time.monotonic() - started
    started = time.monotonic()
    warm = await client.get(base + LIST)
    elapsed = time.monotonic() - started
    assert first.content == warm.content
    assert len(upstream.seen) == 1
    assert cold >= .3 and elapsed < cold / 2
    print(f'history synthetic latency cold={cold:.3f}s warm={elapsed:.3f}s')


async def test_revoked_binding_cannot_replay_stale_history(two):
    from curl_cffi.requests import AsyncSession
    from tests.test_review_binding import bound_header
    base, pool, upstream = two
    ledger = pool.ledger(ACCOUNT)
    ledger.bind('seat-1', 'b-1')
    ledger.scoped('seat-1', 'b-1').claim('c-new', 'seat-1')
    async with AsyncSession() as client:
        first = await client.get(base + LIST, headers=bound_header('b-1'))
        assert 'c-new' in first.text
        for key, value in list(app._cache.items()):
            app._cache[key] = (time.monotonic() - app.LIST_TTL_SECONDS - 10, *value[1:])
        upstream.fail_next('/backend-api/conversations', 429)
        assert (await client.get(base + LIST, headers=bound_header('b-1'))).status_code == 200
        ledger.bind('seat-1', 'b-2')
        revoked = await client.get(base + LIST, headers=bound_header('b-1'))
        assert revoked.status_code == 401
        assert 'c-new' not in revoked.text
        from mirror import seats
        value, _ = seats.issue_pass(
            seats.pass_key(KEY), ACCOUNT,
            'seat-1', time.time()+60, binding_id='b-2')
        fresh = await client.get(base + LIST, headers={'Cookie': '__chatshare_seat=' + value})
        assert fresh.status_code == 200
        assert fresh.json()['items'] == []
        assert 'c-new' not in fresh.text


@pytest.mark.parametrize('source_contains_new', [True, False])
async def test_real_send_keeps_lastgood_source_during_account_cooldown(two, source_contains_new):
    from curl_cffi.requests import AsyncSession
    base, pool, upstream = two
    pool.ledger(ACCOUNT).claim('c1', 'seat-1')
    if not source_contains_new:
        upstream.pages['/backend-api/conversations'] = ('application/json', json.dumps({
            'items': [{'id':'c1','title':'existing'}], 'total':1,'limit':28,'offset':0}).encode())
    async with AsyncSession() as client:
        first = await client.get(base + LIST, headers=seat('seat-1'))
        assert [i['id'] for i in first.json()['items']] == ['c1']
        for key, value in list(app._cache.items()):
            app._cache[key] = (time.monotonic() - app.LIST_TTL_SECONDS - 10, *value[1:])
        # FakeUpstream fixed pages take precedence over fail_next. Remove that
        # fixture page for the actual429 response, then restore it afterward.
        fixed = upstream.pages.pop('/backend-api/conversations', None)
        upstream.fail_next('/backend-api/conversations', 429)
        assert (await client.get(base + LIST, headers=seat('seat-1'))).status_code == 200
        if fixed is not None:
            upstream.pages['/backend-api/conversations'] = fixed
        count = len(upstream.seen)
        sent = await client.post(base + '/backend-api/f/conversation', json={'messages': []},
                                 headers=seat('seat-1'))
        assert sent.status_code == 200 and '[DONE]' in sent.text
        after = await client.get(base + LIST, headers=seat('seat-1'))
        assert after.status_code == 200
        assert [i['id'] for i in after.json()['items']] == (['c1', 'c-new'] if source_contains_new else ['c1'])
        assert len(upstream.seen) == count + 1, 'cooldown must not be bypassed'
        other = await client.get(base + LIST, headers=seat('seat-2'))
        assert other.status_code == 200 and other.json()['items'] == []


def test_send_source_invalidation_preserves_age_and_release_purges():
    old = time.monotonic() - app.LIST_TTL_SECONDS - 10
    key = ('list-source', 'origin|pool=1|acc-test|offset=0')
    app._cache[key] = (old, 200, [], b'{"items":[]}')
    app._forget_lists('acc-test','seat-1',preserve_lastgood=True)
    assert app._cache[key][0] == old, 'send must not extend stale lifetime'
    app._forget_lists('acc-test','seat-1')
    assert key not in app._cache, 'release must still purge the source'
