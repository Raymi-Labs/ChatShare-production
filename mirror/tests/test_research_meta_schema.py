"""Exact observed MCP metadata is not an authorization source."""
import copy
import json

import pytest
from starlette.datastructures import QueryParams

from mirror import research
from tests.test_final_research import FIXTURE, bound, learn


def request():
    body = copy.deepcopy(FIXTURE['control_request'])
    body['launcher_host'] = 'chatgpt'
    body['params']['_meta'] = {'openai/action_name': 'get_state',
                               'openai/connector_id': 'connector_openai_deep_research'}
    return body


def permitted(book, body, seat='A'):
    return research.authorize(book, seat, research.CONTROL, 'POST',
                              QueryParams(), json.dumps(body).encode())


def test_exact_optional_metadata_preserves_old_schema_and_binding(tmp_path):
    _, a, b = bound(tmp_path)
    learn(a)
    body = request()
    assert permitted(a, body)
    assert not permitted(b, body, 'B')
    del body['params']['_meta']
    assert permitted(a, body)


@pytest.mark.parametrize('change', ['unknown', 'missing', 'null', 'list', 'string',
    'action_type', 'connector_type', 'action', 'connector', 'session', 'tool',
    'subscribe_arguments', 'argument', 'params', 'binding', 'no_relation'])
def test_metadata_never_bypasses_schema_or_relation(tmp_path, change):
    ledger, a, _ = bound(tmp_path)
    if change != 'no_relation':
        learn(a)
    body = request()
    meta = body['params']['_meta']
    if change == 'unknown': meta['unknown'] = 'value'
    elif change == 'missing': del meta['openai/action_name']
    elif change == 'null': body['params']['_meta'] = None
    elif change == 'list': body['params']['_meta'] = []
    elif change == 'string': body['params']['_meta'] = json.dumps(meta)
    elif change == 'action_type': meta['openai/action_name'] = 1
    elif change == 'connector_type': meta['openai/connector_id'] = False
    elif change == 'action': meta['openai/action_name'] = 'stop'
    elif change == 'connector': meta['openai/connector_id'] = 'other'
    elif change == 'session': body['params']['arguments']['session_id'] = 'other-session'
    elif change == 'tool': body['message_id'] = 'other-tool'
    elif change == 'subscribe_arguments':
        # subscribe is allowed only with an empty argument set; carrying the
        # poll's session_id is a shape nobody has observed and stays closed.
        body['params']['name'] = meta['openai/action_name'] = 'subscribe'
    elif change == 'argument': body['params']['arguments']['unknown'] = True
    elif change == 'params': body['params']['unknown'] = True
    elif change == 'binding': ledger.bind('A', 'b-3')
    assert not permitted(a, body)


def test_subscribe_is_bound_to_the_same_relation_and_has_empty_arguments(tmp_path):
    """The widget's poll uses `get_state`; the "keep updating" half is
    `subscribe`. Measured 2026-09-17: exactly `{name:"subscribe", arguments:{}}`
    with the same parent/tool pair, and the response carries only
    `meta.websocket_url` — the events arrive on the realtime relay, which is
    filtered per seat (`_ws_keep`). A missing relation, another seat, or any
    argument at all remains closed."""
    _, a, b = bound(tmp_path)
    learn(a)
    body = copy.deepcopy(FIXTURE['control_request'])
    body['params'] = {'name': 'subscribe', 'arguments': {}}
    assert permitted(a, body)
    assert not permitted(b, body, 'B')
    for arguments in ({'session_id': FIXTURE['session_id']}, {'topic_id': 't1'},
                      {'session_id': FIXTURE['session_id'], 'topic_id': 't1'}):
        body['params']['arguments'] = arguments
        assert not permitted(a, body)
    body['params'] = {'name': 'subscribe', 'arguments': {},
                      '_meta': {'openai/action_name': 'subscribe',
                                'openai/connector_id': 'connector_openai_deep_research'}}
    assert permitted(a, body)
    body['params']['_meta']['openai/action_name'] = 'get_state'
    assert not permitted(a, body)


def test_subscribe_without_a_recorded_relation_stays_closed(tmp_path):
    _, a, _ = bound(tmp_path)
    body = copy.deepcopy(FIXTURE['control_request'])
    body['params'] = {'name': 'subscribe', 'arguments': {}}
    assert not permitted(a, body)


@pytest.mark.parametrize('change', [None, 'action', 'connector', 'unknown', 'type',
                                    'session', 'subscribe_arguments'])
