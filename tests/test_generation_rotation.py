"""Generation helpers retain one proven account across request-local ST refresh."""
import asyncio
import json

import pytest
from fastapi import HTTPException, Request

from gateway import f_conversation_gateway as fc, generation, chat_access
from utils import credential_maintenance as maintenance, store


@pytest.fixture
def rotation(db, make_access_token, monkeypatch):
    old, new = 'sess-before-generation-refresh', 'sess-after-generation-refresh'
    access = make_access_token(account_id='original-upstream', user_id='original-user', plan_type='plus')
    store.upsert_account(old, status='healthy', plan_type='plus', refresh_info=json.dumps({
        'credential_set': {'session_token': old, 'access_token': access}}))
    aid = store.get_account(old)['account_id']
    observed = {'fp': [], 'cookies': [], 'verify': [], 'frontend': []}
    def rotate():
        lease = maintenance.acquire(old, 'st')
        assert lease
        maintenance.succeed(lease, {'session_token': new, 'access_token': access})
        assert store.get_account(old) is None
        assert store.get_account(new)['account_id'] == aid
    def fingerprint(key):
        observed['fp'].append(key)
        return {'user-agent': 'synthetic-browser', 'proxy_url': 'http://proxy.invalid/' + key}
    def cookies(key, *_):
        observed['cookies'].append(key)
        return {'old-cache-only': 'must-not-override-authoritative-context'}
    monkeypatch.setattr(fc, 'get_fp', fingerprint)
    monkeypatch.setattr(fc, 'get_session_cookie', cookies)
    monkeypatch.setattr(fc, '_sentinel_cookie_cache', {})
    monkeypatch.setattr(fc, '_sentinel_cache', {})
    return old, new, access, aid, rotate, observed


def request():
    result = Request({'type': 'http', 'method': 'POST', 'path': '/backend-api/f/conversation/prepare',
                      'headers': [], 'query_string': b'', 'scheme': 'https'})
    result._body = json.dumps({'model': 'synthetic-chat', 'messages': []}).encode()
    return result


@pytest.mark.parametrize('stage', ['verify', 'frontend'])
def test_prepare_uses_rotated_account_for_work_and_authoritative_cookie_jar(rotation, monkeypatch, stage):
    old, new, access, _, rotate, seen = rotation
    async def verify(key):
        seen['verify'].append(key)
        if stage == 'verify':
            rotate()
        return access
    async def frontend(key, *_):
        seen['frontend'].append(key)
        if stage == 'frontend':
            rotate()
        return {'req_token': new, 'session': {'accessToken': access},
                'cookies': {'__Secure-next-auth.session-token': 'new-cookie-jar'}}
    async def resolve(_):
        return old
    checks = []
    async def work(body, **kwargs):
        checks.append(kwargs)
    monkeypatch.setattr(fc, 'verify_token', verify)
    monkeypatch.setattr(fc, 'refresh_cached_frontend', frontend)
    monkeypatch.setattr(fc, 'resolve_seed_token', lambda _: 'synthetic-seed')
    monkeypatch.setattr(fc, 'get_real_req_token_wrapper', resolve)
    monkeypatch.setattr(fc, 'enforce_tier', lambda *_: None)
    monkeypatch.setattr(fc, 'enforce_work_policy', work)
    monkeypatch.setattr(fc, 'pick_chatgpt_base_url', lambda: 'https://chatgpt.com')
    result = asyncio.run(fc.f_conversation_prepare(request()))
    assert result['conduit_token'] and len(checks) == 1
    assert checks[0]['account'] == new
    assert checks[0]['fp']['proxy_url'].endswith(new)
    assert checks[0]['cookies'] == {'__Secure-next-auth.session-token': 'new-cookie-jar'}
    assert checks[0]['headers']['authorization'] == 'Bearer ' + access
    assert seen['cookies'] == [new]
    assert seen['verify'] == [old]
    assert seen['frontend'] == [new if stage == 'verify' else old]
    assert store.get_account(old) is None


