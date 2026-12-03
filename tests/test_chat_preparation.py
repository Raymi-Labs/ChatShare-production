"""Preparation must remain read-only and revalidate the live device on activation."""
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from test_chat_entry_fastpath import HARNESS as ENTRY_HARNESS

ROOT = Path(__file__).resolve().parents[1]
# Reuse TC-007's synthetic accounts and real HTTP/SQLite/auth surface, without
# depending on the implementation's eventual preparation helper names.
HARNESS = ENTRY_HARNESS.split('case = sys.argv[1]', 1)[0].replace(
    'trial_total=3)', 'trial_total=3, trial_seconds=(3600 if "hour" in sys.argv[1] else None))') + r'''
import hashlib
from gateway import frontend_sync

# Pending entitlements have not entered the exchange path yet. Initialize its
# schema so the read-only inventory is meaningful before any HTTP request.
with store._connect() as conn:
    chat_sessions.migrate(conn)

HTML = '<html><head><script src="/cdn/assets/entry-fixture.js"></script><link rel="stylesheet" href="/assets/fixture.css"></head><body>PRIVATE_BOOTSTRAP_NOT_PUBLIC</body></html>'
async def synthetic_frontend(*args, **kwargs):
    return HTML
async def synthetic_access(*args, **kwargs):
    return 'synthetic-access-token'
frontend_sync.verified_access_token = synthetic_access
frontend_sync.get_frontend_template = synthetic_frontend
frontend_sync.get_cached_frontend = lambda *args, **kwargs: {'html': HTML, 'session': {}}

case = sys.argv[1]
with TestClient(surface, base_url=tc.WEBSITE, follow_redirects=False) as browser:
    browser.cookies.set(configs.user_session_cookie, user._issue_session(tc.EMAIL, sid=tc.SID),
                        domain='chatshare.test', path='/')
    trial = 'trial' in case
    entitlement = {'entitlement_id':'trial', 'tier':'plus'} if trial else tc.paid()
    eid = entitlement['entitlement_id']
    if case.startswith('prepare_'):
        if 'pending' not in case:
            tc.finish(browser, entitlement)
        before = counts()
        grant = store.get_trial_grant(tc.EMAIL)
        from utils import trial_window
        with store._connect() as conn:
            before_window = trial_window.get(conn, tc.EMAIL, 'http-owner-seed')
        cookie = website_cookie()
        headers = {}
        if case == 'prepare_revoked':
            assert store.revoke_user_session(tc.SID, email=tc.EMAIL, now=tc.NOW)
        if case == 'prepare_missing_device':
            cookie = configs.user_session_cookie + '=' + user._issue_session(tc.EMAIL)
        if case == 'prepare_other_user':
            device('other@example.test', 'other-device', 'other-seed')
            cookie = website_cookie('other@example.test', 'other-device')
        if case == 'prepare_cross_origin':
            headers['origin'] = 'https://attacker.test'
        if case == 'prepare_wrong_eid':
            eid = 'not-owned'
        response = browser.get(tc.WEBSITE + '/chat/prepare/' + eid,
                               headers={'cookie':cookie, **headers})
        tc.private_response(response)
        if case in ('prepare_paid', 'prepare_trial', 'prepare_trial_hour'):
            assert response.status_code == 200, response.text
            payload = response.json()
            assert set(payload) == {'assets', 'prepared_url'}
            assert 'prepare_only=1' in payload['prepared_url']
            assert isinstance(payload['assets'], list)
            assert any(urlsplit(asset).path == '/cdn/assets/entry-fixture.js' for asset in payload['assets'])
            for asset in payload['assets']:
                parsed = urlsplit(asset)
                assert parsed.scheme == 'https' and parsed.netloc == tc.HOSTS['plus']
                assert parsed.path.startswith(('/cdn/assets/', '/assets/'))
                assert not parsed.query and not parsed.fragment
            assert 'PRIVATE_BOOTSTRAP_NOT_PUBLIC' not in response.text
            assert 'synthetic-http-upstream' not in response.text
        elif 'pending' in case:
            assert response.status_code in (200, 409), response.text
        else:
            assert response.status_code in (400, 401, 403, 404, 409), response.text
        assert not any(key.lower().startswith('access-control-') for key in response.headers)
        assert counts() == before, 'preparation allocated a session, exchange, order, or formal seat'
        assert store.get_trial_grant(tc.EMAIL) == grant
        with store._connect() as conn:
            assert trial_window.get(conn, tc.EMAIL, 'http-owner-seed') == before_window
        assert store.count_open_trial_reservations(tc.EMAIL) == 0
        assert tc.CHAT + '=' not in response.headers.get('set-cookie', '')
    elif case.startswith('validate_'):
        if case == 'validate_trial_hour_expired':
            with store._connect() as conn:
                conn.execute('UPDATE user_sessions SET expires_at=? WHERE sid=?', (tc.NOW+7200, tc.SID))
        secret, _ = tc.finish(browser, entitlement)
        if case == 'validate_trial_hour_expired':
            from gateway import chat_entry
            chat_entry.time.time = lambda: tc.NOW + 3601
            assert chat_sessions.authorize_session(secret, tc.HOSTS['plus']) is not None, 'Task recovery remains authorized'

        context = hashlib.sha256(secret.encode()).hexdigest()
        headers = {'cookie':tc.CHAT + '=' + secret}
        if case == 'validate_mismatch':
            context = '0' * 64
        elif case == 'validate_missing_cookie':
            headers['cookie'] = ''
        elif case == 'validate_revoked':
            store.revoke_user_session(tc.SID, email=tc.EMAIL, now=tc.NOW)
        elif case == 'validate_unhealthy':
            store.upsert_account('synthetic-http-upstream-plus', status='disabled', plan_type='plus')
        elif case == 'validate_password':
            with store._connect() as conn:
                conn.execute('UPDATE user_auth SET pw_version=pw_version+1 WHERE email=?', (tc.EMAIL,))
        elif case == 'validate_cross_origin':
            headers['origin'] = 'https://attacker.test'
        elif case == 'validate_cross_site':
            headers['sec-fetch-site'] = 'cross-site'
        response = browser.get(tc.ORIGINS['plus'] + '/chat/validate?' + urlencode({'context':context}), headers=headers)
        tc.private_response(response)
        assert not any(key.lower().startswith('access-control-') for key in response.headers)
        if case == 'validate_live':
            assert response.status_code == 204 and not response.content, response.text
        else:
            assert response.status_code in (400, 401, 403), response.text
    elif case.startswith('prepared_navigation_'):
        secret, _ = tc.finish(browser, entitlement)
        response = browser.get(tc.WEBSITE + '/chat/prepare/' + eid)
        assert response.status_code == 200, response.text
        url = response.json()['prepared_url']
        if case == 'prepared_navigation_wrong_device':
            assert store.create_user_session('other-device', tc.EMAIL, now=tc.NOW, expires_at=tc.NOW+3600)
            url = entered(browser, eid, tc.EMAIL, 'other-device') + '&prepare_only=1'
        if case == 'prepared_navigation_expired':
            from gateway import chat_entry
            chat_entry.time.time = lambda: tc.NOW + 61
        before = counts()
        headers = {'sec-purpose':'prefetch;prerender', 'cookie':tc.CHAT+'='+secret}
        if case in ('prepared_navigation_missing', 'prepared_navigation_real_missing'):
            headers['cookie'] = ''
        if case == 'prepared_navigation_real_missing':
            headers.pop('sec-purpose')
        if case == 'prepared_navigation_invalid':
            url = url.replace('entry_proof=', 'entry_proof=invalid')
        if case == 'prepared_navigation_revoked':
            store.revoke_user_session(tc.SID, email=tc.EMAIL, now=tc.NOW)
        response = browser.get(url, headers=headers)
        if case != 'prepared_navigation_real_missing':
            assert not response.headers.get('set-cookie')
        assert counts() == before
        if case == 'prepared_navigation_match':
            assert response.status_code == 303
            assert response.headers['location'] == tc.ORIGINS['plus'] + '/'
        elif case == 'prepared_navigation_real_missing':
            assert response.status_code == 303
            assert response.headers['location'].startswith(tc.WEBSITE + '/chat/authorize?')
        else:
            assert response.status_code == 409, response.text
    elif case == 'prerender_first_chain':
        url = tc.WEBSITE + '/chat/enter/' + eid
        expected = ('/chat/start', '/chat/authorize', '/chat/consume', '/')
        for path in expected:
            response = browser.get(url, headers={'sec-purpose':'prefetch;prerender'})
            assert response.status_code == 303, response.text
            assert response.headers.get('supports-loading-mode') == 'credentialed-prerender'
            url = response.headers['location']
            assert urlsplit(url).path == path
    elif case in ('prerender_wrong_device_trial', 'prerender_wrong_eid_trial', 'prerender_matching_trial'):
        secret, _ = tc.finish(browser, entitlement)
        before = counts()
        if case == 'prerender_wrong_device_trial':
            assert store.create_user_session('other-device', tc.EMAIL, now=tc.NOW, expires_at=tc.NOW+3600)
            url = entered(browser, eid, tc.EMAIL, 'other-device')
        elif case == 'prerender_wrong_eid_trial':
            test_access.grant(tc.EMAIL, 'plus')
            url = entered(browser, 'test:plus')
        else:
            url = entered(browser, eid)
        response = browser.get(url, headers={'cookie':tc.CHAT+'='+secret, 'sec-purpose':'prefetch;prerender'})
        assert response.status_code == (303 if case == 'prerender_matching_trial' else 409), response.text
        if response.status_code == 303:
            tc.redirect(response, tc.ORIGINS['plus'], '/')
        assert not response.headers.get('set-cookie'), 'speculation must preserve current Chat cookie'
        assert counts() == before
        if case != 'prerender_matching_trial':
            # A rejected speculation must not poison a later explicit click.
            # Repeat the exact start URL with no Sec-Purpose and prove the full
            # real device-bound exchange still completes normally.
            started = browser.get(url, headers={'cookie':tc.CHAT+'='+secret})
            authorize_url = tc.redirect(started, tc.WEBSITE, '/chat/authorize')
            sid = 'other-device' if case == 'prerender_wrong_device_trial' else tc.SID
            authorized = browser.get(authorize_url, headers={'cookie':website_cookie(tc.EMAIL, sid)})
            consume_url = tc.redirect(authorized, tc.ORIGINS['plus'], '/chat/consume')
            consumed = browser.get(consume_url)
            tc.redirect(consumed, tc.ORIGINS['plus'], '/')
            replacement = tc.response_cookie(consumed, tc.CHAT).value
            assert replacement != secret
            context = chat_sessions.authorize_session(replacement, tc.HOSTS['plus'])
            assert context and context['entitlement_id'] == (
                'trial' if case == 'prerender_wrong_device_trial' else 'test:plus')
            with store._connect() as conn:
                saved_sid = conn.execute('SELECT sid FROM chat_sessions WHERE session_digest=?',
                    (hashlib.sha256(replacement.encode()).hexdigest(),)).fetchone()[0]
            assert saved_sid == sid
    else:
        raise AssertionError(case)
print('PASS ' + case)
'''