async def test_real_handler_metadata_poll_and_foreign_rejection(monkeypatch, change):
    from tests.conftest import ACCOUNT, as_seat
    from tests.final_harness import setup
    pool, client, calls, _ = setup(monkeypatch)
    a = pool.ledger(ACCOUNT).scoped('A', '')
    a.claim(FIXTURE['parent_id'], 'A')
    learn(a)
    try:
        body = request()
        meta = body['params']['_meta']
        if change == 'action': meta['openai/action_name'] = 'stop'
        elif change == 'connector': meta['openai/connector_id'] = 'other'
        elif change == 'unknown': meta['unknown'] = 'value'
        elif change == 'type': meta['openai/action_name'] = False
        elif change == 'session': body['params']['arguments']['session_id'] = 'other'
        elif change == 'subscribe_arguments':
            body['params']['name'] = meta['openai/action_name'] = 'subscribe'
        response = await client.post('/' + research.CONTROL, json=body, headers=as_seat('A'))
        if change is None:
            assert response.status_code == 200
            assert any(research.CONTROL in url for url, _ in calls)
        else:
            assert response.status_code == 403 and not calls
        calls.clear()
        response = await client.post('/' + research.CONTROL, json=request(), headers=as_seat('B'))
        assert response.status_code == 403 and not calls
    finally:
        await client.aclose()
        await pool.aclose()


async def test_real_handler_forwards_bound_subscribe(monkeypatch):
    """With a proven relation the bound subscribe reaches upstream; without one
    or with arguments it still stops before the transport."""
    from tests.conftest import ACCOUNT, as_seat
    from tests.final_harness import setup
    pool, client, calls, _ = setup(monkeypatch)
    a = pool.ledger(ACCOUNT).scoped('A', '')
    a.claim(FIXTURE['parent_id'], 'A')
    body = copy.deepcopy(FIXTURE['control_request'])
    body['params'] = {'name': 'subscribe', 'arguments': {}}
    try:
        response = await client.post('/' + research.CONTROL, json=body, headers=as_seat('A'))
        assert response.status_code == 403 and not calls      # no relation learned yet
        learn(a)
        response = await client.post('/' + research.CONTROL, json=body, headers=as_seat('A'))
        assert response.status_code == 200
        assert any(research.CONTROL in url for url, _ in calls)
        body['params']['arguments'] = {'session_id': FIXTURE['session_id']}
        calls.clear()
        response = await client.post('/' + research.CONTROL, json=body, headers=as_seat('A'))
        assert response.status_code == 403 and not calls
    finally:
        await client.aclose()
        await pool.aclose()


def _launcher(**overrides):
    message = {
        'id': 'tool-message-1',
        'author': {'role': 'tool'},
        'status': 'finished_successfully',
        'metadata': {'invoked_resource': {'resource_uri': research.APP},
                     'chatgpt_sdk': {}},
        'content': {'text': {'session_id': 'session-1'}},
    }
    message.update(overrides)
    return message


def test_a_launcher_without_the_sdk_session_is_still_recognised():
    """2026-11-21 实测：上游只发 content.text.session_id。

    结构日志（MIRROR_RESEARCH_STRUCTURE=1）：
    {"role":"tool","sid":false,"cid":true,"match":false,"why":"session_metadata"}

    旧解析器要求 `chatgpt_sdk.tool_response_metadata.async_task_conversation_id`
    也存在且相等。它不存在时 launcher 认不出来 → 关系不记录 → call_mcp 被自己的
    白名单拒 → 组件停在转圈。这条测试钉住新的接受条件。
    """
    found = research.invocation(_launcher())
    assert found is not None
    tool, session, _ = found
    assert (tool, session) == ('tool-message-1', 'session-1')


def test_both_session_sources_must_agree_when_both_are_present():
    message = _launcher()
    message['metadata']['chatgpt_sdk'] = {
        'tool_response_metadata': {'async_task_conversation_id': 'different-session'}}
    assert research.invocation(message) is None


def test_the_sdk_session_still_wins_when_it_matches():
    message = _launcher()
    message['metadata']['chatgpt_sdk'] = {
        'tool_response_metadata': {'async_task_conversation_id': 'session-1'}}
    found = research.invocation(message)
    assert found is not None and found[1] == 'session-1'


def test_a_launcher_with_no_session_at_all_is_rejected():
    message = _launcher()
    message['content'] = {'text': {}}
    assert research.invocation(message) is None
