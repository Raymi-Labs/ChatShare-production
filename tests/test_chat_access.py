"""Paid Chat context, stable ownership and request lifetime regression checks."""
import asyncio
import json
import uuid

import httpx
import pytest
from starlette.concurrency import run_in_threadpool

from gateway import chat_access
from gateway.identity import local_chat_session
from utils import chat_sessions, configs, globals, store


@pytest.fixture
def contexts(db, monkeypatch):
    monkeypatch.setattr(configs, 'chat_website_origin', 'https://chatshare.test')
    monkeypatch.setattr(configs, 'chat_origins', {'plus': 'https://plus.chatshare.test',
                                               'pro': 'https://pro.chatshare.test'})
    monkeypatch.setattr(configs, 'chat_hosts', {'plus': 'plus.chatshare.test', 'pro': 'pro.chatshare.test'})
    results = {}
    for tier in ('plus', 'pro'):
        store.upsert_account(tier + '-credential', plan_type=tier, status='healthy')
        results[tier] = chat_access.ChatAccess('same-user', tier + '-entitlement', tier,
                                              store.get_account(tier + '-credential')['account_id'], 1)
    return results


def bound(context):
    class Binding:
        def __enter__(self):
            self.token = chat_access._current.set(context)
        def __exit__(self, *args):
            chat_access._current.reset(self.token)
    return Binding()


def test_identity_owner_is_per_user_and_entitlement_not_upstream_account(contexts):
    plus = contexts['plus']
    assert plus.owner != contexts['pro'].owner
    other = chat_access.ChatAccess('other-user', plus.entitlement_id, 'plus', plus.account_id, 1)
    assert plus.owner != other.owner
    rebound = chat_access.ChatAccess(plus.user_id, plus.entitlement_id, 'plus', 'new-account', 2)
    assert plus.owner == rebound.owner


def test_credential_lookup_follows_current_stable_account_after_rotation(contexts):
    with bound(contexts['plus']):
        assert chat_access.credential() == 'plus-credential'
        assert store.rename_account('plus-credential', 'rotated-credential')
        assert chat_access.credential() == 'rotated-credential'


def test_paid_history_survives_rotation_and_never_writes_seed_map(contexts, monkeypatch):
    monkeypatch.setattr(globals, 'seed_map', {})
    from gateway.reverseProxy import save_conversation
    from gateway.conversation_scope import conversation_is_foreign
    conv = str(uuid.uuid4())
    with bound(contexts['plus']):
        assert save_conversation(contexts['plus'].owner, conv, 'Plus conversation')
        assert not conversation_is_foreign(conv, contexts['plus'].owner)
        assert store.rename_account('plus-credential', 'rotated-credential')
        assert [row['id'] for row in chat_access.history()] == [conv]
    with bound(contexts['pro']):
        assert chat_access.history() == []
        assert conversation_is_foreign(conv, contexts['pro'].owner)
        assert not save_conversation(contexts['pro'].owner, conv, 'Cannot steal')
    assert globals.seed_map == {}
    with bound(contexts['plus']):
        assert chat_access.history()[0]['title'] == 'Plus conversation'


def test_rebound_entitlement_does_not_read_old_account_history(contexts):
    plus = contexts['plus']
    with bound(plus):
        assert chat_access.save_conversation(plus.owner, 'old-conversation', 'Old', 'now')
    with bound(chat_access.ChatAccess(plus.user_id, plus.entitlement_id, 'plus', 'replacement', 2)):
        assert chat_access.history() == []


def test_chat_bootstrap_projection_drops_all_private_source_fields(contexts):
    source = {'user': {'id': 'private-user', 'email': 'private@example.test'},
              'account': {'id': 'private-account'}, 'accessToken': 'private-at',
              'sessionToken': 'private-st', 'refreshToken': 'private-rt',
              'newUpstreamCredential': 'private-future'}
    with bound(contexts['plus']):
        projection = local_chat_session(source)
        assert projection['account']['planType'] == 'plus'
        assert 'private-' not in json.dumps(projection)
    assert source['accessToken'] == 'private-at'


