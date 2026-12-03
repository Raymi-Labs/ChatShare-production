"""Measured research socket metadata reuses real host/device-bound references."""
from contextlib import contextmanager
import copy
import json
from urllib.parse import urlsplit

from fastapi import HTTPException
import pytest
from starlette.requests import Request

from gateway import chat_access, reverseProxy, ws_relay
from test_chat_ws_sessions import HOST, NOW, UPSTREAM, session
from utils import chat_sessions, store

PATH = 'backend-api/conversations/11111111-1111-4111-8111-111111111111'


def message(url=UPSTREAM):
    return {'id': 'message-stable-id', 'author': {'role': 'tool'},
            'metadata': {'chatgpt_sdk': {'tool_response_metadata': {
                'websocket_url': url, 'async_task_conversation_id': 'research-stable-session'},
                'widget_state': json.dumps({'quoted_socket': UPSTREAM})}},
            'content': {'parts': ['Quoted example: ' + UPSTREAM], 'websocket_url': UPSTREAM}}


def metadata(payload):
    return payload['metadata']['chatgpt_sdk']['tool_response_metadata']


@contextmanager
def bound(secret):
    context = chat_sessions.authorize_session(secret, HOST)
    assert context
    token = chat_access._current.set(chat_access.ChatAccess(**context))
    request = Request({'type': 'http', 'scheme': 'https', 'method': 'GET', 'path': '/' + PATH,
                       'query_string': b'', 'headers': [(b'host', HOST.encode()),
                       (b'cookie', ('__Host-chatshare-session=' + secret).encode())]})
    try:
        yield request
    finally:
        chat_access._current.reset(token)


def reference(url):
    parsed = urlsplit(url)
    assert parsed.scheme == 'wss' and parsed.netloc == HOST
    assert parsed.query == '' and 'private' not in url
    return parsed.path.rsplit('/', 1)[-1]


@pytest.mark.parametrize('shape', ['message', 'single', 'messages', 'mapping', 'list'])
def test_supported_parent_history_shapes_keep_data_and_replace_only_capability(session, shape):
    original = message()
    wrapped = {'message': {'message': original}, 'single': original, 'messages': {'messages': [original]},
               'mapping': {'mapping': {'node': {'message': original}, 'root': {'message': None}}},
               'list': [original]}[shape]
    with bound(session.secret) as request:
        raw = ws_relay.rewrite_history_socket_urls(json.dumps(wrapped), path=PATH, request=request)
    result = json.loads(raw)
    result_message = {'message': lambda: result['message'], 'single': lambda: result,
                      'messages': lambda: result['messages'][0], 'mapping': lambda: result['mapping']['node']['message'],
                      'list': lambda: result[0]}[shape]()
    ref = reference(metadata(result_message)['websocket_url'])
    assert chat_sessions.resolve_socket_reference(ref, session.secret, HOST) == UPSTREAM
    metadata(result_message)['websocket_url'] = UPSTREAM
    assert result_message == original
    assert result == wrapped


@pytest.mark.parametrize('url', ['wss://attacker.test/research?verify=secret',
                                'wss://ws.chatgpt.com.attacker.test/x',
                                'ws://ws.chatgpt.com/x',
                                'wss://user:password@ws.chatgpt.com/x'])
def test_unknown_socket_origin_is_rejected_without_issuing_reference(session, url):
    with bound(session.secret) as request:
        with pytest.raises(HTTPException) as exc:
            ws_relay.rewrite_history_socket_urls(json.dumps({'messages': [message(url)]}), path=PATH, request=request)
    assert exc.value.status_code == 502
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM chat_socket_refs').fetchone()[0] == 0


def test_cached_raw_history_reissues_for_each_device_and_never_stores_references_in_raw(session):
    raw = json.dumps({'messages': [message()]})
    refs = []
    for secret in (session.secret, session.other):
        with bound(secret) as request:
            rewritten = reverseProxy._rewrite_and_scrub(
                raw, path=PATH, base_url='https://chatgpt.com', petrol='https', origin_host=HOST,
                seed_cookie=chat_access.current().owner, content_type='application/json', request=request)
        ref = reference(metadata(json.loads(rewritten)['messages'][0])['websocket_url'])
        assert chat_sessions.resolve_socket_reference(ref, secret, HOST) == UPSTREAM
        refs.append(ref)
    assert refs[0] != refs[1]
    assert chat_sessions.resolve_socket_reference(refs[0], session.other, HOST) is None
    assert chat_sessions.resolve_socket_reference(refs[1], session.secret, HOST) is None
    assert '/ws-relay/' not in raw


def test_trial_uses_same_opaque_reference_without_creating_formal_seat(session):
    from test_memory_fixture_support import prepared_memory_off, benefits_account
    store.upsert_account("socket-benefits", plan_type="plus", status="healthy")
    prepared_memory_off("socket-benefits", now=NOW)
    benefits_account("socket-benefits", now=NOW)
    store.create_user_with_trial('trial-socket@example.test', password_hash='synthetic', seed='trial-socket-seed',
                                 status='active', trial_tier='plus', trial_total=3)
    store.create_user_session('trial-device', 'trial-socket@example.test', now=NOW, expires_at=NOW + 7200)
    nonce = 'trial-socket-' + 'x' * 32
    code = chat_sessions.issue_exchange('trial-device', 'trial', HOST, nonce, now=NOW)
    secret = chat_sessions.consume_exchange(code, HOST, nonce, now=NOW)
    assert secret
    with store._connect() as conn:
        seats_before = conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0]
    with bound(secret) as request:
        assert chat_access.current().is_trial
        rewritten = ws_relay.rewrite_history_socket_urls(json.dumps(message()), path=PATH, request=request)
    ref = reference(metadata(json.loads(rewritten))['websocket_url'])
    assert chat_sessions.resolve_socket_reference(ref, secret, HOST) == UPSTREAM
    assert chat_sessions.resolve_socket_reference(ref, session.secret, HOST) is None
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0] == seats_before


@pytest.mark.parametrize('path', ['backend-api/ecosystem/call_mcp', 'backend-api/accounts/check',
                                 'backend-api/conversations', 'backend-api/conversation'])
def test_unmeasured_envelopes_are_not_recursively_rewritten(session, path):
    raw = json.dumps({'messages': [message()], '_meta': {'websocket_url': UPSTREAM}}, indent=2)
    with bound(session.secret) as request:
        assert ws_relay.rewrite_history_socket_urls(raw, path=path, request=request) == raw


def test_malformed_and_non_control_history_are_byte_preserving(session):
    raw_message = copy.deepcopy(message())
    metadata(raw_message).pop('websocket_url')
    examples = ['not JSON', '["quoted ' + UPSTREAM + '"]', json.dumps(raw_message, indent=2)]
    with bound(session.secret) as request:
        for raw in examples:
            assert ws_relay.rewrite_history_socket_urls(raw, path=PATH, request=request) == raw


def test_legacy_history_uses_existing_legacy_relay_contract_without_new_protocol():
    request = Request({'type': 'http', 'scheme': 'http', 'method': 'GET', 'path': '/' + PATH,
                       'query_string': b'', 'headers': [(b'host', b'legacy.local')]})
    original = json.dumps(message()).encode()
    result = ws_relay.rewrite_history_socket_urls(original, path=PATH, request=request)
    assert isinstance(result, bytes)
    url = metadata(json.loads(result))['websocket_url']
    assert url == 'ws://legacy.local/backend-api/celsius/ws-relay/p0/ws/user/private-user?verify=private-verify'
