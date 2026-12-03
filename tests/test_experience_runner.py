"""Recovery regressions beyond the independently authored HTTP contract."""
import json
import asyncio
from pathlib import Path

import pytest

from test_memory_fixture_support import prepared_memory_off
from utils import experience_tasks as tasks, experience_runner as runner, seed_lifecycle, store, trials

NOW = 1800000000
CAPTURE = json.loads((Path(__file__).parent / 'fixtures/research_widget_lifecycle.json').read_text())


@pytest.fixture
def execution(db, monkeypatch):
    monkeypatch.setattr(store.time, 'time', lambda: NOW)
    store.upsert_account('original', plan_type='plus', status='healthy')
    prepared_memory_off('original', now=NOW)
    store.create_user_with_trial('trial@example.test', password_hash='synthetic', seed='trial',
                                 status='active', trial_tier='plus', trial_total=3)
    store.upsert_user('trial', current_account='original', plan_type='plus', status='trial')
    rid = trials.reserve('trial')
    tasks.attach_attempt('execution', email='trial@example.test', seed='trial',
                         account_id=store.get_account('original')['account_id'],
                         reservation_id=rid, kind='research', now=NOW)
    lease = tasks.acquire_lease('execution', owner='test', now=NOW, ttl=20000)
    tasks.record_submission('execution', lease, now=NOW)
    tasks.observe('execution', lease, status='running', conversation_id=CAPTURE['parent_id'],
                  tool_message_id=CAPTURE['tool_message_id'], upstream_task_id=CAPTURE['session_id'], now=NOW)
    return lease


def test_recovery_cannot_rebind_tool_message(execution):
    with pytest.raises(ValueError, match='identity conflict'):
        tasks.observe('execution', execution, status='running', tool_message_id='other-tool', now=NOW)
    assert tasks.get_task('execution').tool_message_id == CAPTURE['tool_message_id']


def test_inline_research_answer_can_settle_without_async_handoff(execution):
    from gateway.generation import _DurableTrial
    rid = trials.reserve('trial')
    tasks.attach_attempt('inline', email='trial@example.test', seed='trial',
                         account_id=store.get_account('original')['account_id'],
                         reservation_id=rid, kind='research', now=NOW)
    lease = tasks.acquire_lease('inline', owner='submit', now=NOW)
    tasks.record_submission('inline', lease, now=NOW)
    tasks.release_lease('inline', lease)
    trial = _DurableTrial(rid, 'trial', 'inline')
    frame = {'message':{'author':{'role':'assistant'},'status':'finished_successfully',
                        'end_turn':True,'content':{'content_type':'text','parts':['Inline report']},
                        'metadata':{'is_complete':True}}}
    trial.observe(('data: '+json.dumps(frame)+'\n\n').encode())
    trial.observe(b'data: [DONE]\n\n')
    trial.finish(True)
    assert tasks.get_task('inline').settlement == 'settled'
    assert trials.trial_state('trial@example.test')['used'] == 1


def test_repeated_identical_poll_does_not_fake_new_progress(execution):
    tasks.observe('execution', execution, status='running', progress_marker='same-state', now=NOW)
    tasks.observe('execution', execution, status='running', progress_marker='same-state', now=NOW + 1800)
    tasks.reconcile('execution', execution, now=NOW + 1800)
    task = tasks.get_task('execution')
    assert task.last_progress_at == NOW and task.unknown_since == NOW + 1800
    tasks.observe('execution', execution, status='running', progress_marker='actual-new-progress', now=NOW + 1900)
    task = tasks.get_task('execution')
    assert task.last_progress_at == NOW + 1900 and task.unknown_since is None


def test_copy_releases_solo_sale_dependency_without_charging_trial(execution):
    assert not seed_lifecycle.capacity_check('plus', 'solo', now=NOW)['ok']
    assert seed_lifecycle.capacity_check('plus', 'shared', now=NOW)['used'] == 0
    tasks.observe('execution', execution, status='completed', result_body='Complete report', now=NOW)
    assert seed_lifecycle.capacity_check('plus', 'solo', now=NOW)['ok']
    assert trials.trial_state('trial@example.test')['reserved'] == 1
    assert trials.trial_state('trial@example.test')['used'] == 0


