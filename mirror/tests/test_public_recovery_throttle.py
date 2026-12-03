from types import SimpleNamespace

import pytest

from mirror import public_tasks, seats


@pytest.fixture
def recovery(monkeypatch, tmp_path):
    tasks, calls, finished, books = [], [], [], {}
    for account in ('a', 'b'):
        book = seats.SeatBook(str(tmp_path / (account + '.json')))
        book.bind('visitor', 'b-1')
        for ref in ('conversation', 'other'):
            book.scoped('visitor', 'b-1').claim(ref, 'visitor')
        books[account] = book
    class Client:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get(self, *args, **kwargs):
            return SimpleNamespace(status_code=200, json=lambda: {'tasks': tasks})
    monkeypatch.setattr('curl_cffi.requests.AsyncSession', Client)
    async def worker(account): return SimpleNamespace(account=account)
    pool = SimpleNamespace(_sync=SimpleNamespace(_origin='http://local', _key='test',
        _put=lambda *args: finished.append(args)), worker=worker, ledger=books.__getitem__)
    def add(account='a', conversation='conversation', seat='visitor'):
        tasks.append(dict(kind='chat', account_id=account, seat=seat, binding_id='b-1',
            conversation_id=conversation, message_id='message', lease_id='lease', task_id=str(len(tasks))))
    async def read(worker, conversation):
        calls.append((worker.account, conversation))
        return dict(conversation_id=conversation, messages=[dict(id='message',
            author={'role':'assistant'}, status='finished_successfully', end_turn=True)])
    monkeypatch.setattr(public_tasks, 'read_chat_history', read)
    return pool, add, calls, finished, read

async def test_shared_history_read_once_but_finish_each_owned_task(recovery):
    pool, add, calls, finished, _ = recovery
    add(); add(); add('b')
    await public_tasks.reconcile_once(pool)
    assert calls == [('a', 'conversation'), ('b', 'conversation')]
    assert len(finished) == 3

async def test_foreign_seat_cannot_trigger_or_reuse_history(recovery):
    pool, add, calls, finished, _ = recovery
    add(seat='foreign'); add()
    await public_tasks.reconcile_once(pool)
    assert calls == [('a', 'conversation')]
    assert len(finished) == 1

async def test_rate_limit_skips_account_not_others_and_never_releases(monkeypatch, recovery):
    pool, add, calls, finished, read = recovery
    add(); add(conversation='other'); add('b')
    clock = [100.0]
    monkeypatch.setattr(public_tasks.time, 'monotonic', lambda: clock[0])
    async def limited(worker, conversation):
        if worker.account == 'a':
            calls.append(('a', conversation))
            raise public_tasks.RecoveryUnavailable(429, 120)
        return await read(worker, conversation)
    monkeypatch.setattr(public_tasks, 'read_chat_history', limited)
    await public_tasks.reconcile_once(pool)
    clock[0] += 30
    await public_tasks.reconcile_once(pool)
    assert calls.count(('a', 'conversation')) == 1
    assert ('a', 'other') not in calls
    assert calls.count(('b', 'conversation')) == 1
    assert all(item[1]['task_id'] == '2' for item in finished)
    clock[0] = 220
    await public_tasks.reconcile_once(pool)
    assert sum(a == 'a' for a, _ in calls) == 2
    clock[0] = 250
    await public_tasks.reconcile_once(pool)
    assert sum(a == 'a' for a, _ in calls) == 2

@pytest.mark.parametrize('header,expected', [('120',120), ('999999',900), ('garbage',None), (None,None)])
async def test_upstream_error_has_safe_status_and_bounded_retry(header, expected):
    closed = []
    async def close(): closed.append(True)
    async def token(): return 'not-logged'
    async def open(**kwargs):
        return SimpleNamespace(status=429, header=lambda name: header, close=close)
    gate = SimpleNamespace(access_token=token, settings=SimpleNamespace(upstream_origin='https://upstream'),
        outbound_headers=lambda *a, **k: {}, open=open)
    with pytest.raises(public_tasks.RecoveryUnavailable) as error:
        await public_tasks._read_recovery(SimpleNamespace(gate=gate), 'conversation/test')
    assert error.value.status == 429
    assert error.value.retry_after == expected
    assert 'upstream' not in str(error.value).lower()
    assert closed == [True]

