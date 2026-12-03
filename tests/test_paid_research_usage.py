"""Paid recovery shares the real research oracle and never a trial reservation."""
import asyncio
import json
from pathlib import Path

import pytest

from gateway import chat_access
from gateway.generation import _PaidUsage
from utils import experience_runner as runner, store, usage_details as details
from test_usage_details import owner

NOW = 1_800_000_000
CAPTURE = json.loads((Path(__file__).parent / 'fixtures/research_widget_lifecycle.json').read_text())


@pytest.fixture
def execution(owner, monkeypatch):
    monkeypatch.setattr(store.time, 'time', lambda: NOW)
    email, uid, eid = owner
    store.upsert_account('paid-original', plan_type='plus', status='healthy')
    aid = store.get_account('paid-original')['account_id']
    rid = details.start(user_id=uid, entitlement_id=eid, account_id=aid, generation=1,
                        generation_kind='research', now=NOW)
    usage = _PaidUsage(rid, 'research')
    for frame in CAPTURE['start_frames']:
        usage.observe(('data: ' + json.dumps(frame) + '\n\n').encode())
    usage.observe(b'data: [DONE]\n\n')
    usage.finish(True, None)
    return details.research_records(conversation_id=CAPTURE['parent_id'])[0]


def test_only_original_execution_identifiers_are_durable(execution, owner):
    email, _, _ = owner
    assert execution.conversation_id == CAPTURE['parent_id']
    assert execution.tool_message_id == CAPTURE['tool_message_id']
    assert execution.upstream_task_id == CAPTURE['session_id']
    with store._connect() as conn:
        row = dict(zip([column[1] for column in conn.execute('PRAGMA table_info(usage_details)')],
                       conn.execute('SELECT * FROM usage_details').fetchone()))
        assert set(row) == {'request_id', 'user_id', 'entitlement_id', 'generation_kind', 'outcome',
                            'occurred_at', 'finished_at', 'account_id', 'generation', 'conversation_id',
                            'tool_message_id', 'upstream_task_id', 'next_scan_at'}
        assert conn.execute('SELECT COUNT(*) FROM experience_tasks').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM trial_reservations').fetchone()[0] == 0
    assert runner.observe_paid_history(execution, CAPTURE['completed_history'], now=NOW+10)
    assert not runner.observe_paid_history(execution, CAPTURE['completed_history'], now=NOW+11)
    assert details.query(email=email)['records'] == [{
        'request_id': execution.request_id, 'generation_kind': 'research', 'outcome': 'success',
        'trial_charge': 0, 'occurred_at': NOW}]


@pytest.mark.parametrize('field', ['conversation_id', 'tool_message_id', 'upstream_task_id'])
def test_an_observed_execution_cannot_be_rebound(execution, field):
    with pytest.raises(store.StoreError, match='identity conflict'):
        details.bind_research(execution.request_id, **{field: 'foreign-execution'})
    assert details.research_records(conversation_id=CAPTURE['parent_id']) == [execution]


def test_entitlement_generation_is_bound_before_any_upstream_read(execution):
    context = chat_access.ChatAccess(execution.user_id, execution.entitlement_id, 'plus',
                                     execution.account_id, execution.generation + 1)
    token = chat_access._current.set(context)
    try:
        with pytest.raises(runner.HTTPException) as caught:
            runner.bound_request(context.owner, 'GET', 'backend-api/conversations/' + execution.conversation_id, None)
        assert caught.value.status_code == 404
    finally:
        chat_access._current.reset(token)


def test_restart_recovery_uses_stable_account_after_credential_rotation(execution, monkeypatch):
    assert store.rename_account('paid-original', 'paid-rotated')
    requests = []

    class Reply:
        status_code = 200
        async def atext(self):
            return json.dumps(CAPTURE['completed_history'])

    class Client:
        def __init__(self, **kwargs):
            pass
        async def get(self, url, **kwargs):
            requests.append(url)
            return Reply()
        async def close(self):
            pass

    async def verify(token):
        assert token == 'paid-rotated'
        return 'synthetic-access'

    async def no_frontend(*args):
        return None

    monkeypatch.setattr(runner, 'Client', Client)
    monkeypatch.setattr(runner, 'verify_token', verify)
    monkeypatch.setattr(runner, 'refresh_cached_frontend', no_frontend)
    monkeypatch.setattr(runner, 'get_fp', lambda *args: {})
    monkeypatch.setattr(runner, 'get_session_cookie', lambda *args: {})
    asyncio.run(runner.run_once(now=NOW+240))
    assert len(requests) == 1 and requests[0].endswith('/backend-api/conversations/' + execution.conversation_id)
    assert details.research_records(due_at=NOW+300) == []


