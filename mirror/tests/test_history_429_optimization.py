"""Regression evidence for the approved history-read amplification fixes."""
import asyncio
import json
import pytest
from mirror import app
from tests.conftest import ACCOUNT
from tests.final_harness import Upstream
from tests.test_conversation_read_cache import BODY, PATH, context

async def test_messages_history_coalesces_real_handler_reads(context):
    pool, client, calls, replies, headers = context
    body = {'conversation_id': 'owned', 'sectioned_conversation': None,
            'messages': [dict(BODY['mapping']['answer']['message'], id='answer')]}
    replies[PATH] = lambda: Upstream(json.dumps(body).encode())
    try:
        answers = await asyncio.gather(*(client.get(PATH, headers=headers) for _ in range(5)))
        assert all(r.status_code == 200 and r.json() == body for r in answers)
        assert sum(c[0].endswith(PATH) for c in calls) == 1
    finally:
        await client.aclose(); await pool.aclose()

async def test_other_conversation_generation_and_write_preserve_cache(context):
    pool, client, calls, replies, headers = context
    pool.ledger(ACCOUNT).claim('other', 'A')
    replies[PATH] = lambda: Upstream(json.dumps(BODY).encode())
    class Stream:
        _chatshare_account_id = ACCOUNT
        _chatshare_conversation_id = 'other'
    try:
        assert (await client.get(PATH, headers=headers)).status_code == 200
        await client.patch('/backend-api/conversation/other', json={'title': 'changed'}, headers=headers)
        pool._public_streams.add(Stream())
        assert (await client.get(PATH, headers=headers)).status_code == 200
        assert sum(c[0].endswith(PATH) for c in calls) == 1
    finally:
        pool._public_streams.clear()
        await client.aclose(); await pool.aclose()

@pytest.mark.parametrize('change', [
    {'sectioned_conversation': {'unknown': True}},
    {'current_node': 'different'}, {'messages': []},
])
def test_messages_ambiguous_tip_is_not_cached(change):
    body = {'messages': [dict(BODY['mapping']['answer']['message'], id='answer')],
            'sectioned_conversation': None}
    body.update(change)
    assert not app._finished_conversation(json.dumps(body).encode())

async def test_foreground_and_recovery_share_inflight_budget(context, monkeypatch):
    from mirror import public_tasks
    from mirror.upstream import Gate
    pool, client, calls, replies, headers = context
    started, finish = asyncio.Event(), asyncio.Event()
    original = Gate.open
    async def slow(self, **kwargs):
        if kwargs['url'].endswith(PATH):
            started.set()
            await finish.wait()
        return await original(self, **kwargs)
    monkeypatch.setattr(Gate, 'open', slow)
    request = asyncio.create_task(client.get(PATH, headers=headers))
    try:
        await asyncio.wait_for(started.wait(), 2)
        worker = await pool.worker(ACCOUNT)
        before = len(calls)
        with pytest.raises(public_tasks.RecoveryUnavailable) as error:
            await public_tasks._read_recovery(worker, 'conversation/other')
        assert error.value.status == 503  # local deferred, never upstream 429
        assert len(calls) == before
        finish.set()
        assert (await request).status_code == 200
        assert await public_tasks._read_recovery(worker, 'conversation/other') == {}
    finally:
        finish.set()
        await request
        await client.aclose(); await pool.aclose()

async def test_shared_budget_cancel_and_foreground_priority():
    from mirror.history_budget import Budget
    budget = Budget()
    release = await budget.acquire()
    waiting = asyncio.create_task(budget.acquire())
    await asyncio.sleep(0)
    assert await budget.try_recovery() is None
    waiting.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiting
    assert budget.foreground_waiters == 0
    release()
    release = await budget.try_recovery()
    assert release is not None
    release()

async def test_gate_replacement_and_maintenance_share_cooldown(context):
    from mirror import history_budget, history_cooldown
    from mirror.upstream import Gate
    pool, client, _, _, _ = context
    worker = await pool.worker(ACCOUNT)
    maintenance = Gate(worker.gate.settings)
    history_budget.bind(pool, maintenance, ACCOUNT)
    try:
        history_cooldown.observe(maintenance, '90')
        assert 89 <= history_cooldown.remaining(worker.gate) <= 90
        assert history_budget.get(maintenance) is history_budget.get(worker.gate)
    finally:
        await maintenance.aclose(); await client.aclose(); await pool.aclose()

async def test_local_response_is_attributed_without_upstream(context, capsys):
    pool, client, _, _, headers = context
    try:
        assert (await client.get('/backend-api/conversation/foreign', headers=headers)).status_code == 403
        events = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.startswith('{')]
        assert any(e.get('account_id') == ACCOUNT and e.get('status') == 403 for e in events)
    finally:
        await client.aclose(); await pool.aclose()

async def test_pending_write_cannot_cache_old_terminal_tip(context, monkeypatch):
    from mirror.upstream import Gate
    pool, client, calls, replies, headers = context
    started, finish = asyncio.Event(), asyncio.Event()
    original = Gate.open
    async def slow(self, **kwargs):
        if kwargs['method'] == 'PATCH':
            started.set(); await finish.wait()
        return await original(self, **kwargs)
    monkeypatch.setattr(Gate, 'open', slow)
    replies[PATH] = lambda: Upstream(json.dumps(BODY).encode())
    request = asyncio.create_task(client.patch(PATH, json={'title': 'new'}, headers=headers))
    try:
        await asyncio.wait_for(started.wait(), 2)
        await client.get(PATH, headers=headers)
        await client.get(PATH, headers=headers)
        assert sum(c[0].endswith(PATH) for c in calls) == 2
        finish.set(); await request
        await client.get(PATH, headers=headers)
        await client.get(PATH, headers=headers)
        assert sum(c[0].endswith(PATH) for c in calls) == 4  # PATCH plus one fresh GET
    finally:
        finish.set(); await request
        await client.aclose(); await pool.aclose()

async def test_proven_new_chat_does_not_invalidate_existing_history(context):
    pool, client, calls, replies, headers = context
    replies[PATH] = lambda: Upstream(json.dumps(BODY).encode())
    try:
        assert (await client.get(PATH, headers=headers)).status_code == 200
        await client.post('/backend-api/f/conversation',
                          json={'action': 'next', 'messages': []}, headers=headers)
        assert (await client.get(PATH, headers=headers)).status_code == 200
        assert sum(c[0].endswith(PATH) for c in calls) == 1
    finally:
        await client.aclose(); await pool.aclose()