@pytest.mark.asyncio
async def test_context_isolated_across_tasks_threadpool_stream_and_reset(contexts, monkeypatch):
    def authorize(secret, host):
        tier = next(key for key, value in configs.chat_hosts.items() if value == host)
        return vars(contexts[tier]) if secret == 'accepted' else None
    monkeypatch.setattr(chat_sessions, 'authorize_session', authorize)
    seen = []

    async def downstream(scope, receive, send):
        expected = chat_access.current()
        await asyncio.sleep(0)
        assert await run_in_threadpool(chat_access.current) == expected
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
        await asyncio.sleep(0)
        assert chat_access.current() == expected
        seen.append(expected.tier)
        await send({'type': 'http.response.body', 'body': expected.tier.encode()})

    boundary = chat_access.ChatAccessBoundary(downstream)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=boundary)) as client:
        tiers = ['plus', 'pro'] * 5
        responses = await asyncio.gather(*(client.get(configs.chat_origins[tier] + '/',
            headers={'cookie': '__Host-chatshare-session=accepted'}) for tier in tiers))
        assert [r.text for r in responses] == tiers
        denied = await client.get(configs.chat_origins['plus'] + '/')
        assert denied.status_code == 401
    assert sorted(seen) == sorted(tiers)
    assert chat_access.current() is None


@pytest.mark.asyncio
async def test_context_reset_on_downstream_exception(contexts, monkeypatch):
    monkeypatch.setattr(chat_sessions, 'authorize_session', lambda *a: vars(contexts['plus']))
    async def broken(scope, receive, send):
        assert chat_access.current() == contexts['plus']
        raise RuntimeError('synthetic downstream failure')
    boundary = chat_access.ChatAccessBoundary(broken)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=boundary)) as client:
        with pytest.raises(RuntimeError):
            await client.get(configs.chat_origins['plus'])
    assert chat_access.current() is None


@pytest.mark.asyncio
async def test_websocket_closed_before_legacy_relay(contexts):
    async def forbidden(*args):
        pytest.fail('Unimplemented Chat WS must not reach legacy relay')
    sent = []
    async def send(message):
        sent.append(message)
    await chat_access.ChatAccessBoundary(forbidden)(
        {'type': 'websocket', 'path': '/ws/chat',
         'headers': [(b'host', b'plus.chatshare.test')]}, None, send)
    assert sent == [{'type': 'websocket.close', 'code': 1008}]


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['/backend-api/settings/user', '/backend-alt/conversations',
                                 '/api/auth/session', '/?token=old-seed'])
async def test_website_cannot_bypass_chat_host_with_old_seed(contexts, path):
    async def forbidden(*args):
        pytest.fail('Website seed reached old gateway')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(
            app=chat_access.ChatAccessBoundary(forbidden))) as client:
        response = await client.get('https://chatshare.test' + path,
                                    headers={'cookie': 'token=old-seed'})
        assert response.status_code == 403


def test_tier_policy_uses_selected_entitlement_not_users_highest_tier(contexts):
    from utils.tiers import resolve_user_tier
    with bound(contexts['plus']):
        assert resolve_user_tier(contexts['plus'].owner) == 'plus'
    with bound(contexts['pro']):
        assert resolve_user_tier(contexts['pro'].owner) == 'pro'


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['/cdn/assets/sprites-shell-12345678.svg',
                                 '/assets/client-ab12cd34.js', '/cdn/assets/font-1234.woff2'])
async def test_public_assets_keep_browser_cache_without_session(contexts, monkeypatch, path):
    def unexpected(*args):
        pytest.fail('Public assets must not depend on account/session readiness')
    monkeypatch.setattr(chat_sessions, 'authorize_session', unexpected)
    async def asset(scope, receive, send):
        assert chat_access.current() is None
        await send({'type': 'http.response.start', 'status': 200,
                    'headers': [(b'cache-control', b'public, max-age=31536000, immutable')]})
        await send({'type': 'http.response.body', 'body': b'public asset'})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(
            app=chat_access.ChatAccessBoundary(asset))) as client:
        response = await client.get(configs.chat_origins['plus'] + path)
    assert response.status_code == 200
    assert 'immutable' in response.headers['cache-control']


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['/backend-api/conversation/123', '/backend-api/me',
                                 '/backend-api/assets/private.svg', '/assets/private.json'])
async def test_private_paths_never_gain_public_asset_bypass(contexts, path):
    async def forbidden(*args):
        pytest.fail('Private path bypassed authorization')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(
            app=chat_access.ChatAccessBoundary(forbidden))) as client:
        response = await client.get(configs.chat_origins['plus'] + path)
    assert response.status_code == 401
