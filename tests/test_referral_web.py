"""Referral registration, private sharing, and operator trust boundaries."""
from pathlib import Path
import re
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jinja2 import FileSystemLoader

from app import app, templates
from gateway import admin, promotions as benefit_routes, referrals as routes, user
from utils import configs, promotions, ratelimit, referrals, store, user_csrf

INVITER = 'referral-owner@example.test'


@pytest.fixture
def client(db, monkeypatch):
    monkeypatch.setattr(templates.env, 'loader', FileSystemLoader(str(Path(__file__).resolve().parents[1] / 'templates')))
    templates.env.cache.clear()
    monkeypatch.setattr(admin, 'admin_password', 'synthetic-admin')
    monkeypatch.setattr(admin, 'admin_ip_whitelist', [])
    monkeypatch.setattr(configs, 'require_email_verification', False)
    monkeypatch.setattr(configs, 'turnstile_site_key', '')
    monkeypatch.setattr(configs, 'turnstile_secret_key', '')
    monkeypatch.setattr(configs, 'site_base_url', 'https://chatshare.example.test')
    admin.rate_limit_buckets.clear()
    store.create_user_with_trial(INVITER, password_hash='synthetic', seed='ref-web-owner', status='active', trial_tier='plus', trial_total=0, trial_seconds=3600)
    now = int(time.time())
    campaign = promotions.create_campaign('合成活动', code='DUAL-CODE', starts_at=now-1, ends_at=now+86400)
    promotions.set_campaign_status(campaign['id'], 'active')
    surface = FastAPI()
    # gateway.user declares its endpoints on the application, not a separate router.
    for route in app.routes:
        if getattr(route, 'path', '') in ('/register', '/verify-email', '/signin'):
            surface.router.routes.append(route)
    surface.include_router(benefit_routes.router)
    surface.include_router(routes.router)
    surface.add_exception_handler(user_csrf.CsrfError, user.csrf_error_page)
    with TestClient(surface, follow_redirects=False) as result:
        yield result
    templates.env.cache.clear()


def login(client):
    store.create_user_session('ref-web-device', INVITER)
    client.cookies.set(configs.user_session_cookie, user._issue_session(INVITER, sid='ref-web-device'))


def test_register_both_codes_and_error_redisplay(client):
    code = referrals.code_for(INVITER)
    response = client.get('/register', params={'ref': code, 'code': 'DUAL-CODE'})
    assert response.status_code == 200
    assert '好友邀请码' in response.text and '活动码' in response.text
    assert '7天' in response.text or '7 天' in response.text
    csrf = client.cookies.get(configs.user_csrf_cookie)
    data = {'email': 'new-ref@example.test', 'password': 'password123', 'confirm': 'wrong', 'ref': code, 'code': 'DUAL-CODE', 'csrf_token': csrf}
    response = client.post('/register', data=data)
    assert response.status_code == 400
    assert f'value="{code}"' in response.text and 'value="DUAL-CODE"' in response.text
    data['confirm'] = data['password']
    response = client.post('/register', data=data)
    assert response.status_code == 303
    state = referrals.state(data['email'])
    assert state['inviter']
    rewards = promotions.state(data['email'])['rewards']
    assert sum(r['remaining_seconds'] for r in rewards if r['status'] in ('pending','paused')) == 168 * 3600


def test_invalid_friend_does_not_lose_valid_campaign(client):
    client.get('/register')
    response = client.post('/register', data={'email': 'invalid-ref@example.test', 'password': 'password123', 'confirm': 'password123', 'ref': 'INVALID', 'code': 'DUAL-CODE', 'csrf_token': client.cookies.get(configs.user_csrf_cookie)})
    assert response.status_code == 303
    assert not referrals.state('invalid-ref@example.test')['inviter']
    assert promotions.state('invalid-ref@example.test')['participating']


def test_preview_is_private_and_does_not_consume_codes(client):
    code = referrals.code_for(INVITER)
    response = client.get('/referrals/preview', params={'ref': code, 'code': 'DUAL-CODE'})
    assert response.status_code == 200
    assert response.json()['friend']['valid']
    assert response.json()['campaign']['valid']
    assert INVITER not in response.text
    assert 'no-store' in response.headers['cache-control']
    assert referrals.state(INVITER)['stats']['invited'] == 0