def test_returned_unknown_execution_still_blocks_solo_sale(execution):
    tasks.fail('execution', execution, reason='execution_unknown', execution_ended=False, now=NOW)
    assert trials.trial_state('trial@example.test')['reserved'] == 0
    assert not seed_lifecycle.capacity_check('plus', 'solo', now=NOW)['ok']
    tasks.observe('execution', execution, status='completed', result_body='Late report', now=NOW + 1)
    assert seed_lifecycle.capacity_check('plus', 'solo', now=NOW + 1)['ok']
    assert not tasks.finish_delivery('execution', complete=True, now=NOW + 1)
    assert trials.trial_state('trial@example.test')['used'] == 0


def test_scanned_rows_yield_to_unscanned_records(execution):
    tasks.release_lease('execution', execution, scanned_at=NOW)
    rid = trials.reserve('trial')
    tasks.attach_attempt('second', email='trial@example.test', seed='trial',
                         account_id=store.get_account('original')['account_id'],
                         reservation_id=rid, kind='research', now=NOW)
    assert tasks.list_tasks(pending=True, limit=1)[0].attempt_id == 'second'


def test_solo_checkout_between_route_and_attach_is_rechecked(db, monkeypatch):
    monkeypatch.setattr(store.time, 'time', lambda: NOW)
    store.upsert_account('original', plan_type='plus', status='healthy')
    prepared_memory_off('original', now=NOW)
    for seed in ('trial', 'buyer'):
        store.create_user_with_trial(seed+'@example.test', password_hash='synthetic', seed=seed,
                                     status='active', trial_tier='plus', trial_total=3)
    store.upsert_user('trial', current_account='original', plan_type='plus', status='trial')
    store.create_order('exclusive', 'buyer@example.test', 'plus-solo-1m', '1', reserve_capacity=True)
    rid = trials.reserve('trial')
    with pytest.raises(ValueError, match='became exclusive'):
        tasks.attach_attempt('late', email='trial@example.test', seed='trial',
                             account_id=store.get_account('original')['account_id'],
                             reservation_id=rid, kind='research', now=NOW)
    assert tasks.get_task('late') is None


def test_paid_context_controls_keep_entitlement_authorization(execution):
    from gateway import chat_access
    context = chat_access.ChatAccess(user_id='paid', entitlement_id='entitlement', tier='plus',
                                     account_id='stable-account', generation=1)
    token = chat_access._current.set(context)
    try:
        assert runner.bound_request(context.owner, 'POST', 'backend-api/ecosystem/call_mcp',
                                    CAPTURE['control_request']) is None
    finally:
        chat_access._current.reset(token)


def test_f_conversation_unknown_submit_is_not_retried(execution, monkeypatch):
    from fastapi import Request
    from gateway import f_conversation_gateway as gateway, work_policy
    from utils import globals

    calls = []
    class Transport:
        def __init__(self, *args, **kwargs):
            pass
        async def get(self, url, **kwargs):
            class Catalog:
                status_code = 200
                def json(self):
                    return {'models':[{'slug':'gpt-5-6-thinking','is_work_mode_model':False}]}
            return Catalog()
        async def post_stream(self, url, **kwargs):
            calls.append(url)
            raise ConnectionError('connection reset')
        async def close(self):
            pass
        async def discard(self):
            pass

    async def context(*args):
        return {}, {}, {}, 'synthetic-access'
    async def credential(*args):
        return 'original'
    monkeypatch.setattr(gateway, 'Client', Transport)
    monkeypatch.setattr(gateway, '_upstream_context', context)
    monkeypatch.setattr(gateway, 'get_real_req_token_wrapper', credential)
    monkeypatch.setattr(gateway, 'pick_chatgpt_base_url', lambda: 'https://chatgpt.com')
    monkeypatch.setattr(gateway, '_sentinel_cache', {'original':{'cached_at':NOW,'chat_token':'synthetic'}})
    monkeypatch.setattr(gateway, 'sentinel_cache_ttl', 600)
    monkeypatch.setattr(globals, 'seed_map', {'trial':{'token':'original','conversations':[]}})
    work_policy._catalogs.clear()
    payload = json.dumps({'model':'gpt-5-6-thinking','messages':[],
                          'system_hints':['plugin:connector_openai_deep_research']}).encode()
    scope = {'type':'http','method':'POST','scheme':'https','path':'/backend-api/f/conversation',
             'query_string':b'', 'headers':[(b'host',b'mirror.example.test'),(b'cookie',b'token=trial')],
             'asgi':{'version':'3.0','spec_version':'2.4'}}
    async def receive():
        return {'type':'http.request','body':payload,'more_body':False}
    async def send(message):
        pass
    async def run():
        response = await gateway.f_conversation(Request(scope,receive))
        assert response.status_code == 502
        await response(scope,receive,send)
    asyncio.run(asyncio.wait_for(run(), 3))
    assert len(calls) == 1
    attempts = [task for task in tasks.list_tasks() if task.attempt_id != 'execution']
    assert len(attempts) == 1 and attempts[0].submission_count == 1
    assert attempts[0].settlement == 'reserved'