@pytest.mark.parametrize('case', [
    'prepare_paid', 'prepare_trial', 'prepare_pending', 'prepare_revoked',
    'prepare_trial_hour', 'prepare_pending_trial_hour',
    'prepare_missing_device', 'prepare_other_user', 'prepare_wrong_eid', 'prepare_cross_origin',
    'validate_trial_hour_expired',
    'validate_live', 'validate_mismatch', 'validate_missing_cookie', 'validate_revoked',
    'validate_unhealthy', 'validate_password', 'validate_cross_origin', 'validate_cross_site',
    'prepared_navigation_match', 'prepared_navigation_missing', 'prepared_navigation_invalid',
    'prepared_navigation_revoked', 'prepared_navigation_real_missing',
    'prepared_navigation_expired', 'prepared_navigation_wrong_device',
    'prerender_first_chain', 'prerender_wrong_device_trial', 'prerender_wrong_eid_trial',
    'prerender_matching_trial',
])
def test_preparation_http_boundaries(case, tmp_path):
    (tmp_path / 'version.txt').write_text('1.8.8-test\n')
    for name in ('templates', 'static'):
        (tmp_path / name).symlink_to(ROOT / name, target_is_directory=True)
    result = subprocess.run([sys.executable, '-c', HARNESS, case], cwd=tmp_path,
        capture_output=True, text=True, timeout=45,
        env={**os.environ, 'PYTHON_DOTENV_DISABLED':'1', 'ENABLE_GATEWAY':'false',
             'FLEET_DB_PATH':str(tmp_path / 'fleet.db'), 'SESSION_DB_PATH':str(tmp_path / 'sessions.db'),
             'PYTHONPATH':os.pathsep.join(map(str, (ROOT, ROOT/'tests', ROOT/'tests/acceptance/chatshare')))})
    assert result.returncode == 0, result.stdout[-500:] + result.stderr[-2500:]
    assert 'PASS ' + case in result.stdout


@pytest.mark.parametrize('mode', ['valid', 'revoked'])
def test_prerender_conceals_and_never_queues_business_mutations(tmp_path, mode, monkeypatch):
    from gateway.chat_ui_policy import inject_chat_ui_policy
    from test_chat_ui_readiness import FRONTEND
    from utils import configs
    monkeypatch.setattr(configs, 'chat_website_origin', 'https://chatshare.test')
    document = tmp_path / 'preparation.html'
    document.write_text(inject_chat_ui_policy(FRONTEND, preparation_context='a' * 64))
    node = shutil.which('node')
    assert node, 'Preparation browser regression requires Node.js'
    result = subprocess.run([node, str(ROOT/'tests/chat_preparation_browser.cjs'), str(document), mode],
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
