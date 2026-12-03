"""A prepared Sentinel capability authorizes at most one submitted turn.

Real prepare and conversation handlers; only upstream transport and existing
identity/admission adapters are synthetic, as in test_chat_protection. This is
not an authorization or browser test and never connects to a remote service.
"""
import asyncio
from types import SimpleNamespace

import pytest

from gateway import f_conversation_gateway as fc
from test_relay_diagnostics import BODY, _request, _FakeClient, _FakeUpstreamResponse


@pytest.fixture
def transport(monkeypatch):
    state = SimpleNamespace(issued=[], submitted=[], statuses=[], concurrent=False)
    barrier = asyncio.Event()

    class Client(_FakeClient):
        async def post_stream(self, url, **kwargs):
            assert url == 'https://upstream.test/backend-api/conversation'
            headers = kwargs['headers']
            state.submitted.append(tuple(headers.get(key) for key in (
                'openai-sentinel-chat-requirements-token',
                'openai-sentinel-proof-token', 'openai-sentinel-turnstile-token')))
            if state.concurrent:
                if len(state.submitted) == 2:
                    barrier.set()
                await asyncio.wait_for(barrier.wait(), 2)
            status = state.statuses.pop(0) if state.statuses else 200
            return _FakeUpstreamResponse([b'data: [DONE]\n\n'], status_code=status)

    client = Client(_FakeUpstreamResponse([]))

    async def context(*_):
        return {}, {'proxy_url':'http://synthetic.invalid', 'impersonate':'chrome'}, {}, 'synthetic-access'

    async def resolve(*_):
        return 'synthetic-account'

    async def noop(*_, **__):
        return None

    async def sentinel(*_):
        index = len(state.issued) + 1
        tokens = (f'chat-{index}', f'proof-{index}', f'turnstile-{index}')
        state.issued.append(tokens)
        return (*tokens, client, client, '', '')

    monkeypatch.setattr(fc, 'resolve_seed_token', lambda _: 's' * 45)
    monkeypatch.setattr(fc, 'enforce_tier', lambda *_: None)
    monkeypatch.setattr(fc, 'enforce_work_policy', noop)
    monkeypatch.setattr(fc, 'get_real_req_token_wrapper', resolve)
    monkeypatch.setattr(fc, '_upstream_context', context)
    monkeypatch.setattr(fc, 'admit_generation', noop)
    monkeypatch.setattr(fc, '_server_sentinel', sentinel)
    monkeypatch.setattr(fc, 'Client', lambda **_: client)
    monkeypatch.setattr(fc, 'pick_chatgpt_base_url', lambda: 'https://upstream.test')
    monkeypatch.setattr(fc, '_sentinel_cache', {})
    monkeypatch.setattr(fc, '_sentinel_cookie_cache', {})
    monkeypatch.setattr(fc, 'sentinel_cache_ttl', 300)
    monkeypatch.setattr(fc, 'sentinel_proxy_url_list', [])
    return state


async def prepare():
    result = await fc.f_sentinel_prepare(_request({}))
    assert result['prepare_token']


async def turn():
    response = await fc.f_conversation(_request(BODY))

    async def send(_):
        pass

    async def receive():
        await asyncio.Future()

    await response({'type':'http'}, receive, send)
    return response.status_code


async def test_prepared_token_consumed_once_and_new_prepare_is_available(transport):
    await prepare()
    assert transport.submitted == [], 'Preparation must not generate content'
    assert await turn() == 200
    assert transport.submitted == [transport.issued[0]], 'First turn should use its preparation'
    assert await turn() == 200
    assert len(transport.issued) == 2, 'Next turn must obtain a fresh token without another preparation'
    assert transport.submitted == transport.issued
    await prepare()
    assert len(transport.issued) == 3
    assert await turn() == 200
    assert transport.submitted == transport.issued, 'New preparation should be consumed on its first turn'


async def test_concurrent_turns_cannot_share_the_prepared_token(transport):
    await prepare()
    transport.concurrent = True
    assert await asyncio.gather(turn(), turn()) == [200, 200]
    assert len(transport.submitted) == 2
    assert len(set(transport.submitted)) == 2, 'Concurrent requests reused one prepared capability'
    assert transport.submitted.count(transport.issued[0]) == 1
    assert len(transport.issued) == 2


async def test_rejected_turn_does_not_retry_or_reuse_its_token(transport):
    await prepare()
    transport.statuses = [403, 200]
    assert await turn() == 403
    assert transport.submitted == [transport.issued[0]], 'A rejected generation must not be replayed'
    assert await turn() == 200
    assert len(transport.submitted) == 2
    assert len(transport.issued) == 2, 'Failed generation token remained reusable'
    assert transport.submitted == transport.issued
