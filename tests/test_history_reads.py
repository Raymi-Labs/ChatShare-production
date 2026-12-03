"""Reopening completed history must not hammer upstream or cross an owner boundary."""
import asyncio
import json

import pytest

from gateway import history_reads as history

CID = '11111111-2222-3333-4444-555555555555'
PATH = 'backend-api/conversations/' + CID


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.setattr(history, '_cache', history.OrderedDict())
    monkeypatch.setattr(history, '_cooldowns', history.OrderedDict())
    monkeypatch.setattr(history, '_inflight', {})
    monkeypatch.setattr(history, '_active', {})


def key(**overrides):
    args = dict(owner='owner-a', account='account-a', base='https://chatgpt.com',
                path=PATH, query=(('num_turns', '10'),), generation=1)
    args.update(overrides)
    return history.read_key('GET', **args)


def completed(**changes):
    payload = dict(conversation_id=CID, conversation_origin=None, async_status=None,
                   current_node='answer', messages=[dict(id='answer', author={'role': 'assistant'},
                       status='finished_successfully', end_turn=True, recipient='all',
                       channel='final', content={'content_type': 'text', 'parts': ['answer']})])
    payload.update(changes)
    return history.Result(200, json.dumps(payload), {'content-type': 'application/json'})


async def test_reopen_and_concurrent_reads_only_fetch_once():
    calls = []
    async def load():
        calls.append(1)
        await asyncio.sleep(0)
        return completed() if len(calls) == 1 else history.Result(429, '{"detail":"Too many requests"}', {})
    results = await asyncio.gather(*(history.read(key(), load) for _ in range(4)))
    again, source = await history.read(key(), load)
    assert len(calls) == 1
    assert all(r.status == 200 for r, _ in results)
    assert again.status == 200 and source == 'hit'


@pytest.mark.parametrize('change', [dict(owner='owner-b'), dict(account='account-b'),
    dict(base='https://other.test'), dict(generation=2), dict(query=(('num_turns', '20'),))])
async def test_private_scope_and_query_never_share(change):
    calls = []
    async def load():
        calls.append(1)
        return completed()
    await history.read(key(), load)
    await history.read(key(**change), load)
    assert len(calls) == 2


@pytest.mark.parametrize('changes', [dict(async_status='in_progress'), dict(current_node='running'),
    dict(conversation_origin='tpp'), dict(conversation_origin='unknown'), dict(messages=[]),
    dict(conversation_id='another'), dict(messages=[{'id': 'answer', 'status': 'in_progress'}])])
async def test_running_unknown_work_or_mismatched_history_is_never_cached(changes):
    calls = []
    async def load():
        calls.append(1)
        return completed(**changes)
    await history.read(key(), load)
    await history.read(key(), load)
    assert len(calls) == 2


async def test_mutation_blocks_cache_and_discards_pre_mutation_inflight():
    started, finish = asyncio.Event(), asyncio.Event()
    async def slow():
        started.set()
        await finish.wait()
        return completed(title='old')
    task = asyncio.create_task(history.read(key(), slow))
    await started.wait()
    end = history.begin_mutation('owner-a')
    finish.set()
    await task
    calls = []
    async def fresh():
        calls.append(1)
        return completed(title='new')
    await history.read(key(), fresh)
    await history.read(key(), fresh)
    assert len(calls) == 2
    end()
    await history.read(key(), fresh)
    result, source = await history.read(key(), fresh)
    assert len(calls) == 3 and source == 'hit'
    assert json.loads(result.content)['title'] == 'new'


