"""商业站注册/登录合并单页：/register 302、/login 包含两张表单、POST 行为不变。"""
import sys
from pathlib import Path

from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tests/commercial_acceptance'))
from test_site_http import env, register  # noqa: F401,E402,F811


def csrf(client):
    r = client.get('/api/session')
    assert r.status_code == 200
    return {'x-csrf-token': r.json()['csrf_token']}


def post(client, path, data):
    return client.post(path, json=data, headers=csrf(client))


def test_register_redirects_to_login(env):
    make, *_ = env
    with TestClient(make()) as client:
        r = client.get('/register', follow_redirects=False)
        assert r.status_code == 302
        assert r.headers['location'] == '/login'


def test_login_page_contains_both_forms(env):
    make, *_ = env
    with TestClient(make()) as client:
        r = client.get('/login')
        assert r.status_code == 200
        html = r.text
        assert 'action="/api/auth/login"' in html
        assert 'action="/api/auth/register"' in html


def test_post_login_still_accepts_email_and_password(env):
    make, _, _, _, mail = env
    with TestClient(make()) as client:
        register(client, mail, 'alice@example.test')
        post(client, '/api/auth/logout', {})
        r = post(client, '/api/auth/login', {
            'email': 'alice@example.test', 'password': 'Synthetic-Passphrase-42',
        })
        assert r.status_code == 200
        assert r.json()['user']['email'] == 'alice@example.test'


def test_post_register_still_accepts_email_password_code(env):
    make, _, _, _, mail = env
    with TestClient(make()) as client:
        post(client, '/api/auth/code', {'email': 'bob@example.test', 'purpose': 'register'})
        code = mail.code('bob@example.test', 'register')
        r = post(client, '/api/auth/register', {
            'email': 'bob@example.test', 'password': 'Synthetic-Passphrase-42', 'code': code,
        })
        assert r.status_code == 200
        assert r.json()['user']['email'] == 'bob@example.test'
