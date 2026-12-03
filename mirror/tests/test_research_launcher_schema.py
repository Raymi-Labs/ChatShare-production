"""Only the observed launcher metadata may extend the research wire schema.

Live get_state requests contain launcher_host; the loaded ChatGPT call builder
in /cdn/assets/956483.07130e2eed.js sets that enum to the literal "chatgpt".
"""
import copy
import json

import pytest
from starlette.datastructures import QueryParams

from mirror import research
from tests.test_final_research import FIXTURE, bound, learn


def permitted(book, body):
    return research.authorize(book, 'A', research.CONTROL, 'POST',
                              QueryParams(), json.dumps(body).encode())


def test_known_launcher_metadata_preserves_research_binding(tmp_path):
    _, a, b = bound(tmp_path)
    learn(a)
    body = copy.deepcopy(FIXTURE['control_request'])
    body['launcher_host'] = 'chatgpt'
    assert permitted(a, body)
    assert not research.authorize(b, 'B', research.CONTROL, 'POST',
                                 QueryParams(), json.dumps(body).encode())


@pytest.mark.parametrize('value', [None, False, 1, [], {}, '', 'evil.test',
    'https://evil.test', 'chatgpt.evil.test', 'CHATGPT', 'chatgpt ', ' chatgpt'])
def test_unknown_launcher_value_or_type_fails_closed(tmp_path, value):
    _, a, _ = bound(tmp_path)
    learn(a)
    body = copy.deepcopy(FIXTURE['control_request'])
    body['launcher_host'] = value
    assert not permitted(a, body)


@pytest.mark.parametrize('change', ['unknown_key', 'session', 'tool',
                                    'subscribe_arguments', 'binding'])
def test_launcher_never_grants_new_reference_or_unknown_schema(tmp_path, change):
    book, a, _ = bound(tmp_path)
    learn(a)
    body = copy.deepcopy(FIXTURE['control_request'])
    body['launcher_host'] = 'chatgpt'
    if change == 'unknown_key': body['unexpected'] = 'not allowed'
    elif change == 'session': body['params']['arguments']['session_id'] = 'foreign-session'
    elif change == 'tool': body['message_id'] = 'foreign-tool'
    elif change == 'subscribe_arguments':
        # The bound relation is what admits subscribe; carrying the poll's
        # session_id is not the observed shape and stays closed.
        body['params']['name'] = 'subscribe'
    else: book.bind('A', 'b-3')
    assert not permitted(a, body)


def test_launcher_metadata_does_not_widen_subscribe(tmp_path):
    _, a, _ = bound(tmp_path)
    learn(a)
    body = copy.deepcopy(FIXTURE['control_request'])
    body['launcher_host'] = 'chatgpt'
    body['params'] = {'name': 'subscribe', 'arguments': {},
                      '_meta': {'openai/action_name': 'subscribe',
                                'openai/connector_id': 'connector_openai_deep_research'}}
    assert permitted(a, body)
    body['params']['arguments'] = {'session_id': FIXTURE['session_id']}
    assert not permitted(a, body)


@pytest.mark.parametrize('key', ['app_uri', 'method', 'params', 'conversation_id', 'message_id'])
def test_launcher_does_not_replace_required_fields(tmp_path, key):
    _, a, _ = bound(tmp_path)
    learn(a)
    body = copy.deepcopy(FIXTURE['control_request'])
    body['launcher_host'] = 'chatgpt'
    del body[key]
    assert not permitted(a, body)


@pytest.mark.parametrize('change', [None, 'host', 'type', 'schema', 'session', 'tool', 'seat'])
async def test_launcher_request_router_preserves_upstream_boundary(monkeypatch, change):
    from tests.final_harness import setup
    from tests.conftest import as_seat, ACCOUNT
    pool, client, calls, _ = setup(monkeypatch)
    a = pool.ledger(ACCOUNT).scoped('A', '')
    a.claim(FIXTURE['parent_id'], 'A')
    learn(a)
    body = copy.deepcopy(FIXTURE['control_request'])
    body['launcher_host'] = 'chatgpt'
    if change == 'host': body['launcher_host'] = 'evil.test'
    elif change == 'type': body['launcher_host'] = ['chatgpt']
    elif change == 'schema': body['unexpected'] = True
    elif change == 'session': body['params']['arguments']['session_id'] = 'foreign-session'
    elif change == 'tool': body['message_id'] = 'foreign-tool'
    try:
        response = await client.post('/' + research.CONTROL, json=body,
                                     headers=as_seat('B' if change == 'seat' else 'A'))
        if change is None:
            assert response.status_code == 200
            assert any(research.CONTROL in url for url, _ in calls)
        else:
            assert response.status_code == 403
            assert not calls  # Includes token refresh: reject before Gate access.
    finally:
        await client.aclose()
        await pool.aclose()
