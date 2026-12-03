"""RED contract: only complete raw sources can supply an exact normal projection."""
import json

import pytest
import asyncio
from urllib.parse import urlsplit, parse_qs

from mirror.upstream import Gate
from tests.test_history_budget_paths import passenger
from tests.test_multi import two, ACCOUNT


FLAGS = 'expand=false&hide_snorlax=false&is_archived=false&is_starred=false&order=updated'
LIST = '/backend-api/conversations?'


def mixed_source():
    # Raw order: Work, foreign normal, own normal, own normal. Exclude origin
    # BEFORE normal pagination; seat filtering remains AFTER pagination.
    return {'items': [
        {'id': 'c2', 'title': 'work', 'conversation_origin': 'tpp'},
        {'id': 'c3', 'title': 'foreign', 'conversation_origin': None},
        {'id': 'c1', 'title': 'first', 'conversation_origin': None},
        {'id': 'c-new', 'title': 'second', 'conversation_origin': None},
    ], 'total': 4, 'limit': 20, 'offset': 0, 'has_missing_conversations': False}


async def seed_source(passenger, two, payload):
    client, base, upstream = passenger
    _, pool, _ = two
    for cid in ['c1', 'c2', 'c-new']:
        pool.ledger(ACCOUNT).claim(cid, 'seat-1')
    upstream.pages['/backend-api/conversations'] = ('application/json', json.dumps(payload).encode())
    response = await client.get(base + LIST + FLAGS + '&limit=20&offset=0')
    assert response.status_code == 200
    # Eligibility must inspect the cached RAW source, never this browser view.
    upstream.pages.pop('/backend-api/conversations')
    upstream.fail_next('/backend-api/conversations', 429)
    return client, base, upstream


@pytest.mark.parametrize('offset,limit,expected', [
    (0, 20, ['c1', 'c-new']), (0, 1, []), (1, 1, ['c1']),
    (2, 1, ['c-new']), (3, 1, []),
])
async def test_complete_raw_source_projects_normal_before_seat_pagination(
        passenger, two, offset, limit, expected):
    client, base, upstream = await seed_source(passenger, two, mixed_source())
    count = len(upstream.seen)
    result = await client.get(base + LIST + FLAGS +
                              f'&exclude_conversation_origin=tpp&limit={limit}&offset={offset}')
    assert result.status_code == 200, 'complete real raw source must avoid broken exclude route'
    payload = result.json()
    assert [row['id'] for row in payload['items']] == expected
    # Existing seat filter subtracts hidden rows in THIS page from the source
    # normal total; preserve native semantics rather than invent seat paging.
    assert payload['total'] == (2 if offset == 0 else 3)
    assert payload['offset'] == offset and payload['limit'] == limit
    assert len(upstream.seen) == count, 'projection must not spend another native list request'


@pytest.mark.parametrize('defect', [
    'truncated', 'missing_origin', 'unknown_origin', 'missing_flag', 'nonzero_offset',
    'duplicate_id', 'different_flags',
])
async def test_unproven_raw_source_cannot_silently_alias_normal(passenger, two, defect):
    payload = mixed_source()
    if defect == 'truncated':
        payload['total'] = 5
    elif defect == 'missing_origin':
        payload['items'][0].pop('conversation_origin')
    elif defect == 'unknown_origin':
        payload['items'][0]['conversation_origin'] = 'future-origin'
    elif defect == 'missing_flag':
        payload['has_missing_conversations'] = True
    elif defect == 'nonzero_offset':
        payload['offset'] = 20
    elif defect == 'duplicate_id':
        payload['items'][1]['id'] = 'c1'
    client, base, _ = await seed_source(passenger, two, payload)
    flags = FLAGS.replace('is_archived=false', 'is_archived=true') if defect == 'different_flags' else FLAGS
    result = await client.get(base + LIST + flags + '&exclude_conversation_origin=tpp&limit=20&offset=0')
    assert result.status_code == 429
    assert result.json()['code'] == 'history_rate_limited'
    assert 'items' not in result.json()


@pytest.mark.parametrize('complete', [True, False])
async def test_cold_normal_automatically_acquires_one_source_and_large_native_survives(
        passenger, two, monkeypatch, complete):
    from mirror import app
    # The incomplete path needs source+native+another native query; shorten
    # time only, preserving real account admission for that fourth dispatch.
    monkeypatch.setattr(app, 'LIST_WINDOW_SECONDS', .05)
    client, base, upstream = passenger
    _, pool, _ = two
    pool.ledger(ACCOUNT).claim('c-new', 'seat-1')
    source = mixed_source()
    if not complete:
        source['total'] = 40
    native = {'items': [{'id': 'c1', 'conversation_origin': None}],
              'total': 10, 'limit': 20, 'offset': 0}
    original = Gate.open
    calls = []
    async def routed(self, **kwargs):
        target = urlsplit(kwargs['url'])
        if target.path == '/backend-api/conversations':
            query = parse_qs(target.query)
            is_normal = 'exclude_conversation_origin' in query
            calls.append('native' if is_normal else 'source')
            upstream.pages[target.path] = ('application/json', json.dumps(native if is_normal else source).encode())
            if complete and is_normal:
                upstream.pages.pop(target.path)
                upstream.fail_next(target.path, 429)
        return await original(self, **kwargs)
    monkeypatch.setattr(Gate, 'open', routed)
    url = base + LIST + FLAGS + '&exclude_conversation_origin=tpp&offset=0&limit=20'
    result = await asyncio.wait_for(client.get(url), 2)
    assert result.status_code == 200
    assert [r['id'] for r in result.json()['items']] == (['c1', 'c-new'] if complete else ['c1'])
    assert calls == (['source'] if complete else ['source', 'native'])
    # Repeat and another normal page must not keep adding source probes.
    assert (await asyncio.wait_for(client.get(url), 2)).status_code == 200
    assert (await asyncio.wait_for(client.get(url.replace('offset=0', 'offset=1')), 2)).status_code == 200
    assert calls.count('source') == 1
    assert calls == (['source'] if complete else ['source', 'native', 'native'])