@pytest.mark.parametrize('wrong_account', [False, True])
def test_trial_host_recovery_is_bound_to_original_execution_account(execution, wrong_account):
    from fastapi import HTTPException
    from gateway import chat_access
    auth = store.get_user_auth('trial@example.test')
    original = tasks.get_task('execution')
    context = chat_access.ChatAccess(user_id=auth['user_id'], entitlement_id='trial', tier='plus',
                                     account_id='another-account' if wrong_account else original.account_id,
                                     generation=0)
    token = chat_access._current.set(context)
    try:
        path = 'backend-api/conversations/' + CAPTURE['parent_id']
        if wrong_account:
            with pytest.raises(HTTPException) as error:
                runner.bound_request(context.owner, 'GET', path, None)
            assert error.value.status_code == 404
        else:
            assert runner.bound_request(context.owner, 'GET', path, None) == original
    finally:
        chat_access._current.reset(token)


def test_purchased_trial_host_cannot_forward_unknown_research_control(execution):
    from fastapi import HTTPException
    from gateway import chat_access
    store.create_order('paid-after-trial', 'trial@example.test', 'plus-shared-1d', '2')
    assert store.activate_order('paid-after-trial', NOW + 3600)
    auth = store.get_user_auth('trial@example.test')
    context = chat_access.ChatAccess(user_id=auth['user_id'], entitlement_id='trial', tier='plus',
                                     account_id=tasks.get_task('execution').account_id, generation=0)
    token = chat_access._current.set(context)
    try:
        control = {**CAPTURE['control_request'], 'conversation_id': 'unknown-parent'}
        with pytest.raises(HTTPException) as error:
            runner.bound_request(context.owner, 'POST', 'backend-api/ecosystem/call_mcp', control)
        assert error.value.status_code == 404
    finally:
        chat_access._current.reset(token)


def test_original_history_read_uses_real_http_client(execution, monkeypatch):
    """A real curl_cffi response catches stream/body contract mismatches."""
    from utils.Client import Client
    import time

    async def credential(token):
        return 'synthetic-access'
    async def no_session(*args):
        return None
    monkeypatch.setattr(runner, 'verify_token', credential)
    monkeypatch.setattr(runner, 'refresh_cached_frontend', no_session)
    monkeypatch.setattr(runner, 'get_session_cookie', lambda *args: {})
    monkeypatch.setattr(runner, 'get_fp', lambda token: {'impersonate': 'chrome124'})
    monkeypatch.setattr(runner, 'Client', Client)
    body = json.dumps(CAPTURE['completed_history']).encode()

    async def exercise():
        async def serve(reader, writer):
            await reader.readuntil(b'\r\n\r\n')
            writer.write(b'HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: ' +
                         str(len(body)).encode() + b'\r\nConnection: close\r\n\r\n' + body)
            await writer.drain()
            writer.close()
            await writer.wait_closed()
        server = await asyncio.start_server(serve, '127.0.0.1', 0)
        port = server.sockets[0].getsockname()[1]
        monkeypatch.setattr(runner, 'pick_chatgpt_base_url', lambda: f'http://127.0.0.1:{port}')
        async with server:
            raw = await runner._read_history(tasks.get_task('execution'), time.monotonic() + 5)
            assert json.loads(raw) == CAPTURE['completed_history']
    asyncio.run(exercise())
