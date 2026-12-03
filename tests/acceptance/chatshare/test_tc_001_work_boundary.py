"""TC-001 HTTP boundaries backed by the observed Work conversion contract.

Official static JS calls safePost('/tpp/work-handoff/convert') with
conversion_kind, handoff_id, source_conversation_id and work_model_slug.
Conversation GET fixtures expose conversation_origin; tpp marks Work. Synthetic
UUIDs and bodies below exercise real HTTP routes, never a test-only policy API.
WS coverage below uses separately observed pubsub command shapes; no claims
are made about handoff stream continuations or a live browser run.
"""
import importlib
import uuid

import httpx
import pytest

from test_tc_001_work import (
    ACCOUNT, GENERATION_PATHS, MODEL, SEED, WORK_MODEL, UpstreamResponse,
    backend, body, fcg, gateway as gateway, globals, rp, send,
)


@pytest.fixture
def boundary(gateway, monkeypatch, request):
    """Extend the shared local transport with owned conversation detail GETs.

    A unique account per test also makes catalog reads cold, so a foreign-ID
    check cannot appear to precede reads merely because another test cached it.
    """
    suffix = uuid.uuid5(uuid.NAMESPACE_URL, request.node.nodeid).hex
    owned = str(uuid.uuid5(uuid.NAMESPACE_URL, suffix + '/owned'))
    foreign = str(uuid.uuid5(uuid.NAMESPACE_URL, suffix + '/foreign'))
    account_id = 'boundary-account-' + suffix
    gateway.owned = owned
    gateway.foreign = foreign
    gateway.detail = {
        'conversation_id': owned, 'title': 'synthetic conversation',
        'conversation_origin': 'tpp', 'mapping': {}, 'current_node': None,
    }
    monkeypatch.setattr(globals, 'seed_map', {
        SEED: {'token': account_id, 'conversations': [owned]},
        'other-user': {'token': account_id, 'conversations': [foreign]},
    })
    monkeypatch.setattr(globals, 'conversation_map', {})

    class DetailClient(rp.Client):
        async def request(self, method, url, **kwargs):
            assert str(url).startswith('http://tc001-upstream.local/'), url
            route = httpx.URL(url).path
            if method.upper() == 'GET' and route.endswith('/conversation/' + owned):
                gateway.upstream.append(('GET', route, {}))
                return UpstreamResponse(gateway.detail)
            if method.upper() == 'GET' and route.endswith('/conversation/' + foreign):
                gateway.upstream.append(('GET', route, {}))
                return UpstreamResponse(dict(gateway.detail, conversation_id=foreign))
            return await super().request(method, url, **kwargs)

    async def account(seed):
        return account_id

    for module in (rp, backend, fcg):
        monkeypatch.setattr(module, 'Client', DetailClient)
    monkeypatch.setattr(importlib.import_module('utils.Client'), 'Client', DetailClient)
    monkeypatch.setattr(rp, 'get_real_req_token', account)
    monkeypatch.setattr(backend, 'get_real_req_token', account)
    monkeypatch.setattr(fcg, 'get_real_req_token_wrapper', account)
    monkeypatch.setitem(fcg._sentinel_cache, account_id, dict(fcg._sentinel_cache[ACCOUNT]))
    return gateway


def continued(conversation_id, origin):
    payload = body('chat')
    payload['conversation_id'] = conversation_id
    if origin is None:
        payload.pop('conversation_origin')
    return payload


@pytest.mark.parametrize('prefix', ['backend-api', 'backend-alt'])
async def test_tc_001_work_conversion_is_denied_without_any_upstream_or_trial(boundary, prefix):
    payload = {
        'conversion_kind': 'legacy_chat',
        'handoff_id': str(uuid.uuid4()),
        'source_conversation_id': boundary.owned,
        'work_model_slug': WORK_MODEL,
    }
    response = await send(boundary, f'/{prefix}/tpp/work-handoff/convert', payload)
    observed = (response.status_code, boundary.upstream, boundary.reservations)
    assert response.status_code == 403, observed
    assert 'work' in response.text.lower(), response.text
    assert boundary.upstream == [], observed
    assert boundary.reservations == [], observed


@pytest.mark.parametrize('path', GENERATION_PATHS)
@pytest.mark.parametrize('origin', [None, 'chat'], ids=['deleted-origin', 'forged-chat'])
async def test_tc_001_owned_work_history_cannot_be_continued_as_chat(boundary, path, origin):
    response = await send(boundary, path, continued(boundary.owned, origin))
    writes = [call for call in boundary.upstream if call[0] != 'GET']
    observed = (response.status_code, writes, boundary.reservations)
    assert response.status_code == 403, observed
    assert 'work' in response.text.lower(), response.text
    assert writes == [], observed
    assert boundary.reservations == [], observed


@pytest.mark.parametrize('path', GENERATION_PATHS)
async def test_tc_001_foreign_history_rejected_before_catalog_or_detail_read(boundary, path):
    response = await send(boundary, path, continued(boundary.foreign, 'chat'))
    assert response.status_code == 404, response.text
    assert boundary.upstream == [], boundary.upstream
    assert boundary.reservations == [], boundary.reservations