async def test_concurrent_cold_normal_pages_share_one_real_source(passenger, two, monkeypatch):
    client, base, upstream = passenger
    _, pool, _ = two
    pool.ledger(ACCOUNT).claim('c-new', 'seat-1')
    upstream.pages['/backend-api/conversations'] = ('application/json', json.dumps(mixed_source()).encode())
    original = Gate.open
    calls = []
    async def delayed(self, **kwargs):
        target = urlsplit(kwargs['url'])
        if target.path == '/backend-api/conversations':
            calls.append(parse_qs(target.query))
            await asyncio.sleep(.05)
        return await original(self, **kwargs)
    monkeypatch.setattr(Gate, 'open', delayed)
    urls = [base + LIST + FLAGS + f'&exclude_conversation_origin=tpp&offset={offset}&limit=20'
            for offset in (0, 1, 2)]
    results = await asyncio.wait_for(asyncio.gather(*(client.get(url) for url in urls)), 2)
    assert all(result.status_code == 200 for result in results)
    assert [[r['id'] for r in result.json()['items']] for result in results] == [
        ['c1', 'c-new'], ['c1', 'c-new'], ['c-new']]
    assert len(calls) == 1 and 'exclude_conversation_origin' not in calls[0]


async def test_browser_ten_of_total_eleven_is_not_raw_completeness(passenger, two):
    client, base, upstream = passenger
    _, pool, _ = two
    rows = [{'id': f'own-{i}', 'conversation_origin': None} for i in range(10)]
    for row in rows:
        pool.ledger(ACCOUNT).claim(row['id'], 'seat-1')
    rows.append({'id': 'foreign', 'conversation_origin': None})
    raw = {'items': rows, 'total': 12, 'limit': 20, 'offset': 0}
    upstream.pages['/backend-api/conversations'] = ('application/json', json.dumps(raw).encode())
    response = await client.get(base + LIST + FLAGS + '&limit=20&offset=0')
    assert len(response.json()['items']) == 10 and response.json()['total'] == 11
    upstream.pages.pop('/backend-api/conversations')
    upstream.fail_next('/backend-api/conversations', 429)
    failed = await client.get(base + LIST + FLAGS + '&exclude_conversation_origin=tpp&limit=20&offset=0')
    assert failed.status_code == 429, 'raw12 !=11 cannot supply a complete normal projection'


async def test_projected_source_rechecks_seat_and_revoked_binding(passenger, two):
    from tests.test_multi import seat
    client, base, _ = await seed_source(passenger, two, mixed_source())
    _, pool, _ = two
    url = base + LIST + FLAGS + '&exclude_conversation_origin=tpp&limit=20&offset=0'
    own = await client.get(url)
    assert [r['id'] for r in own.json()['items']] == ['c1', 'c-new']
    other = await client.get(url, headers=seat('seat-2'))
    assert other.status_code == 200 and other.json()['items'] == []
    pool.ledger(ACCOUNT).bind('seat-1', 'b-2')
    revoked = await client.get(url)
    assert revoked.status_code == 401 and 'c-new' not in revoked.text


async def test_old_unproven_source_does_not_shadow_new_complete_source(passenger, two):
    import time
    from mirror import app
    client, base, upstream = await seed_source(passenger, two, mixed_source())
    raw_key = next(k for k in app._cache if k[0] == 'list-source')
    item = app._cache[raw_key]
    incomplete = mixed_source() | {'total': 50}
    app._cache[(raw_key[0], raw_key[1].replace('limit=20', 'limit=21'))] = (
        time.monotonic() - 20, item[1], item[2], json.dumps(incomplete).encode())
    count = len(upstream.seen)
    response = await client.get(base + LIST + FLAGS + '&exclude_conversation_origin=tpp&offset=0&limit=20')
    assert response.status_code == 200
    assert [r['id'] for r in response.json()['items']] == ['c1', 'c-new']
    assert len(upstream.seen) == count


async def test_raw_complete_source_projection_is_not_shared_across_account(passenger, two):
    from tests.test_multi import seat, OTHER
    client, base, _ = await seed_source(passenger, two, mixed_source())
    response = await client.get(base + LIST + FLAGS + '&exclude_conversation_origin=tpp&offset=0&limit=20',
                                headers=seat('seat-1', OTHER))
    assert response.status_code == 429
    assert 'c-new' not in response.text and 'items' not in response.json()
