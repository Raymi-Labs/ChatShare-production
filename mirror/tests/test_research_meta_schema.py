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
    'subscribe', 'argument', 'params', 'binding', 'no_relation'])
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
    elif change == 'subscribe':
        body['params']['name'] = meta['openai/action_name'] = 'subscribe'
    elif change == 'argument': body['params']['arguments']['unknown'] = True
    elif change == 'params': body['params']['unknown'] = True
    elif change == 'binding': ledger.bind('A', 'b-3')
    assert not permitted(a, body)


@pytest.mark.parametrize('change', [None, 'action', 'connector', 'unknown', 'type', 'session', 'subscribe'])
async def test_real_handler_metadata_poll_and_foreign_rejection(monkeypatch, change):
    from tests.final_harness import setup
    from tests.conftest import ACCOUNT, as_seat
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
        elif change == 'subscribe': body['params']['name'] = meta['openai/action_name'] = 'subscribe'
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
