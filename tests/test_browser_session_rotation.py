"""Browser projection preserves one identity without changing upstream routing."""
import asyncio
import copy
import json

import pytest

from gateway import backend, chat_access, identity, reverseProxy
from utils import store
from test_identity_scrub_policy import conversation_upstream, _proxy_request, _FakeClient, _FakeUpstream


@pytest.fixture
def bound_account(db, make_access_token):
    token = make_access_token(account_id='selected-upstream', user_id='owner-upstream', plan_type='pro')
    store.upsert_account(token, plan_type='pro', status='healthy', refresh_info=json.dumps({
        'credential_set': {'access_token': token}}))
    row = store.get_account_snapshot(token=token)
    context = chat_access.ChatAccess('local-user', 'local-entitlement', 'pro', row['account_id'], 1)
    handle = chat_access._current.set(context)
    try:
        yield context, token
    finally:
        chat_access._current.reset(handle)


def test_multiple_workspaces_expose_only_selected_capabilities_and_are_idempotent(bound_account):
    def item(aid, tier):
        return {'account': {'account_id': aid, 'account_user_id': 'owner__' + aid,
                            'plan_type': tier, 'is_deactivated': False},
                'features': ['search', 'images'], 'limits': {'messages': 20}}
    payload = {'accounts': {'other-upstream': item('other-upstream', 'plus'),
                             'selected-upstream': item('selected-upstream', 'pro')},
               'account_ordering': ['other-upstream', 'selected-upstream']}
    session = identity.local_chat_session({})
    aid = session['account']['id']
    first = copy.deepcopy(backend.sanitize_account_check(payload))
    assert first['account_ordering'] == [aid]
    assert list(first['accounts']) == [aid]
    selected = first['accounts'][aid]
    assert selected['account']['plan_type'] == 'pro'
    assert selected['account']['account_user_id'] == session['user']['id'] + '__' + aid
    assert selected['features'] == ['search', 'images'] and selected['limits'] == {'messages': 20}
    assert 'upstream' not in json.dumps(first)
    assert backend.sanitize_account_check(payload) == first


@pytest.mark.parametrize('path', ['backend-api/me', 'backend-alt/me'])
def test_me_uses_bootstrap_user_but_never_rewrites_conversation_ids(bound_account, path):
    source = {'id': 'owner-upstream', 'user_id': 'owner-upstream', 'email': 'owner@example.test',
              'features': ['search'], 'conversation_id': 'untouched-conversation',
              'message': {'id': 'untouched-message'}}
    result = json.loads(reverseProxy._rewrite_and_scrub(
        json.dumps(source), path=path, base_url='https://chatgpt.com', petrol='https',
        origin_host='pro.chatshare.test', seed_cookie='local-owner', content_type='application/json'))
    user = identity.local_chat_session({})['user']
    assert result['id'] == result['user_id'] == user['id']
    assert result['email'] == user['email'] and result['features'] == ['search']
    assert result['conversation_id'] == source['conversation_id']
    assert result['message']['id'] == source['message']['id']


def test_proxy_uses_returned_rotation_cookie_jar_and_real_workspace(
        bound_account, conversation_upstream, monkeypatch):
    _, access = bound_account
    seen = []
    context = {'session': {'accessToken': access}, 'req_token': 'sess-rotated-request',
               'cookies': {'__Secure-next-auth.session-token': 'rotated-jar'},
               'revision': 'revision'}

    async def refreshed(*args, **kwargs):
        return context

    async def request(method, url, **kwargs):
        seen.append(kwargs)
        return _FakeUpstream(b'{"id":"owner-upstream"}', 'application/json'), _FakeClient()

    monkeypatch.setattr(reverseProxy, 'refresh_cached_frontend', refreshed)
    monkeypatch.setattr(reverseProxy, '_request_with_retry', request)
    monkeypatch.setattr(reverseProxy, 'get_session_cookie', lambda *args: pytest.fail('Do not reread retired cookie keys'))
    response = asyncio.run(reverseProxy.chatgpt_reverse_proxy(_proxy_request('backend-api/me'), 'backend-api/me'))
    assert response.status_code == 200 and len(seen) == 1
    assert seen[0]['cookies'] == context['cookies']
    assert seen[0]['headers']['authorization'] == 'Bearer ' + access
    assert seen[0]['headers']['chatgpt-account-id'] == 'selected-upstream'
    assert json.loads(response.body)['id'] == identity.local_chat_session({})['user']['id']
    assert 'rotated-jar' not in response.body.decode()


def test_auth_session_tracks_rotation_during_token_verification(db, monkeypatch, make_access_token):
    from gateway import frontend_sync
    from utils import credential_maintenance as maintenance

    old = 'sess-before-verification'
    access = make_access_token()
    store.upsert_account(old, plan_type='plus', status='healthy', refresh_info=json.dumps({
        'credential_set': {'session_token': old, 'access_token': access}}))
    observed = []

    async def resolve(_):
        return old

    async def verify(_):
        lease = maintenance.acquire(old, 'st')
        maintenance.succeed(lease, {'session_token': 'sess-after-verification', 'access_token': access})
        return access

    async def frontend(req, at, fingerprint, **kwargs):
        observed.append(req)
        assert req == 'sess-after-verification'
        return {'session': {'user': {'id': 'safe'}, 'account': {'id': 'safe-workspace'}}}

    monkeypatch.setattr(backend, 'resolve_seed_token', lambda _: 'owner')
    monkeypatch.setattr(backend, 'get_real_req_token', resolve)
    monkeypatch.setattr(backend, 'verify_token', verify)
    monkeypatch.setattr(backend, 'get_fp', lambda _: {})
    monkeypatch.setattr(frontend_sync, 'get_frontend_context', frontend)
    response = asyncio.run(backend.auth_session(_proxy_request('api/auth/session')))
    assert response.status_code == 200 and len(observed) == 1
    assert b'sess-after-verification' not in response.body


def test_missing_selected_workspace_cannot_offer_a_foreign_singleton(bound_account):
    payload = {'accounts': {'foreign': {'account': {'account_id': 'foreign', 'plan_type': 'pro'}}},
               'account_ordering': ['foreign']}
    result = backend.sanitize_account_check(payload)
    assert result['accounts'] == {} and result['account_ordering'] == []