@pytest.mark.parametrize('path', GENERATION_PATHS)
async def test_tc_001_owned_chat_history_can_still_be_continued(boundary, path):
    boundary.detail['conversation_origin'] = None
    response = await send(boundary, path, continued(boundary.owned, None))
    assert response.status_code == 200, response.text
    assert 'tc001-local-answer' in response.text
    assert '[DONE]' in response.text
    writes = [call for call in boundary.upstream if call[0] != 'GET']
    assert len(writes) == 1, writes
    assert writes[0][2]['model'] == MODEL
    assert writes[0][2]['conversation_id'] == boundary.owned
    assert writes[0][2]['conversation_mode'] == {'kind': 'primary_assistant'}


@pytest.mark.parametrize('prefix', ['backend-api', 'backend-alt'])
@pytest.mark.parametrize('origin', ['tpp', None, 'future-origin'])
async def test_tc_001_owned_history_reads_remain_available(boundary, prefix, origin):
    boundary.detail['conversation_origin'] = origin
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=boundary.app),
                                 base_url='http://mirror.test', cookies={'token': SEED}) as client:
        response = await client.get(f'/{prefix}/conversation/{boundary.owned}')
    assert response.status_code == 200, response.text
    assert response.json()['conversation_id'] == boundary.owned
    assert response.json()['conversation_origin'] == origin
    assert not [call for call in boundary.upstream if call[0] != 'GET']
    assert boundary.reservations == []


# Official static source: 4813494d-foacsr09jnvllsoc.js (sha256
# 401821c680ea64b6e39654e2809494154b0f5c74d9a688272ffc039543e79afc),
# Celsius sendCommand serializes [{id, command}] with incrementing integer ids.
# The supported
# commands are connect, presence, subscribe and unsubscribe; batch [] is valid.
# This proves the local relay boundary, not a browser-to-official-server run.
async def relay_frame(monkeypatch, frame):
    import asyncio
    from fastapi import WebSocket
    from gateway import ws_relay

    upstream_frames, outbound = [], []

    class Socket:
        async def send_str(self, value):
            upstream_frames.append(value)

        async def send_bytes(self, value):
            upstream_frames.append(value)

        async def recv(self, **kwargs):
            await asyncio.Future()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class Session:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def ws_connect(self, url, **kwargs):
            return Socket()

    async def egress(seed):
        return 'synthetic-ws-account', None, 'safari15_3'

    monkeypatch.setattr(ws_relay, 'AsyncSession', Session)
    monkeypatch.setattr(ws_relay, '_account_egress', egress)
    monkeypatch.setattr(ws_relay, '_upstream_ws_base', lambda: 'wss://synthetic-ws.test')
    receive_messages = iter([
        {'type': 'websocket.connect'},
        {'type': 'websocket.receive', 'bytes' if isinstance(frame, bytes) else 'text': frame},
        {'type': 'websocket.disconnect', 'code': 1000},
    ])

    async def receive():
        return next(receive_messages)

    async def send_message(message):
        outbound.append(message)

    scope = {
        'type': 'websocket', 'scheme': 'ws', 'path': '/backend-api/celsius/ws-relay/p0/ws/user/synthetic',
        'query_string': b'', 'headers': [(b'cookie', b'token=synthetic-ws-seed')],
        'server': ('mirror.test', 80), 'client': ('127.0.0.1', 1),
    }
    await ws_relay.relay_user_socket(WebSocket(scope, receive, send_message), 'p0/ws/user/synthetic')
    return upstream_frames, outbound


@pytest.mark.parametrize('command', [
    {'type': 'connect', 'presence': {'type': 'presence', 'state': 'foreground'}},
    {'type': 'presence', 'state': 'background'},
    {'type': 'subscribe', 'topic_id': 'conversation-turn-synthetic', 'offset': 'synthetic-offset'},
    {'type': 'unsubscribe', 'topic_id': 'conversation-turn-synthetic'},
    None,
], ids=['connect', 'presence', 'subscribe', 'unsubscribe', 'empty-batch'])
async def test_tc_001_ws_proven_pubsub_commands_are_forwarded_unchanged(monkeypatch, command):
    import json
    frame = json.dumps([] if command is None else [{'id': 1, 'command': command}])
    upstream, outgoing = await relay_frame(monkeypatch, frame)
    assert upstream == [frame]
    assert not [item for item in outgoing if item.get('code') == 1008]


@pytest.mark.parametrize('frame', [
    '[{"id":1,"command":{"type":"conversation","model":"work-model","messages":[]}}]',
    '[{"id":2,"command":{"type":"connect","presence":{"type":"presence","state":"foreground"},"model":"work-model","messages":[]}}]',
    b'unknown-binary-command',
], ids=['generation-command', 'generation-hidden-in-connect', 'unknown-binary'])
async def test_tc_001_ws_non_pubsub_payloads_never_reach_upstream(monkeypatch, frame):
    upstream, outgoing = await relay_frame(monkeypatch, frame)
    assert upstream == [], upstream
    assert any(item.get('type') == 'websocket.close' and item.get('code') == 1008
               for item in outgoing), outgoing
