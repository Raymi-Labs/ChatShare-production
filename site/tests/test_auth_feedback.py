"""Auth feedback is actionable without disclosing registration status."""
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tests/commercial_acceptance'))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_site_http import env, post, register


@pytest.mark.parametrize('purpose', ['register', 'login', 'reset'])
def test_code_request_response_does_not_disclose_account_existence(env, purpose):
    make, _, clock, _, mail = env
    app = make()
    with TestClient(app) as client:
        register(client, mail, 'existing@example.test')
        clock.at += 61
        mail.sent.clear()
        existing = post(client, '/api/auth/code', {'email': 'existing@example.test', 'purpose': purpose})
        absent = post(client, '/api/auth/code', {'email': 'new@example.test', 'purpose': purpose})
        assert existing.status_code == absent.status_code == 200
        assert existing.json() == absent.json()
        # Generic UI does not create unusable codes or send to the wrong account state.
        expected = 'new@example.test' if purpose == 'register' else 'existing@example.test'
        assert [(email, kind) for email, _, kind in mail.sent] == [(expected, purpose)]


def test_mail_failure_is_not_reported_as_success_and_invalidates_code(env):
    make, _, _, _, mail = env
    async def unavailable(*args):
        raise OSError('synthetic delivery failure')
    mail.send_code = unavailable
    app = make()
    with TestClient(app) as client:
        response = post(client, '/api/auth/code', {'email': 'new@example.test', 'purpose': 'register'})
        assert response.status_code == 503
        assert response.json()['error'] == 'mail_unavailable'
        assert 'synthetic' not in response.text
        row = app.state.service.db.one('SELECT used_at FROM challenges')
        assert row['used_at'] is not None


@pytest.mark.parametrize('path,guidance,link', [
    ('/register', '已注册的邮箱不会收到注册验证码', '/login#code'),
    ('/login', '登录验证码只发送给已注册的邮箱', '/register'),
    ('/recover', '重设密码验证码只发送给已注册的邮箱', '/login#code'),
])
def test_code_guidance_is_available_without_script_and_has_accessible_status(env, path, guidance, link):
    make, *_ = env
    with TestClient(make()) as client:
        page = client.get(path)
        assert page.status_code == 200
        assert guidance in page.text
        assert 'href="'+link+'"' in page.text
        assert 'aria-describedby="code-help"' in page.text
        assert 'data-code-status role="status" aria-live="polite"' in page.text


def test_login_offers_registration_before_request_and_preserves_next(env):
    from html.parser import HTMLParser
    from urllib.parse import parse_qs, urlsplit

    class LoginActions(HTMLParser):
        def handle_starttag(self, tag, attrs):
            attrs = dict(attrs)
            if tag == 'a' and attrs.get('href', '').startswith('/register'):
                actions.append(('register', attrs['href']))
            if attrs.get('data-send-code') == 'login':
                actions.append(('request', attrs['aria-describedby']))

    make, *_ = env
    destination = '/checkout?product_id=plus-shared_5-month&from=plans'
    actions = []
    with TestClient(make()) as client:
        page = client.get('/login', params={'next': destination})
        assert page.status_code == 200
        LoginActions().feed(page.text)
    assert [kind for kind, _ in actions][:3] == ['register', 'request', 'register']
    assert actions[1][1] == 'login-code-eligibility'
    for kind, href in actions:
        if kind == 'register':
            assert parse_qs(urlsplit(href).query) == {'next': [destination]}
