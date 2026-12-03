"""Diagnostic characterization, not acceptance of history failures."""
from urllib.parse import urlsplit

import pytest
import pytest_asyncio
from curl_cffi.requests import AsyncSession

from mirror.upstream import Gate
from tests.test_multi import two, seat, ACCOUNT


@pytest_asyncio.fixture
async def passenger(two):
    base, pool, upstream = two
    pool.ledger(ACCOUNT).claim('c1', 'seat-1')
    async with AsyncSession(headers=seat('seat-1')) as client:
        yield client, base, upstream


@pytest.mark.parametrize('trigger', ['send', 'send_cold_query', 'extra_queries'])
async def test_characterize_cold_queries_beyond_two_source_budget(passenger, monkeypatch, trigger):
    # Preserve the original transport diagnostic independently of admission.
    # Acceptance of admission lives in test_history_admission, not here.
    from mirror import app
    monkeypatch.setattr(app, 'LIST_WINDOW_REQUESTS', 100)
    client, base, upstream = passenger
    original = Gate.open
    attempts = []
    refusals = []

    async def limited(self, **kwargs):
        target = urlsplit(kwargs['url'])
        if target.path == '/backend-api/conversations':
            attempts.append(target.query)
            if len(attempts) > 3:
                refusals.append(target.query)
                upstream.fail_next(target.path, 429)
        return await original(self, **kwargs)

    monkeypatch.setattr(Gate, 'open', limited)
    # Characterize the retained native path, outside the precisely measured
    # all-flags projection shape. Missing flags must not be silently defaulted.
    shared = '&hide_snorlax=false&is_archived=false&is_starred=false&limit=20&order=updated&offset=0'
    queries = [prefix + shared for prefix in
               ['exclude_conversation_origin=tpp', 'conversation_origin=tpp']]
    for query in queries:
        response = await client.get(base + '/backend-api/conversations?' + query)
        assert response.status_code == 200 and response.json()['items']
    assert len(attempts) == 2
    if trigger.startswith('send'):
        sent = await client.post(base + '/backend-api/f/conversation', json={'messages': []})
        assert sent.status_code == 200 and '[DONE]' in sent.text
        # A real claim marks BOTH existing source snapshots stale, despite90s
        # TTL. Fourth native call is refused, but last-good masks it for client.
        for query in queries:
            response = await client.get(base + '/backend-api/conversations?' + query)
            assert response.status_code == 200 and response.json()['items']
        if trigger == 'send_cold_query':
            cold = queries[0].replace('offset=0', 'offset=20')
            failed = await client.get(base + '/backend-api/conversations?' + cold)
            assert failed.status_code == 429
            assert failed.json()['code'] == 'history_rate_limited'
            assert 'items' not in failed.json()
    else:
        extra = [queries[0].replace('limit=20', 'limit=100'),
                 queries[0].replace('offset=0', 'offset=20')]
        assert (await client.get(base + '/backend-api/conversations?' + extra[0])).status_code == 200
        failed = await client.get(base + '/backend-api/conversations?' + extra[1])
        assert failed.status_code == 429
        assert failed.json()['code'] == 'history_rate_limited'
        assert 'items' not in failed.json()
    assert len(attempts) == 4 and len(refusals) == 1
