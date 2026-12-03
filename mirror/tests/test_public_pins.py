"""PB05/PB06: account-wide pins must not reveal another visitor's titles."""
import json
import time

import pytest

from mirror import seats
from tests.conftest import ACCOUNT
from tests.final_harness import Upstream, setup


@pytest.mark.parametrize('path', ['/backend-api/pins', '/backend-api/pins/'])
@pytest.mark.parametrize('malformed', [False, True])
async def test_public_pins_only_return_owned_nested_conversations(monkeypatch, path, malformed):
    pool, client, _, replies = setup(monkeypatch, managed_sessions=True, quota_off='all')
    class Sync:
        async def authorize(self, who): return True
        async def hydrate(self, account):
            return dict(owned={'mine':'A@b-1','other':'B@b-2'}, released={},
                        bindings={'A':'b-1','B':'b-2'}, counters=[])
        def outcome(self, *args, **kwargs): pass
        async def aclose(self): pass
    pool._sync = Sync()
    token, _ = seats.issue_pass(seats.pass_key(''), ACCOUNT, 'A', time.time()+300,
                               binding_id='b-1', grant_id='synthetic')
    own = {'item_type':'conversation','item':{'id':'mine','title':'my title'},'pinned_at':'synthetic'}
    foreign = {'item_type':'conversation','item':{'id':'other','title':'foreign title'}}
    old = {'item_type':'conversation','item':{'id':'commercial','title':'old private title'}}
    payload = {'unexpected':[foreign]} if malformed else [own, foreign, old, {'item':None}]
    replies[path] = Upstream(json.dumps(payload).encode())
    try:
        answer = await client.get(path, headers={'cookie':seats.COOKIE+'='+token})
        if malformed:
            assert answer.status_code != 200
        else:
            assert answer.status_code == 200
            assert answer.json() == [own]
            assert answer.headers['cache-control'] == 'no-store'
    finally:
        await client.aclose()
        await pool.aclose()
