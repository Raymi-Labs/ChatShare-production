"""Real handler/socket, controlled cache clock, one shared3/min upstream bucket."""
import json
import time
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from mirror.upstream import Gate

from mirror import app


@pytest.mark.parametrize('ttl,refreshes,expected_refused', [
    (None, [0, 21, 42, 91, 112, 133, 182], []),
    (59, [0, 59.1], [59.1]),
    (60, [0, 60.1, 120.2], []),
])
async def test_two_history_sources_refresh_without_exhausting_account_budget(
        proxy, monkeypatch, ttl, refreshes, expected_refused):
    client, base, _, upstream = proxy
    from tests.fake_upstream import CONVERSATIONS
    # Real live rows carry explicit origin. A complete normal source replaces
    # (not adds to) the normal dispatch in this two-source budget contract.
    payload = json.loads(CONVERSATIONS)
    for row in payload['items']:
        row['conversation_origin'] = None
    upstream.pages['/backend-api/conversations'] = ('application/json', json.dumps(payload).encode())
    clock = {'offset': 0}
    real_monotonic = time.monotonic
    if ttl is not None:
        # These two cases characterize the TTL-only upstream model before
        # admission. Keep that diagnostic separate from shipped admission tests.
        monkeypatch.setattr(app, 'LIST_WINDOW_REQUESTS', 100)
        monkeypatch.setattr(app, 'LIST_TTL_SECONDS', ttl)
        monkeypatch.setitem(app._CACHE_TTL, 'list', ttl)
    monkeypatch.setattr(app, 'time', SimpleNamespace(
        monotonic=lambda: real_monotonic() + clock['offset'], time=time.time))
    attempts = []
    refused = []
    original = Gate.open

    async def limited(self, **kwargs):
        target = urlsplit(kwargs['url'])
        if target.path == '/backend-api/conversations':
            now = clock['offset']
            recent = [at for at in attempts if now - at < 60]
            attempts.append(now)
            if len(recent) >= 3:
                refused.append(now)
                upstream.pages.pop(target.path, None)
                upstream.fail_next(target.path, 429)
            else:
                upstream.pages[target.path] = ('application/json', json.dumps(payload).encode())
        return await original(self, **kwargs)

    monkeypatch.setattr(Gate, 'open', limited)
    shared = '&expand=false&hide_snorlax=false&is_archived=false&is_starred=false&limit=20&order=updated&offset=0'
    paths = ['/backend-api/conversations?' + prefix + shared for prefix in
             ['exclude_conversation_origin=tpp', 'conversation_origin=tpp']]
    for seconds in refreshes:
        clock['offset'] = seconds
        for path in paths:
            response = await client.get(base + path)
            assert response.status_code == 200
            assert response.json()['items'], 'must return actual upstream rows'
    # Stale200 masking native429 is not success.59s cannot sustain even these
    # two sources;60s works for this exact rolling-window model,90s adds margin.
    assert refused == expected_refused, f'account budget exceeded at simulated seconds {refused}'
    if ttl is None:
        assert attempts == [0, 0, 91, 91, 182, 182]
    elif ttl == 60:
        assert attempts == [0, 0, 60.1, 60.1, 120.2, 120.2]
    else:
        assert attempts == [0, 0, 59.1, 59.1]