def test_invite_page_and_qr_are_authenticated_and_private(client):
    assert client.get('/benefits?tab=invite').status_code == 303
    assert client.get('/benefits/referral-qr.svg').status_code == 303
    login(client)
    response = client.get('/benefits?tab=invite')
    assert response.status_code == 200
    assert '复制邀请链接' in response.text
    assert 'https://chatshare.example.test/register?ref=' in response.text
    assert 'no-store' in response.headers['cache-control']
    qr = client.get('/benefits/referral-qr.svg')
    assert qr.status_code == 200 and '<svg' in qr.text
    assert 'no-store' in qr.headers['cache-control']


def test_admin_config_and_retry_require_auth_and_csrf(client):
    assert client.get('/admin/referrals').status_code == 303
    for action in ('configure', 'retry'):
        assert client.post('/admin/referrals/' + action, data={}).status_code in (401,403)
    client.cookies.set('admin_auth', 'synthetic-admin')
    entry = client.get('/admin/promotions')
    assert '好友邀请规则与记录 →' in entry.text
    assert '/admin/referrals' in entry.text
    page = client.get('/admin/referrals')
    assert page.status_code == 200
    assert 'class="admin-main"' in page.text
    rules = referrals.settings()
    assert client.post('/admin/referrals/configure', data={'csrf_token': 'forged'}).status_code == 403
    assert referrals.settings() == rules
    csrf = client.cookies.get(configs.user_csrf_cookie)
    response = client.post('/admin/referrals/configure', data={'csrf_token': csrf,'enabled':'true','tier':'plus','invitee_hours':'36','inviter_hours':'8','activation_days':'7'})
    assert response.status_code == 200
    assert referrals.settings()['invitee_hours'] == 36


def test_dual_codes_survive_email_verification_and_replay(client, monkeypatch):
    from utils import mailer
    monkeypatch.setattr(configs, 'require_email_verification', True)
    async def fake_mail(*args, **kwargs):
        return True
    monkeypatch.setattr(mailer, 'send_verify_email', fake_mail)
    client.get('/register')
    email = 'verify-ref@example.test'
    response = client.post('/register', data={'email':email,'password':'password123','confirm':'password123','ref':referrals.code_for(INVITER),'code':'DUAL-CODE','csrf_token':client.cookies.get(configs.user_csrf_cookie)})
    assert response.status_code == 200
    assert store.get_user_auth(email)['status'] == 'unverified'
    assert not promotions.state(email)['rewards']
    with store._connect() as conn:
        token = conn.execute("SELECT token FROM email_tokens WHERE email=? AND kind='verify'",(email,)).fetchone()[0]
    response = client.get('/verify-email', params={'token':token})
    assert response.status_code == 200
    assert store.get_user_auth(email)['status'] == 'active'
    state = promotions.state(email)
    assert state['participating']
    assert referrals.state(email)['inviter']
    assert sum(r['remaining_seconds'] for r in state['rewards'] if r['status']=='pending') == 168*3600
    before = state['rewards']
    assert client.get('/verify-email', params={'token':token}).status_code == 200
    assert promotions.state(email)['rewards'] == before


def test_admin_shell_preserves_configured_operator_prefix(client, monkeypatch):
    client.cookies.set('admin_auth', 'synthetic-admin')
    monkeypatch.setattr(admin, 'api_prefix', 'operator')
    response = client.get('/admin/referrals')
    assert response.status_code == 200
    assert 'href="/operator/admin/promotions"' in response.text
    assert 'action="/operator/admin/logout"' in response.text


def test_smaller_campaign_does_not_offer_a_zero_hour_activation(client):
    email = 'smaller-web@example.test'
    store.create_user_with_trial(email,password_hash='synthetic',seed='smaller-web',status='active',trial_tier='plus',trial_total=0,trial_seconds=3600,referral_code=referrals.code_for(INVITER))
    now=int(time.time())
    c=promotions.create_campaign('短活动',code='SMALL',starts_at=now-1,ends_at=now+86400,rules={'welcome_hours':12})
    promotions.set_campaign_status(c['id'],'active')
    store.create_user_session('small-device',email)
    client.cookies.set(configs.user_session_cookie,user._issue_session(email,sid='small-device'))
    client.get('/benefits')
    response=client.post('/benefits/redeem',data={'code':'SMALL','csrf_token':client.cookies.get(configs.user_csrf_cookie)})
    assert response.status_code==200
    assert '活动资格已领取' in response.text
    assert '0小时 · 待开启' not in response.text
    ids=set(re.findall(r'name="reward_id" value="([^"]+)"',response.text))
    real={r['id'] for r in promotions.state(email)['rewards'] if r['seconds'] == 24*3600}
    assert ids == real
