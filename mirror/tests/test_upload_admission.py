"""Capacity waits never replay upstream work or change the admitted task ID."""
import asyncio
from unittest.mock import AsyncMock, Mock

import pytest

from mirror.public_tasks import Busy
from mirror.upload_admission import start_upload, Disconnected


class Clock:
    now = 0.0

    def __call__(self):
        return self.now

    async def sleep(self, delay):
        self.now += delay


def client(*outcomes):
    return Mock(start=AsyncMock(side_effect=outcomes), finish=Mock())


@pytest.mark.asyncio
async def test_busy_then_admitted_keeps_task_identity():
    c, clock = client(Busy(), Busy(), 'lease'), Clock()
    who = object()
    assert await start_upload(c, who, 'task', clock=clock, sleep=clock.sleep) == 'lease'
    assert c.start.await_count == 3
    assert all(call.args == (who, 'task', 'upload') for call in c.start.await_args_list)
    assert clock.now == .5
    c.finish.assert_not_called()


@pytest.mark.asyncio
async def test_busy_wait_is_bounded():
    c, clock = client(), Clock()
    c.start.side_effect = Busy
    with pytest.raises(Busy):
        await start_upload(c, object(), 'task', timeout=1, clock=clock, sleep=clock.sleep)
    assert clock.now == 1
    assert c.start.await_count == 5
    c.finish.assert_not_called()


@pytest.mark.asyncio
async def test_authority_failure_propagates_without_retry():
    c = client(RuntimeError('authority unavailable'))
    with pytest.raises(RuntimeError, match='authority unavailable'):
        await start_upload(c, object(), 'task')
    assert c.start.await_count == 1


@pytest.mark.asyncio
async def test_disconnect_while_waiting_does_not_start_again():
    c, clock = client(Busy(), 'lease'), Clock()
    with pytest.raises(Disconnected):
        await start_upload(c, object(), 'task',
                           disconnected=AsyncMock(side_effect=[False, True]),
                           clock=clock, sleep=clock.sleep)
    assert c.start.await_count == 1
    c.finish.assert_not_called()


@pytest.mark.asyncio
async def test_disconnect_after_admission_releases_without_dispatch():
    c = client('lease')
    with pytest.raises(Disconnected):
        await start_upload(c, object(), 'task',
                           disconnected=AsyncMock(side_effect=[False, True]))
    c.finish.assert_called_once_with('lease', 'task', 'failed')


@pytest.mark.asyncio
async def test_cancel_during_admission_resolves_then_releases():
    entered, resolve = asyncio.Event(), asyncio.Event()
    async def admit(*args):
        entered.set()
        await resolve.wait()
        return 'lease'
    c = client()
    c.start.side_effect = admit
    task = asyncio.create_task(start_upload(c, object(), 'task'))
    await entered.wait()
    task.cancel()
    await asyncio.sleep(0)
    resolve.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    c.finish.assert_called_once_with('lease', 'task', 'failed')


@pytest.mark.asyncio
async def test_cancel_while_busy_does_not_release_unadmitted_task():
    sleeping = asyncio.Event()
    async def sleep(delay):
        sleeping.set()
        await asyncio.Future()
    c = client(Busy())
    task = asyncio.create_task(start_upload(c, object(), 'task', sleep=sleep))
    await sleeping.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert c.start.await_count == 1
    c.finish.assert_not_called()


@pytest.mark.asyncio
async def test_six_concurrent_transfers_share_two_slots_without_raising_limit():
    class Authority:
        active = 0
        peak = 0
        attempts = {}
        async def start(self, who, task, kind):
            self.attempts[task] = self.attempts.get(task, 0) + 1
            if self.active == 2:
                raise Busy()
            self.active += 1
            self.peak = max(self.peak, self.active)
            return 'lease'
        def finish(self, lease, task, state):
            self.active -= 1
    c = Authority()
    async def yield_once(delay):
        await asyncio.sleep(0)
    async def transfer(task):
        lease = await start_upload(c, object(), task, sleep=yield_once)
        await asyncio.sleep(0)
        c.finish(lease, task, 'completed')
    await asyncio.gather(*(transfer(str(i)) for i in range(6)))
    assert c.peak == 2
    assert c.active == 0
    assert len(c.attempts) == 6
    assert any(n > 1 for n in c.attempts.values())


@pytest.mark.parametrize('path,body', [
    ('/backend-api/files/process_upload_stream', {'file_id': 'file-owned'}),
    ('/backend-api/files', {'file_name': 'synthetic.txt', 'file_size': 3}),
])
async def test_upload_route_waits_after_busy_and_dispatches_upstream_once(monkeypatch, path, body):
    import time
    from mirror import public_tasks, seats, tab_binding
    from tests.final_harness import setup, Upstream
    from tests.conftest import ACCOUNT
    pool, http, calls, replies = setup(monkeypatch, managed_sessions=True, quota_off='all')
    events, attempts = [], []
    class Sync:
        async def authorize(self, who): return True
        async def hydrate(self, account):
            return dict(owned={'file-owned': 'A@b-1'}, released={}, bindings={'A': 'b-1'}, counters=[])
        def _put(self, route, payload): events.append((route, payload))
        async def aclose(self): pass
    pool._sync = Sync()
    async def start(self, who, task_id, kind):
        attempts.append((task_id, kind))
        if len(attempts) == 1:
            raise Busy()
        return 'lease'
    monkeypatch.setattr(public_tasks.TaskClient, 'start', start)
    token, _ = seats.issue_pass(seats.pass_key(''), ACCOUNT, 'A', time.time()+300,
                               binding_id='b-1', grant_id='synthetic')
    count = 0
    def response():
        nonlocal count
        count += 1
        return Upstream(b'{}', 'application/json')
    replies[path] = response
    try:
        answer = await http.post(path, json=body, headers={'cookie': seats.COOKIE+'='+token, tab_binding.HEADER: tab_binding.binding(seats.pass_key(''), seats.read_pass(seats.pass_key(''), token))})
        assert answer.status_code == 200
        assert count == 1
        assert len(attempts) == 2 and attempts[0] == attempts[1]
        assert attempts[0][1] == 'upload'
        assert any(route == 'tasks/finish' for route, _ in events)
    finally:
        await http.aclose()
        await pool.aclose()
