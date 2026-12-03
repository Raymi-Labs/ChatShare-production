"""TC-004/007: durable ST rotation must preserve the 60-second frontend cache.

Exercise the real SQLite credential row, maintenance lease/CAS, verified auth
and HTML parsing, and cache/prewarm entrypoints. Only official HTTP transport
and clocks are synthetic; no cache entries or maintenance results are injected.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from chatgpt import refreshToken
from gateway import frontend_sync as frontend
from utils import credential_maintenance as maintenance, store
from test_tc_004_maintenance import NOW, ST, Response, env, saved, seed


@pytest.fixture
def cached_account(env, monkeypatch, make_access_token):
    env.old_at = make_access_token(plan_type='pro', exp=NOW + 3600)
    account_id = seed(env, ST)
    store.upsert_account(ST, plan_type='pro')
    clock = [1000.0]
    state = SimpleNamespace(account_id=account_id, clock=clock, auth_calls=[], html_calls=[],
                            initial_access=env.old_at, fingerprint={'impersonate': 'chrome124'})
    monkeypatch.setattr(frontend.time, 'monotonic', lambda: clock[0])
    monkeypatch.setattr(frontend, '_PREWARM_JITTER_SECONDS', 0.0)

    class Jar(dict):
        def set(self, name, value, **kwargs):
            self[name] = value

    class Session:
        def __init__(self, **kwargs):
            self.cookies = Jar()
            self.auth = None

        def get(self, url, **kwargs):
            if url == 'https://chatgpt.com/api/auth/session':
                state.auth_calls.append(dict(self.cookies))
                serial = len(state.auth_calls)
                self.cookies.set(refreshToken.NEXTAUTH_COOKIE_NAME,
                                 'synthetic-cache-rotated-' + str(serial))
                self.auth = {
                    'accessToken': make_access_token(plan_type='pro', exp=NOW + 7200,
                                                     iat=NOW + serial),
                    'account': {'id': 'acc-123', 'planType': 'pro'},
                    'user': {'id': 'u-123'},
                }
                return Response(self.auth, cookies=dict(self.cookies))
            assert url == 'https://chatgpt.com/'
            state.html_calls.append(dict(self.cookies))
            bootstrap = {'authStatus': 'logged_in', 'session': self.auth}
            return Response(text='<script type="application/json" id="client-bootstrap">'
                            + json.dumps(bootstrap) + '</script>')

        def close(self):
            pass

    monkeypatch.setattr(frontend.cffi_requests, 'Session', Session)
    state.initial_html = asyncio.run(frontend.get_frontend_template(
        ST, env.old_at, state.fingerprint))
    row, meta = saved(account_id)
    assert row['token'] == 'sess-synthetic-cache-rotated-1'
    assert meta['credential_set']['session_token'] == row['token']
    assert len(state.auth_calls) == len(state.html_calls) == 1
    return state


def read_current(state, *, fingerprint=None):
    row, meta = saved(state.account_id)
    return asyncio.run(frontend.get_frontend_template(
        row['token'], meta['credential_set']['access_token'],
        state.fingerprint if fingerprint is None else fingerprint))


def test_tc_004_rotated_current_credential_uses_fresh_frontend_without_renewal(cached_account):
    state = cached_account
    version = saved(state.account_id)[0]['credential_version']
    state.clock[0] += 10
    read_current(state)
    assert len(state.auth_calls) == len(state.html_calls) == 1, (
        'Reading the latest credential 10 seconds after verified ST rotation repeated official auth/HTML')
    assert saved(state.account_id)[0]['credential_version'] == version, (
        'An ordinary cache hit must not create another credential-maintenance version')


def test_tc_004_retired_credential_cannot_retrieve_rotated_cookie_jar(cached_account):
    state = cached_account
    row, meta = saved(state.account_id)
    assert row['token'] != ST
    assert frontend.get_cached_frontend(row['token'], meta['credential_set']['access_token'])
    assert frontend.get_cached_frontend(ST, state.initial_access) is None, (
        'The retired request credential still authorizes a cache entry carrying the rotated session')
    assert frontend.get_session_cookie(ST, state.initial_access) == {}


def test_tc_004_prewarm_renews_one_stable_account_once_after_rotation(cached_account):
    state = cached_account
    state.clock[0] += 46
    before = len(state.auth_calls)
    result = asyncio.run(frontend.warm_cached_frontends())
    assert len(state.auth_calls) - before == 1, (
        'A single stable account was fetched repeatedly through old/current credential cache aliases')
    assert result['warmed'] == 1 and result['failed'] == 0
    row, meta = saved(state.account_id)
    assert frontend.get_cached_frontend(row['token'], meta['credential_set']['access_token'])


def test_tc_004_expired_dynamic_frontend_still_requires_renewal(cached_account):
    state = cached_account
    state.clock[0] += 61
    read_current(state)
    assert len(state.auth_calls) == len(state.html_calls) == 2


def test_tc_004_changed_fingerprint_does_not_reuse_fresh_frontend(cached_account):
    state = cached_account
    state.clock[0] += 10
    read_current(state, fingerprint={'impersonate': 'chrome131'})
    assert len(state.auth_calls) == len(state.html_calls) == 2


def test_tc_004_newer_persisted_bundle_invalidates_fresh_frontend(cached_account, make_access_token):
    state = cached_account
    row, meta = saved(state.account_id)
    old_access = meta['credential_set']['access_token']
    lease = maintenance.acquire(row['token'], 'st')
    newer = maintenance.succeed(lease, {'access_token': make_access_token(
        plan_type='pro', exp=NOW + 9000, iat=NOW + 99)})
    assert newer['credential_version'] > row['credential_version']
    assert frontend.get_cached_frontend(row['token'], old_access) is None
    assert frontend.get_session_cookie(row['token'], old_access) == {}


def test_prepare_after_expiry_reuses_its_rotated_credential(cached_account, monkeypatch):
    from gateway import chat_preparation
    state = cached_account
    token = saved(state.account_id)[0]['token']
    state.clock[0] += 61
    monkeypatch.setattr(chat_preparation, 'live_account', lambda *a: (token, 'https://pro.example.test'))
    monkeypatch.setattr(chat_preparation, 'get_fp', lambda *a: state.fingerprint)
    before = len(state.auth_calls)
    result = asyncio.run(chat_preparation.prepare('synthetic-device', 'promotion-pro', {}))
    assert result == {'assets': []}
    assert len(state.auth_calls) == before + 1, 'Verification and preparation must share the rotated result'
    assert saved(state.account_id)[0]['token'] != token
