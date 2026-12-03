"""UI flow regressions for persisted invitation and honest reward presentation."""
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
from jinja2 import FileSystemLoader
from pathlib import Path
import pytest

from app import templates
from gateway import promotions as routes, user
from utils import configs, promotions as promo, store
from test_promotion_web import client, login, EMAIL


def test_admin_create_publish_and_records(client):
    client.cookies.set('admin_auth', 'synthetic-admin')
    page = client.get('/admin/promotions')
    assert page.status_code == 200
    assert 'no-store' in page.headers['cache-control']
    csrf = client.cookies.get(configs.user_csrf_cookie)
    result = client.post('/admin/promotions/create', data={'csrf_token': csrf, 'name':'第二批',
        'code':'REUSABLE-2', 'starts_at':'2026-01-01T00:00', 'ends_at':'2030-01-01T00:00'})
    assert result.status_code == 303
    campaign = next(c for c in promo.list_campaigns() if c['code'] == 'REUSABLE-2')
    assert campaign['status'] == 'draft'
    assert client.post('/admin/promotions/status', data={'csrf_token':csrf,
        'campaign_id':campaign['id'], 'status':'active'}).status_code == 303
    login(client)
    client.post('/benefits/redeem', data={'csrf_token':csrf, 'code':'REUSABLE-2'})
    page = client.get('/admin/promotions?campaign_id='+campaign['id'])
    assert EMAIL in page.text and '1 人领取' in page.text


def test_redeemed_page_requires_explicit_start_and_failed_start_remains_pending(client):
    login(client)
    client.get('/benefits')
    csrf = client.cookies.get(configs.user_csrf_cookie)
    page = client.post('/benefits/redeem', data={'csrf_token':csrf, 'code':'WEB-GROUP'})
    assert page.status_code == 200 and '开启并进入 Plus' in page.text
    state = promo.state(EMAIL)
    assert not state['claim']['started_at']
    page = client.post('/benefits/activate', data={'csrf_token':csrf, 'reward_id':state['rewards'][0]['id']})
    assert page.status_code == 400 and '福利账号暂时不可用' in page.text
    assert promo.state(EMAIL)['rewards'][0]['status'] == 'pending'


@pytest.fixture
def registration(db, monkeypatch):
    monkeypatch.setattr(templates.env, 'loader', FileSystemLoader(str(Path(__file__).resolve().parents[1] / 'templates')))
    templates.env.cache.clear()
    monkeypatch.setattr(configs, 'register_rate_limit', 0)
    monkeypatch.setattr(configs, 'require_email_verification', True)
    async def mail(*args):
        return True
    monkeypatch.setattr(user.mailer, 'send_verify_email', mail)
    now = int(time.time())
    campaign = promo.create_campaign('注册活动', code='SIGNUP-GROUP', starts_at=now-1, ends_at=now+86400)
    promo.set_campaign_status(campaign['id'],'active')
    surface = FastAPI()
    surface.add_api_route('/register', user.register_page, methods=['GET'])
    surface.add_api_route('/register', user.register, methods=['POST'])
    surface.add_api_route('/verify-email', user.verify_email_page, methods=['GET'])
    with TestClient(surface, follow_redirects=False) as client:
        yield client
    templates.env.cache.clear()


def test_registration_keeps_code_on_validation_then_redeems_only_after_verification(registration):
    page = registration.get('/register?code=SIGNUP-GROUP')
    assert 'value="SIGNUP-GROUP"' in page.text
    csrf = registration.cookies.get(configs.user_csrf_cookie)
    data = {'email':'signup-benefit@example.test','password':'long-pass1', 'confirm':'wrong',
        'code':'SIGNUP-GROUP', 'csrf_token':csrf}
    failed = registration.post('/register', data=data)
    assert failed.status_code == 400 and 'value="SIGNUP-GROUP"' in failed.text
    data['confirm']=data['password']
    assert registration.post('/register',data=data).status_code == 200
    assert store.get_user_auth(data['email'])['status'] == 'unverified'
    assert not promo.state(data['email'])['participating']
    # Token normally arrives by email; fixture reads only its isolated synthetic DB.
    with store._connect() as conn:
        token = conn.execute("SELECT token FROM email_tokens WHERE email=? AND kind='verify'",(data['email'],)).fetchone()[0]
    verified = registration.get('/verify-email?token='+token)
    assert verified.status_code == 200 and '活动礼包已兑换' in verified.text
    state = promo.state(data['email'])
    assert state['participating'] and not state['claim']['started_at']
    assert registration.get('/verify-email?token='+token).status_code == 200
    assert len(promo.state(data['email'])['rewards']) == 1


def test_pending_pro_precedes_other_rewards_and_history_stays_collapsed(client, monkeypatch):
    login(client)
    now = int(time.time())
    def reward(rid, tier, status, **fields):
        return dict(id=rid, tier=tier, status=status, seconds=7200, remaining_seconds=3600,
                    created_at=now-60, activate_before=now+86400, expires_at=None, **fields)
    rewards = [reward('plus-pending', 'plus', 'pending'), reward('pro-pending', 'pro', 'pending'),
               reward('pro-paused', 'pro', 'paused'), reward('plus-active', 'plus', 'active'),
               reward('plus-expired', 'plus', 'pending')]
    rewards[3]['expires_at'] = now+7200
    rewards[4]['activate_before'] = now-1
    monkeypatch.setattr(promo, 'state', lambda email: {
        'participating': True, 'claim': {'started_at':now-1, 'checkin_deadline':now+86400},
        'signins': [], 'can_checkin':True, 'entries':[], 'rewards':rewards, 'first_purchase':None})
    response = client.get('/benefits')
    assert response.status_code == 200
    main, history = response.text.split('<details class="benefits-section" id="reward-history">', 1)
    assert main.index('data-reward-id="pro-pending"') < main.index('data-reward-id="plus-pending"')
    assert 'data-reward-id="pro-paused"' in main and '恢复 Pro 体验' in main
    assert 'data-reward-id="plus-active"' not in main
    assert 'data-reward-id="plus-expired"' not in main
    assert 'data-reward-id="plus-active"' in history and 'data-reward-id="plus-expired"' in history
    assert '已过期' in history and routes.date_text(now-1) in history
    assert '到期：'+routes.date_text(now+7200) in history
    assert 'value="plus-expired"' not in response.text