def test_sentinel_prepare_caches_only_the_rotated_account(rotation, monkeypatch):
    old, new, access, _, rotate, _ = rotation
    async def verify(_):
        rotate()
        return access
    async def frontend(*_):
        return {'session': {'accessToken': access}, 'cookies': {}}
    async def resolve(_):
        return old
    class Remote:
        async def close(self):
            pass
    seen = []
    async def sentinel(req, at, key, headers, fp, cookies):
        seen.append(key)
        return 'sentinel-proof', '', '', Remote(), Remote(), '', ''
    monkeypatch.setattr(fc, 'verify_token', verify)
    monkeypatch.setattr(fc, 'refresh_cached_frontend', frontend)
    monkeypatch.setattr(fc, 'resolve_seed_token', lambda _: 'synthetic-seed')
    monkeypatch.setattr(fc, 'get_real_req_token_wrapper', resolve)
    monkeypatch.setattr(fc, '_server_sentinel', sentinel)
    monkeypatch.setattr(fc, 'pick_chatgpt_base_url', lambda: 'https://chatgpt.com')
    asyncio.run(fc.f_sentinel_prepare(request()))
    assert seen == [new]
    assert set(fc._sentinel_cache) == {new}
    assert store.get_account(old) is None


def test_retired_token_cannot_be_admitted_by_attaching_a_current_trial_context(rotation, monkeypatch):
    old, _, _, aid, rotate, _ = rotation
    rotate()
    handle = chat_access._current.set(chat_access.ChatAccess('synthetic-user', 'trial', 'plus', aid, 0))
    monkeypatch.setattr(generation.trials, 'reserve', lambda *_args, **_kwargs: pytest.fail('Must reject before quota reservation'))
    try:
        with pytest.raises(HTTPException) as caught:
            asyncio.run(generation.admit_generation(request(), old, 'synthetic-seed'))
        assert caught.value.status_code == 409
    finally:
        chat_access._current.reset(handle)


def test_legacy_proxy_continues_ssr_rotation_without_old_key_alias(rotation, monkeypatch):
    from gateway import reverseProxy as proxy
    from test_identity_scrub_policy import _proxy_request, _FakeClient, _FakeUpstream
    old, new, access, _, rotate, _ = rotation
    async def resolve(_):
        return old
    async def verify(_):
        return access
    async def frontend(key, *_):
        assert key == old
        rotate()
        return {'session': {'accessToken': access}, 'req_token': new,
                'cookies': {'__Secure-next-auth.session-token': 'fresh-cookie'}}
    seen = []
    async def transport(method, url, **kwargs):
        seen.append(kwargs)
        return _FakeUpstream(b'{"ok":true}', 'application/json'), _FakeClient()
    monkeypatch.setattr(proxy, 'get_real_req_token', resolve)
    monkeypatch.setattr(proxy, 'verify_token', verify)
    monkeypatch.setattr(proxy, 'refresh_cached_frontend', frontend)
    monkeypatch.setattr(proxy, 'enforce_tier', lambda *_: None)
    monkeypatch.setattr(proxy, 'get_fp', lambda key: {'user-agent': key})
    monkeypatch.setattr(proxy, 'pick_chatgpt_base_url', lambda: 'https://chatgpt.com')
    monkeypatch.setattr(proxy, '_request_with_retry', transport)
    response = asyncio.run(proxy.chatgpt_reverse_proxy(
        _proxy_request('backend-api/settings/user'), 'backend-api/settings/user'))
    assert response.status_code == 200 and len(seen) == 1
    assert seen[0]['headers']['user-agent'] == new
    assert seen[0]['headers']['authorization'] == 'Bearer ' + access
    assert seen[0]['cookies'] == {'__Secure-next-auth.session-token': 'fresh-cookie'}
    assert store.get_account(old) is None