async def test_successful_observation_preserves_foreground_budget_and_rotates(monkeypatch, recovery):
    pool, add, calls, _, _ = recovery
    add(); add(conversation='other')
    clock = [100.0]
    monkeypatch.setattr(public_tasks.time, 'monotonic', lambda: clock[0])
    await public_tasks.reconcile_once(pool)
    clock[0] = 189
    await public_tasks.reconcile_once(pool)
    assert calls == [('a', 'conversation')]
    clock[0] = 190
    await public_tasks.reconcile_once(pool)
    assert calls == [('a', 'conversation'), ('a', 'other')]

async def test_unfinished_message_never_released(monkeypatch, recovery):
    pool, add, calls, finished, read = recovery
    add(); add()
    async def unfinished(worker, conversation):
        history = await read(worker, conversation)
        history['messages'][0]['end_turn'] = False
        return history
    monkeypatch.setattr(public_tasks, 'read_chat_history', unfinished)
    await public_tasks.reconcile_once(pool)
    assert len(calls) == 1
    assert finished == []

async def test_repeated_429_backoff_is_bounded_and_success_resets(monkeypatch, recovery):
    pool, add, calls, finished, read = recovery
    add()
    clock = [100.0]
    monkeypatch.setattr(public_tasks.time, 'monotonic', lambda: clock[0])
    async def limited(*args): raise public_tasks.RecoveryUnavailable(429)
    monkeypatch.setattr(public_tasks, 'read_chat_history', limited)
    for delay in (90, 120, 240, 480, 900, 900):
        await public_tasks.reconcile_once(pool)
        state = pool._recovery_poll_state['a']
        assert state['next'] - clock[0] == delay
        clock[0] = state['next']
    assert finished == []
    monkeypatch.setattr(public_tasks, 'read_chat_history', read)
    await public_tasks.reconcile_once(pool)
    assert pool._recovery_poll_state['a']['failures'] == 0
    assert len(finished) == 1


def test_retry_date_and_nonfinite_values(monkeypatch):
    monkeypatch.setattr(public_tasks.time, 'time', lambda: 0)
    assert public_tasks._recovery_retry('Thu, 01 Jan 1970 00:02:00 GMT') == 120
    assert public_tasks._recovery_retry('NaN') is None
    assert public_tasks._recovery_retry('inf') is None
    assert public_tasks._recovery_retry('-1') == 0


async def test_global_pages_preserve_per_account_rotation_and_budget(monkeypatch, recovery):
    """More than 100 old live rows must not hide a later resource forever."""
    pool, add, calls, finished, read = recovery
    for _ in range(100):
        add()
    add(conversation='other')
    from curl_cffi.requests import AsyncSession
    async with AsyncSession() as old_client:
        rows = (await old_client.get('synthetic')).json()['tasks']
    for i, row in enumerate(rows):
        row['started_at'] = i
    pages = []
    class PagedClient:
        async def __aenter__(self): return self
        async def __aexit__(self, *args): pass
        async def get(self, url, *, params=None, **kwargs):
            params = params or {}
            start = params.get('after_at', -1) + 1
            selected = rows[start:start+100]
            pages.append(start)
            next_key = [selected[-1]['started_at'],selected[-1]['task_id']] if len(selected)==100 else None
            return SimpleNamespace(status_code=200,json=lambda:{'tasks':selected,'next':next_key})
    monkeypatch.setattr('curl_cffi.requests.AsyncSession', PagedClient)
    async def unfinished(worker, conversation):
        history = await read(worker,conversation)
        history['messages'][0]['end_turn'] = False
        return history
    monkeypatch.setattr(public_tasks,'read_chat_history',unfinished)
    tick = [100.0]
    monkeypatch.setattr(public_tasks,'time',SimpleNamespace(monotonic=lambda:tick[0]))
    await public_tasks.reconcile_once(pool)
    tick[0] = 130
    await public_tasks.reconcile_once(pool)
    assert calls == [('a','conversation')]
    tick[0] = 190
    await public_tasks.reconcile_once(pool)
    assert calls == [('a','conversation'),('a','other')]
    assert pages == [0,100,0,100,0,100]
    assert not finished

async def test_live_stream_does_not_spend_history_recovery_budget(recovery):
    pool,add,calls,finished,_=recovery
    add();add(conversation='other')
    pool._task_executions={'0':object()}
    await public_tasks.reconcile_once(pool)
    assert calls==[('a','other')]
    assert [x[1]['task_id'] for x in finished]==['1']
