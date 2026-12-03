from mirror import tab_binding

"""PB08/PB11: explicit upstream rejection must not leak a running task."""
import time

import pytest

from mirror import public_tasks, seats
from tests.conftest import ACCOUNT
from tests.final_harness import Upstream, setup


@pytest.mark.parametrize('status', [401, 429, 500])
async def test_rejected_send_finishes_task_before_early_error_response(monkeypatch, status):
    pool, client, calls, replies = setup(monkeypatch, managed_sessions=True, quota_off='all')
    events = []
    class Sync:
        async def authorize(self, who): return True
        async def hydrate(self, account):
            return dict(owned={}, released={}, bindings={'A': 'b-1'}, counters=[])
        def _put(self, route, payload): events.append((route, payload))
        def outcome(self, *args, **kwargs): pass
        async def aclose(self): pass
    pool._sync = Sync()
    async def start(self, who, task_id, kind): return 'lease'
    monkeypatch.setattr(public_tasks.TaskClient, 'start', start)
    token, _ = seats.issue_pass(seats.pass_key(''), ACCOUNT, 'A', time.time()+300,
                               binding_id='b-1', grant_id='synthetic')
    replies['/backend-api/f/conversation'] = Upstream(b'{"error":"synthetic upstream rejection"}', status=status)
    try:
        answer = await client.post('/backend-api/f/conversation', json={}, headers={'cookie': seats.COOKIE+'='+token, tab_binding.HEADER: tab_binding.binding(seats.pass_key(''), seats.read_pass(seats.pass_key(''), token))})
        assert answer.status_code == status
        finished = [payload for route, payload in events if route == 'tasks/finish']
        assert len(finished) == 1
        assert finished[0]['state'] == 'failed'
        assert answer.headers.get('x-cs-trace')
    finally:
        await client.aclose()
        await pool.aclose()