async def test_429_same_endpoint_is_suppressed_but_legacy_fallback_stays_independent(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(history.time, 'monotonic', lambda: clock[0])
    calls = []
    async def load():
        calls.append(1)
        return history.Result(429, '{"detail":"Too many requests"}', {'retry-after': '20'})
    await history.read(key(), load)
    result, source = await history.read(key(path='backend-alt/conversations/' + CID), load)
    assert len(calls) == 1 and result.status == 429 and source == 'cooldown'
    assert result.headers['retry-after'] == '20'
    async def legacy():
        calls.append(1)
        return completed()
    fallback, source = await history.read(key(path='backend-api/conversation/' + CID), legacy)
    assert fallback.status == 200 and source == 'miss'
    assert len(calls) == 2
    clock[0] += 21
    await history.read(key(), load)
    assert len(calls) == 3


async def test_expiry_and_byte_budget(monkeypatch):
    clock = [100.0]
    monkeypatch.setattr(history.time, 'monotonic', lambda: clock[0])
    calls = []
    async def load():
        calls.append(1)
        return completed()
    await history.read(key(), load)
    clock[0] += history.TTL + 1
    await history.read(key(), load)
    assert len(calls) == 2
    monkeypatch.setattr(history, 'MAX_BYTES', 1)
    await history.read(key(owner='other'), load)
    assert not history._cache


async def test_cancelled_waiter_does_not_cancel_shared_read():
    started, finish = asyncio.Event(), asyncio.Event()
    calls = []
    async def load():
        calls.append(1)
        started.set()
        await finish.wait()
        return completed()
    first = asyncio.create_task(history.read(key(), load))
    await started.wait()
    second = asyncio.create_task(history.read(key(), load))
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    finish.set()
    result, _ = await second
    assert result.status == 200 and len(calls) == 1


@pytest.mark.parametrize('path', ['backend-api/conversation/init', PATH+'/stream_status',
    PATH+'/textdocs', 'backend-api/conversations', 'backend-api/conversation/not-an-id'])
def test_only_exact_detail_gets_qualify(path):
    assert key(path=path) is None
    assert history.read_key('POST', owner='a', account='b', base='x', path=PATH, query=()) is None


@pytest.mark.parametrize('status', [401, 403, 404, 500, 502])
async def test_other_errors_never_cached(status):
    calls = []
    async def load():
        calls.append(1)
        return history.Result(status, '{}', {})
    await history.read(key(), load)
    await history.read(key(), load)
    assert len(calls) == 2


async def test_mutation_decorator_covers_stream_until_disconnect():
    from starlette.requests import Request
    from starlette.responses import StreamingResponse
    from gateway.chat_access import _current
    token = _current.set(None)
    request = Request({'type': 'http', 'method': 'POST', 'scheme': 'https',
        'server': ('mirror.test',443), 'path': '/backend-api/f/conversation',
        'headers': [(b'cookie', b'token=owner-a')], 'query_string': b''})
    request._body = json.dumps({'conversation_id': CID}).encode()
    completed_stream = asyncio.Event()
    async def stream():
        assert history._active.get(('owner-a', CID)) == 1
        yield b'data: answer\n\n'
        assert history._active.get(('owner-a', CID)) == 1
        completed_stream.set()
    @history.invalidate_mutations
    async def handler(request):
        return StreamingResponse(stream())
    async def receive():
        await completed_stream.wait()
        return {'type': 'http.disconnect'}
    async def send(message):
        pass
    try:
        response = await handler(request)
        assert history._active.get(('owner-a', CID)) == 1
        await response(request.scope, receive, send)
        assert ('owner-a', CID) not in history._active
    finally:
        _current.reset(token)


async def test_loader_failure_releases_singleflight():
    async def broken():
        raise RuntimeError('failure')
    with pytest.raises(RuntimeError):
        await history.read(key(), broken)
    assert not history._inflight
    async def good():
        return completed()
    result, _ = await history.read(key(), good)
    assert result.status == 200


async def test_editing_one_conversation_preserves_other_history():
    other_cid = '22222222-2222-3333-4444-555555555555'
    other = key(path='backend-api/conversations/' + other_cid)
    async def first(): return completed()
    async def second(): return completed(conversation_id=other_cid)
    await history.read(key(), first)
    await history.read(other, second)
    end = history.begin_mutation('owner-a', CID)
    _, source = await history.read(other, second)
    assert source == 'hit'
    end()
    _, source = await history.read(other, second)
    assert source == 'hit'
    _, source = await history.read(key(), first)
    assert source == 'miss'
