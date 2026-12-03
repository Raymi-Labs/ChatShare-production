"""Observed Deep Research resource identity; display names are not authority.

Modern field structure was read from research-resource-sanitized.json; IDs and
report bodies use the committed synthetic lifecycle fixture. Real admission,
SSE observers, SQLite and delivery run; only remote transport is replaced.
"""
from copy import deepcopy
import json

import pytest

import test_tc_009_research_lifecycle as lifecycle
from gateway.generation import _PaidUsage
from utils import entitlement_store, experience_runner as runner, experience_tasks as tasks, store, usage_details

env = lifecycle.env
URI = '/connector_openai_deep_research/start'


def modern(message, display_name='Deep Research App_start'):
    result = deepcopy(message)
    result['content']['content_type'] = 'code'
    result['metadata']['invoked_resource'] = {
        'resource_uri': URI, 'publish_status': 'ecosystem', 'app_name': 'Deep Research App'}
    result['metadata']['chatgpt_sdk']['resource_name'] = display_name
    return result


def start_message(display_name='Deep Research App_start'):
    return modern(lifecycle.FIXTURE['start_frames'][0]['message'], display_name)


@pytest.mark.parametrize('display_name', ['Deep Research App_start', 'Renamed Research Display'])
def test_observed_resource_uri_identifies_research_independent_of_display_name(display_name):
    message = start_message(display_name)
    found = runner.research_message(message)
    assert found is not None, 'Observed trusted resource start must bind its execution'
    assert found[:2] == (lifecycle.TOOL, lifecycle.SESSION)
    assert found[2] == message['metadata']['chatgpt_sdk']


def test_legacy_observed_resource_remains_recognized():
    message = deepcopy(lifecycle.FIXTURE['start_frames'][0]['message'])
    assert runner.research_message(message)[:2] == (lifecycle.TOOL, lifecycle.SESSION)


@pytest.mark.parametrize('display_name', ['Deep Research App_start', 'connector_openai_deep_research'])
@pytest.mark.parametrize('uri', ['/connector_other/start', URI+'-fake', URI+'/extra',
                                 'https://untrusted.example'+URI])
def test_wrong_or_similar_resource_uri_cannot_be_rescued_by_display_name(display_name, uri):
    message = start_message(display_name)
    message['metadata']['invoked_resource']['resource_uri'] = uri
    assert runner.research_message(message) is None


@pytest.mark.parametrize('invalid', ['missing-uri', 'session-mismatch', 'missing-content-session',
                                    'assistant-role', 'user-role', 'missing-tool-id'])
def test_modern_start_requires_trusted_resource_tool_role_and_matching_session_ids(invalid):
    message = start_message()
    if invalid == 'missing-uri':
        message['metadata'].pop('invoked_resource')
    elif invalid == 'session-mismatch':
        message['content']['text'] = json.dumps({'session_id': 'foreign-session'})
    elif invalid == 'missing-content-session':
        message['content']['text'] = '{}'
    elif invalid.endswith('-role'):
        message['author']['role'] = invalid.removesuffix('-role')
    else:
        message.pop('id')
    assert runner.research_message(message) is None


def modern_transport(env):
    env.frames[0]['message'] = modern(env.frames[0]['message'])
    env.history['messages'][0] = modern(env.history['messages'][0])


@pytest.mark.parametrize('explicit', [False, True], ids=['automatic-tool', 'explicit-hint'])
@pytest.mark.parametrize('shape', ['modern', 'legacy'])
def test_trusted_sse_binds_trial_controls_and_first_history_delivery_once(env, explicit, shape):
    if shape == 'modern':
        modern_transport(env)
    task = lifecycle.started(env, spent=2, explicit=explicit)
    assert task.kind == 'research' and task.settlement == 'reserved'
    assert task.result_body is None
    lifecycle.balance(2, 1)
    assert env.pre_submit[0][0][1:] == (1, 'reserved')
    for name in ('get_state', 'subscribe'):
        control = deepcopy(lifecycle.FIXTURE['control_request'])
        control['params'] = {'name': name, 'arguments':
                             {'session_id': lifecycle.SESSION} if name == 'get_state' else {}}
        assert lifecycle.http(path='backend-api/ecosystem/call_mcp', body=control)[0] == 200
        lifecycle.balance(2, 1)
    env.clock[0] += 240
    lifecycle.scan(env)
    latest = tasks.get_task(task.attempt_id)
    assert latest.result_body == lifecycle.REPORT and latest.settlement == 'reserved'
    status, body = lifecycle.http('GET', lifecycle.PATH)
    assert status == 200 and lifecycle.REPORT.encode() in body
    lifecycle.balance(3, 0)
    assert tasks.get_task(task.attempt_id).settlement == 'settled'
    lifecycle.http('GET', lifecycle.PATH)
    lifecycle.balance(3, 0)
    assert env.submissions == 1


@pytest.mark.parametrize('shape', ['modern', 'legacy'])
def test_paid_observer_uses_same_identity_without_trial_debit(env, shape):
    if shape == 'modern':
        modern_transport(env)
    store.create_order('paid-research-resource', lifecycle.EMAIL, 'plus-shared-1d', '2')
    assert store.activate_order('paid-research-resource', lifecycle.NOW+86400)
    entitlement = entitlement_store.sync_user_entitlements(lifecycle.EMAIL, now=lifecycle.NOW)['entitlements'][0]
    rid = usage_details.start(user_id=store.get_user_auth(lifecycle.EMAIL)['user_id'],
        entitlement_id=entitlement['entitlement_id'], account_id=env.aid, generation=1,
        generation_kind='chat', now=lifecycle.NOW)
    observer = _PaidUsage(rid, 'chat')
    for frame in env.frames:
        observer.observe(('data: '+json.dumps(frame)+'\n\n').encode())
    observer.observe(b'data: [DONE]\n\n')
    observer.finish(True, None)
    records = usage_details.research_records(conversation_id=lifecycle.PARENT)
    assert len(records) == 1, 'Paid execution must persist the same trusted resource identity'
    record = records[0]
    assert (record.tool_message_id, record.upstream_task_id) == (lifecycle.TOOL, lifecycle.SESSION)
    with store._connect() as conn:
        assert conn.execute('SELECT outcome FROM usage_details WHERE request_id=?', (rid,)).fetchone()[0] == 'processing'
        assert conn.execute('SELECT COUNT(*) FROM trial_reservations').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM experience_tasks').fetchone()[0] == 0
    assert runner.observe_paid_history(record, env.history, now=lifecycle.NOW+240)
    assert not runner.observe_paid_history(record, env.history, now=lifecycle.NOW+241)
    with store._connect() as conn:
        assert conn.execute('SELECT outcome FROM usage_details WHERE request_id=?', (rid,)).fetchone()[0] == 'success'
