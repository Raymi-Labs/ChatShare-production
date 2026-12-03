"""PROMO-07: real session and CSRF boundaries around the benefits surface."""
from pathlib import Path
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
from jinja2 import FileSystemLoader
import pytest

from app import templates
from gateway import admin, promotions as routes, user
from utils import configs, promotions as promo, store

EMAIL = 'benefits-web@example.test'


@pytest.fixture
def client(db, monkeypatch):
    monkeypatch.setattr(templates.env, 'loader', FileSystemLoader(str(Path(__file__).resolve().parents[1] / 'templates')))
    templates.env.cache.clear()
    monkeypatch.setattr(admin, 'admin_password', 'synthetic-admin')
    monkeypatch.setattr(admin, 'admin_ip_whitelist', [])
    admin.rate_limit_buckets.clear()
    store.create_user_with_trial(EMAIL, password_hash='synthetic', seed='web-promo-seed',
        status='active', trial_tier='plus', trial_total=0, trial_seconds=3600)
    now = int(time.time())
    row = promo.create_campaign('群友体验', code='WEB-GROUP', starts_at=now - 60, ends_at=now + 86400)
    promo.set_campaign_status(row['id'], 'active')
    surface = FastAPI()
    surface.include_router(routes.router)
    surface.add_exception_handler(__import__('utils.user_csrf', fromlist=['CsrfError']).CsrfError, user.csrf_error_page)
    with TestClient(surface, follow_redirects=False) as result:
        yield result
    templates.env.cache.clear()


def login(client):
    store.create_user_session('benefits-device', EMAIL)
    token = user._issue_session(EMAIL, sid='benefits-device')
    client.cookies.set(configs.user_session_cookie, token)
    return token


@pytest.mark.parametrize('path', ['/benefits', '/benefits/redeem', '/benefits/checkin', '/benefits/activate'])
def test_anonymous_user_cannot_read_or_mutate_benefits(client, path):
    response = client.get(path) if path == '/benefits' else client.post(path, data={'code': 'WEB-GROUP'})
    assert response.status_code in (303, 401, 403)
    if response.status_code == 303:
        assert response.headers['location'].startswith('/signin')
    assert not promo.state(EMAIL)['participating']


def test_benefits_page_is_private_and_issues_a_usable_csrf_token(client):
    session = login(client)
    response = client.get('/benefits')
    assert response.status_code == 200
    assert 'no-store' in response.headers.get('cache-control', '')
    csrf = client.cookies.get(configs.user_csrf_cookie)
    assert csrf and csrf in response.text
    assert session not in response.text
    response = client.post('/benefits/redeem', data={'code': 'WEB-GROUP', 'csrf_token': csrf})
    assert response.status_code in (200, 303)
    assert promo.state(EMAIL)['participating']


@pytest.mark.parametrize('action', ['redeem', 'checkin', 'activate'])
def test_user_mutations_reject_forged_csrf_before_business_writes(client, action):
    login(client)
    client.cookies.set(configs.user_csrf_cookie, 'real-token')
    before = promo.state(EMAIL)
    response = client.post('/benefits/' + action, data={
        'code': 'WEB-GROUP', 'reward_id': 'foreign', 'csrf_token': 'forged'})
    assert response.status_code == 403
    after = promo.state(EMAIL)
    assert (after['claim'], after['rewards'], after['signins']) == (before['claim'], before['rewards'], before['signins'])


def test_revoked_session_cannot_redeem_with_a_previously_valid_csrf_token(client):
    login(client)
    client.cookies.set(configs.user_csrf_cookie, 'csrf')
    store.revoke_user_session('benefits-device', email=EMAIL)
    response = client.post('/benefits/redeem', data={'code': 'WEB-GROUP', 'csrf_token': 'csrf'})
    assert response.status_code in (303, 401, 403)
    assert not promo.state(EMAIL)['participating']


def test_admin_promotions_require_admin_auth_and_csrf(client):
    login(client)
    client.cookies.set(configs.user_csrf_cookie, 'csrf')
    for action in ('create', 'status'):
        response = client.post('/admin/promotions/' + action, data={'csrf_token': 'csrf'})
        assert response.status_code in (303, 401, 403)
    client.cookies.set('admin_auth', 'synthetic-admin')
    before = promo.list_campaigns()
    for action in ('create', 'status'):
        assert client.post('/admin/promotions/' + action, data={'csrf_token': 'forged'}).status_code == 403
    assert promo.list_campaigns() == before