def test_unavailable_credentials_never_finish_or_generate_and_respect_cadence(execution, monkeypatch):
    reads = []

    async def unavailable(task, deadline):
        reads.append(task.request_id)
        raise ValueError('No execution credential')

    monkeypatch.setattr(runner, '_read_history', unavailable)
    for ts in (NOW, NOW+1, NOW+30, NOW+59, NOW+60):
        asyncio.run(runner.run_once(now=ts))
    assert reads == [execution.request_id, execution.request_id]
    assert details.research_records(due_at=NOW+120) == [execution]
    with store._connect() as conn:
        assert conn.execute('SELECT outcome FROM usage_details').fetchone()[0] == 'processing'


def test_existing_scan_budget_is_shared_not_doubled(execution, monkeypatch):
    for index in range(100):
        rid = details.start(user_id=execution.user_id, entitlement_id=execution.entitlement_id,
                            account_id=execution.account_id, generation=1, generation_kind='research', now=NOW)
        details.bind_research(rid, conversation_id='parent-' + str(index),
                              tool_message_id='tool-' + str(index), upstream_task_id='session-' + str(index))
    reads = []
    async def incomplete(task, deadline):
        reads.append(task.request_id)
        return '{}'
    monkeypatch.setattr(runner, '_read_history', incomplete)
    asyncio.run(runner.run_once(now=NOW))
    assert len(reads) == len(set(reads)) == 100
    asyncio.run(runner.run_once(now=NOW+1))
    assert len(reads) == len(set(reads)) == 101


def test_legacy_rows_are_preserved_without_inventing_execution_linkage(owner):
    email, uid, eid = owner
    with store._connect() as conn:
        conn.execute('DROP TABLE IF EXISTS usage_details')
        conn.execute('''CREATE TABLE usage_details (
            request_id TEXT PRIMARY KEY,user_id TEXT NOT NULL,entitlement_id TEXT NOT NULL,
            generation_kind TEXT NOT NULL,outcome TEXT NOT NULL DEFAULT 'processing',
            occurred_at INTEGER NOT NULL,finished_at INTEGER)''')
        conn.execute('INSERT INTO usage_details VALUES (?,?,?,?,?,?,?)',
                     ('old-request', uid, eid, 'research', 'processing', NOW, None))
    assert details.query(email=email)['records'][0]['request_id'] == 'old-request'
    assert details.research_records(due_at=NOW+240) == []


@pytest.mark.parametrize('name', ['pause', 'stop', 'export'])
def test_paid_controls_stay_bound_to_execution(execution, monkeypatch, name):
    context = chat_access.ChatAccess(execution.user_id, execution.entitlement_id, 'plus',
                                     execution.account_id, execution.generation)
    state = json.loads(CAPTURE['completed_history']['messages'][0]['metadata']['chatgpt_sdk']['widget_state'])
    args = {'session_id': execution.upstream_task_id}
    if name == 'export':
        args.update(export_type='pdf', report_message_id=state['report_message']['id'])
    body = {'app_uri': 'connectors://' + runner.RESOURCE, 'method': 'tools/call',
            'conversation_id': execution.conversation_id, 'message_id': execution.tool_message_id,
            'params': {'name': name, 'arguments': args}}
    reads = []
    async def upstream(task, deadline):
        reads.append(task)
        return json.dumps(CAPTURE['completed_history'])
    monkeypatch.setattr(runner, '_read_history', upstream)
    token = chat_access._current.set(context)
    try:
        task = runner.bound_request(context.owner, 'POST', 'backend-api/ecosystem/call_mcp', body)
        asyncio.run(runner.validate_control_resources(task, body))
        assert task == execution
        if name == 'export':
            assert reads == [execution]
            args['report_message_id'] = 'other-report'
            with pytest.raises(runner.HTTPException) as error:
                asyncio.run(runner.validate_control_resources(task, body))
            assert error.value.status_code == 404
        args['session_id'] = 'other-session'
        with pytest.raises(runner.HTTPException) as error:
            runner.bound_request(context.owner, 'POST', 'backend-api/ecosystem/call_mcp', body)
        assert error.value.status_code == 404
        with store._connect() as conn:
            assert conn.execute('SELECT COUNT(*) FROM trial_reservations').fetchone()[0] == 0
            assert conn.execute('SELECT COUNT(*) FROM usage_details').fetchone()[0] == 1
    finally:
        chat_access._current.reset(token)


def test_export_during_history_unavailability_selects_only_bound_session_report(execution, monkeypatch):
    body = {'app_uri': 'connectors://' + runner.RESOURCE, 'method': 'tools/call',
            'conversation_id': execution.conversation_id, 'message_id': execution.tool_message_id,
            'params': {'name': 'export', 'arguments': {
                'session_id': execution.upstream_task_id, 'report_message_id': 'unverified-report', 'export_type': 'docx'}}}
    async def unavailable(*_):
        return None
    monkeypatch.setattr(runner, '_read_history', unavailable)
    forwarded = asyncio.run(runner.validate_control_resources(execution, body))
    assert forwarded['params']['arguments'] == {'session_id': execution.upstream_task_id, 'export_type': 'docx'}
    assert forwarded['conversation_id'] == execution.conversation_id
    assert forwarded['message_id'] == execution.tool_message_id
    assert body['params']['arguments']['report_message_id'] == 'unverified-report'
