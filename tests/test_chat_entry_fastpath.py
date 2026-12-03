"""Repeat-entry contract against real HTTP handlers, website auth and SQLite.

Each scenario runs in a clean process using TC-007's synthetic account and
four-hop helpers. No browser, remote requests, auth mocks or live credentials.
"""
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
HARNESS = r'''
import sys
import time
from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit, unquote
from fastapi import FastAPI
from fastapi.testclient import TestClient
from gateway import chat_entry, user
from utils import chat_sessions, configs, store, test_access
import test_tc_007_chat_http as tc

clock = [tc.NOW]
time.time = lambda: clock[0]
configs.chat_website_origin = tc.WEBSITE
configs.chat_origins = dict(tc.ORIGINS)
configs.chat_hosts = dict(tc.HOSTS)
configs.max_shared_seeds_per_account = 3
store.init_db()

def device(email, sid, seed):
    if not store.get_user_session(sid):
        store.create_user_with_trial(email, password_hash='synthetic', seed=seed,
                                     status='active', trial_tier='plus', trial_total=3)
        assert store.create_user_session(sid, email, now=tc.NOW, expires_at=tc.NOW+3600)

device(tc.EMAIL, tc.SID, 'http-owner-seed')
for tier in ('plus', 'pro'):
    token = 'synthetic-http-upstream-' + tier
    store.upsert_account(token, status='healthy', plan_type=tier)
    tc.prepared_memory_off(token, now=tc.NOW)
    if 'trial' in sys.argv[1]:
        from utils import promotion_pool
        promotion_pool.set_purpose(store.get_account(token)['account_id'], 'benefits', now=tc.NOW)

surface = FastAPI()
surface.include_router(chat_entry.router)
surface.add_middleware(chat_entry.ChatEntryBoundary)

# Explicit Cookie headers model the host-only browser boundary: website auth
# never reaches the Chat host, where only the existing Chat cookie is available.
def website_cookie(email=tc.EMAIL, sid=tc.SID):
    return configs.user_session_cookie + '=' + user._issue_session(email, sid=sid)

def entered(browser, eid, email=tc.EMAIL, sid=tc.SID):
    response = browser.get(tc.WEBSITE + '/chat/enter/' + eid,
                           headers={'cookie': website_cookie(email, sid)})
    return tc.redirect(response, tc.ORIGINS['plus'], '/chat/start')

def start(browser, url, secret):
    return browser.get(url, headers={'cookie': tc.CHAT + '=' + secret})

def no_shortcut(response):
    tc.private_response(response)
    if response.status_code == 303:
        tc.redirect(response, tc.WEBSITE, '/chat/authorize')
    else:
        tc.rejected(response)
    assert all(tc.CHAT + '=' not in item for item in response.headers.get_list('set-cookie'))

def counts():
    with store._connect() as conn:
        return {name: conn.execute('SELECT count(*) FROM ' + name).fetchone()[0]
                for name in ('chat_sessions', 'chat_exchanges', 'entitlement_seats', 'orders')}

case = sys.argv[1]
with TestClient(surface, base_url=tc.WEBSITE, follow_redirects=False) as browser:
    browser.cookies.set(configs.user_session_cookie, user._issue_session(tc.EMAIL, sid=tc.SID),
                        domain='chatshare.test', path='/')
    kind = 'trial' if 'trial' in case else 'test' if ('shared_id' in case or 'mode' in case) else 'paid'
    if kind == 'paid':
        entitlement = tc.paid()
    elif kind == 'trial':
        entitlement = {'entitlement_id': 'trial', 'tier': 'plus'}
    else:
        test_access.grant(tc.EMAIL, 'plus')
        entitlement = {'entitlement_id': 'test:plus', 'tier': 'plus'}
    eid = entitlement['entitlement_id']
    before_trial = store.get_trial_grant(tc.EMAIL)
    secret, _ = tc.finish(browser, entitlement)
    assert chat_sessions.authorize_session(secret, tc.HOSTS['plus'])
    baseline = counts()
    url = entered(browser, eid)
    # Proof may be opaque or signed; it must not disclose raw device/session or
    # upstream credentials in redirects (including percent-encoded values).
    for private in (tc.SID, secret, 'http-owner-seed', 'synthetic-http-upstream-plus'):
        assert private not in unquote(url)

    if case in ('repeat_paid', 'repeat_trial', 'repeat_shared_id'):
        response = start(browser, url, secret)
        clean = tc.redirect(response, tc.ORIGINS['plus'], '/')
        assert not urlsplit(clean).query
        assert tc.FLOW + '=' not in response.headers.get('set-cookie', '')
        assert counts() == baseline, 'repeat entry must not mint exchange/session or allocate seats/orders'
        assert store.get_trial_grant(tc.EMAIL) == before_trial
        assert store.count_open_trial_reservations(tc.EMAIL) == 0
    elif case == 'first_entry':
        # finish() above already asserted all four redirects, nonce binding,
        # one-use exchange code and a Secure HttpOnly host-only session cookie.
        assert baseline['chat_sessions'] == 1
    elif case.startswith('other_device') or case.startswith('other_user'):
        other = case.startswith('other_user')
        email = 'other@example.test' if other else tc.EMAIL
        sid = 'other-device'
        if other:
            device(email, sid, 'other-seed')
            if kind == 'test':
                test_access.grant(email, 'plus')
        else:
            assert store.create_user_session(sid, email, now=tc.NOW, expires_at=tc.NOW+3600)
        url = entered(browser, eid, email, sid)
        no_shortcut(start(browser, url, secret))
    elif case == 'missing_proof':
        no_shortcut(start(browser, tc.ORIGINS['plus'] + '/chat/start?' + urlencode({'entitlement_id': eid}), secret))
    elif case == 'tampered_proof':
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        proofs = [key for key in query if key != 'entitlement_id']
        assert proofs, 'website entry must carry current-device proof for the shortcut'
        for key in proofs:
            changed = {name: values[:] for name, values in query.items()}
            value = changed[key][0]
            changed[key] = [('A' if value[0] != 'A' else 'B') + value[1:]]
            target = urlunsplit(parts._replace(query=urlencode(changed, doseq=True)))
            no_shortcut(start(browser, target, secret))
    elif case == 'expired_proof':
        clock[0] += 61
        assert chat_sessions.authorize_session(secret, tc.HOSTS['plus']), 'chat session itself still valid'
        no_shortcut(start(browser, url, secret))
    elif case == 'missing_cookie':
        no_shortcut(browser.get(url, headers={'cookie': ''}))
    elif case == 'invalid_cookie':
        no_shortcut(start(browser, url, 'x' * 43))
    elif case == 'expired_entitlement':
        with store._connect() as conn:
            conn.execute('UPDATE orders SET expires_at=? WHERE email=?', (tc.NOW, tc.EMAIL))
        assert chat_sessions.authorize_session(secret, tc.HOSTS['plus']) is None
        no_shortcut(start(browser, url, secret))
    elif case == 'revoked_shared_id':
        test_access.revoke(tc.EMAIL, 'plus')
        assert chat_sessions.authorize_session(secret, tc.HOSTS['plus']) is None
        no_shortcut(start(browser, url, secret))
    elif case == 'expired_session':
        with store._connect() as conn:
            conn.execute('UPDATE chat_sessions SET expires_at=?', (tc.NOW,))
        no_shortcut(start(browser, url, secret))
    elif case == 'revoked_device':
        assert store.revoke_user_session(tc.SID, email=tc.EMAIL, now=tc.NOW)
        no_shortcut(start(browser, url, secret))
    elif case == 'password_version':
        with store._connect() as conn:
            conn.execute('UPDATE user_auth SET pw_version=pw_version+1 WHERE email=?', (tc.EMAIL,))
        no_shortcut(start(browser, url, secret))
    elif case == 'account_unhealthy':
        store.upsert_account('synthetic-http-upstream-plus', status='disabled', plan_type='plus')
        no_shortcut(start(browser, url, secret))
    elif case == 'wrong_eid':
        parts = urlsplit(url)
        query = parse_qs(parts.query)
        query['entitlement_id'] = ['trial']
        no_shortcut(start(browser, urlunsplit(parts._replace(query=urlencode(query, doseq=True))), secret))
    elif case == 'wrong_host':
        no_shortcut(start(browser, url.replace(tc.ORIGINS['plus'], tc.ORIGINS['pro']), secret))
    elif case == 'mode_switch':
        test_access.grant(tc.EMAIL, 'plus', mode='solo')
        no_shortcut(start(browser, entered(browser, 'test:plus:solo'), secret))
    else:
        raise AssertionError(case)
print('PASS ' + case)
'''


