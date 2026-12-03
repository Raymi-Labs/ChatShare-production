import json
from urllib.parse import urlsplit

import pytest

from tests.conftest import ACCOUNT, as_seat
from tests.final_harness import Upstream, setup


@pytest.mark.parametrize('public', [False, True])
async def test_native_history_flag_matches_site_without_weakening_seat_access(monkeypatch, public):
    pool, client, calls, upstream = setup(monkeypatch, managed_sessions=True, public_benefit=public,
                                         plan_type='plus')
    pool.ledger(ACCOUNT).claim('owned', 'A')
    upstream['/c/owned'] = Upstream(b'<!doctype html><html><head></head><body></body></html>', 'text/html')
    path = '/backend-api/conversations/owned/messages'
    pages = [dict(messages=[{'id': f'msg-{i}'} for i in range(n, n + 100)], next_cursor=cursor)
             for n, cursor in ((200, 'older'), (100, 'oldest'), (0, None))]
    supplied = iter(pages)
    upstream[path] = lambda: Upstream(json.dumps(next(supplied)).encode())
    try:
        async with client:
            page = await client.get('/c/owned', headers=as_seat('A'))
            assert page.status_code == 200
            assert ('data-native-history="1"' in page.text) == (not public)
            if public:
                return
            for query, expected in zip(('', '?cursor=older&limit=100', '?cursor=oldest&limit=100'), pages, strict=False):
                result = await client.get(path + query, headers=as_seat('A'))
                assert result.status_code == 200 and result.json() == expected
            assert [urlsplit(url).query for url, _ in calls if url != 'refresh' and urlsplit(url).path == path] == [
                '', 'cursor=older&limit=100', 'cursor=oldest&limit=100']
            before = len(calls)
            assert (await client.get(path + '?cursor=oldest&limit=100', headers=as_seat('B'))).status_code == 403
            assert len(calls) == before
    finally:
        await pool.aclose()
