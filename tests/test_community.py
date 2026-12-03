"""QQ reminders: bounded per-login prompts, user isolation and trusted writes."""
from concurrent.futures import ThreadPoolExecutor
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from gateway import community as routes
from utils import community, configs


@pytest.fixture
def users(db):
    for name in ('a', 'b'):
        db.create_user_with_trial(name+'@test.local', password_hash='unused', seed=name,
                                  status='active', trial_tier='plus', trial_total=0)
    return db


def test_two_distinct_logins_and_parallel_claims(users):
    with ThreadPoolExecutor(max_workers=8) as pool:
        claims = list(pool.map(lambda _: community.record('a@test.local','session1','claim'), range(8)))
    assert sum(x['show'] for x in claims) == 1
    assert community.record('a@test.local','session2','claim')['show']
    assert not community.record('a@test.local','session3','claim')['show']
    assert community.summary()['auto_shows'] == 2


def test_joined_cross_device_and_users_isolated(users):
    community.record('a@test.local','one','joined')
    assert not community.record('a@test.local','another-device','claim')['show']
    assert community.record('b@test.local','one','claim')['show']
    for _ in range(3):
        community.record('a@test.local','one','copy')
    community.record('a@test.local','one','manual')
    assert community.summary() == dict(reminded_users=1,auto_shows=1,manual=1,copy=1,open=0,download=0,joined=1)


def test_http_auth_csrf_and_identity(users, monkeypatch):
    app = FastAPI(); app.include_router(routes.router)
    def identity(request):
        if request.headers.get('x-test-user') != 'a': raise HTTPException(401)
        return 'a@test.local'
    monkeypatch.setattr(routes, '_current_email', identity)
    monkeypatch.setattr(routes, '_session_payload', lambda _: {'sid':'test-session'})
    with TestClient(app) as c:
        c.cookies.set(configs.user_csrf_cookie,'csrf-test')
        assert c.post('/api/user/community',data={'event':'claim','csrf_token':'csrf-test'}).status_code == 401
        assert c.post('/api/user/community',headers={'x-test-user':'a'},data={'event':'joined'}).status_code == 403
        assert c.get('/api/user/community').status_code == 405
        assert community.summary()['auto_shows'] == 0
        def post(event):
            return c.post('/api/user/community',headers={'x-test-user':'a'},data={'event':event,'csrf_token':'csrf-test','email':'b@test.local'})
        assert post('unknown').status_code == 400
        result=post('joined'); assert result.status_code == 200
        assert result.headers['cache-control'] == 'no-store'
        assert community.record('b@test.local','device','claim')['show']
        assert not community.record('a@test.local','device','claim')['show']


def test_account_deletion_removes_reminder_preferences(users):
    community.record('a@test.local','session','joined')
    with users._connect() as conn:
        conn.execute("UPDATE user_auth SET status='pending_deletion',deletion_due_at=1 WHERE email='a@test.local'")
    users.purge_due_deletions(now=100)
    assert community.summary()['joined'] == 0