@pytest.mark.parametrize('case', [
    'first_entry', 'repeat_paid', 'repeat_trial', 'repeat_shared_id',
    'other_device_trial', 'other_user_trial',
    'other_device_shared_id', 'other_user_shared_id',
    'missing_proof', 'tampered_proof', 'expired_proof', 'expired_session',
    'missing_cookie', 'invalid_cookie', 'expired_entitlement', 'revoked_shared_id',
    'revoked_device', 'password_version', 'account_unhealthy',
    'wrong_eid', 'wrong_host', 'mode_switch',
])
def test_current_device_repeat_entry(case, tmp_path):
    runtime = tmp_path / 'runtime'
    runtime.mkdir()
    (runtime / 'version.txt').write_text('1.8.8-test\n')
    for name in ('templates', 'static'):
        (runtime / name).symlink_to(ROOT / name, target_is_directory=True)
    result = subprocess.run(
        [sys.executable, '-c', HARNESS, case], cwd=runtime,
        capture_output=True, text=True, timeout=45,
        env={**os.environ, 'PYTHON_DOTENV_DISABLED': '1', 'ENABLE_GATEWAY': 'false',
             'FLEET_DB_PATH': str(runtime / 'fleet.db'),
             'SESSION_DB_PATH': str(runtime / 'sessions.db'),
             'PYTHONPATH': os.pathsep.join(map(str, (ROOT, ROOT / 'tests', ROOT / 'tests/acceptance/chatshare')))},
    )
    assert result.returncode == 0, result.stdout[-1000:] + '\n' + result.stderr[-4000:]
    assert 'PASS ' + case in result.stdout
