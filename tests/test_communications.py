"""Focused persistence and HTTP checks before the Leader's app wiring."""
import sqlite3

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jinja2 import FileSystemLoader
from pathlib import Path

from app import templates
from gateway import admin, communications as routes, user
from utils import communications as content, configs, store


@pytest.fixture
def site(db, monkeypatch):
    monkeypatch.setattr(admin, 'admin_password', 'local-admin')
    monkeypatch.setattr(admin, 'admin_ip_whitelist', [])
    admin.rate_limit_buckets.clear()
    monkeypatch.setattr(templates.env, 'loader', FileSystemLoader(str(Path(__file__).resolve().parents[1] / 'templates')))
    local = FastAPI()
    local.include_router(routes.router)
    c = TestClient(local, raise_server_exceptions=False, follow_redirects=False)
    c.cookies.set('admin_auth', 'local-admin')
    c.cookies.set(configs.user_csrf_cookie, 'csrf')
    return c


def test_publication_read_state_and_withdrawal_are_durable_per_user(db):
    eid = content.save('维护安排', '<script>plain text</script>', True)
    assert content.get(eid) is None
    assert content.list_announcements('a') == []
    content.set_published(eid, True)
    content.mark_read(eid, 'a')
    for _ in range(2):
        content.set_published(eid, True)
        store.init_db()
        assert content.get(eid, email='a')['read']
        assert not content.get(eid, email='b')['read']
        assert len(content.list_announcements('a')) == 1
    content.set_published(eid, False)
    assert content.get(eid) is None
    with pytest.raises(LookupError):
        content.mark_read(eid, 'a')
    content.set_published(eid, True)
    assert content.get(eid, email='a')['read']


def test_edit_requires_republication_and_preserves_read_state(db):
    eid = content.save('Original', 'Body')
    content.set_published(eid, True)
    content.mark_read(eid, 'a')
    content.save('Edited', 'New body', True, eid)
    assert content.get(eid) is None
    content.set_published(eid, True)
    assert content.get(eid, email='a')['read']
    assert content.get(eid)['title'] == 'Edited'


@pytest.mark.parametrize('url', ['javascript:alert(1)', 'data:text/html,x', '//bad.test',
                                 'file:///tmp/a', 'https://user:pass@a.test',
                                 'mailto:a@test?body=x', 'https://a.test/\nx'])
def test_support_rejects_unsafe_urls(db, url):
    with pytest.raises(ValueError):
        content.save_support('Contact', 'value', url)
    assert not content.support()


def test_support_persists_and_can_be_cleared(db):
    content.save_support('客服邮箱', 'support@example.test', 'mailto:support@example.test')
    store.init_db()
    assert content.support()['contact_value'] == 'support@example.test'
    content.save_support('', '', '')
    assert not content.support()['contact_url']


def test_http_preview_does_not_save_and_escapes_content(site):
    attack = '<script>window.XSS=1</script>'
    r = site.post('/admin/communications/preview', data={'csrf_token': 'csrf', 'title': attack, 'body': attack})
    assert r.status_code == 200
    assert attack not in r.text and '&lt;script&gt;' in r.text
    assert content.list_announcements(admin=True) == []
    assert site.get('/admin/communications').status_code == 200


def test_http_real_admin_and_csrf_boundaries(site):
    assert site.post('/admin/communications/save', data={'csrf_token': 'wrong'}).status_code == 403
    site.cookies.delete('admin_auth')
    assert site.get('/admin/communications').status_code == 303
    for action in ('save', 'preview', 'publish', 'withdraw', 'support'):
        assert site.post('/admin/communications/' + action, data={'csrf_token': 'csrf'}).status_code == 401


def test_http_published_article_and_read_are_scoped_to_signed_in_user(site):
    for who in ('a', 'b'):
        store.create_user_with_trial(who + '@test', password_hash='synthetic', seed=who, status='active', trial_tier='plus', trial_total=3)
        store.create_user_session(who, who + '@test')
    eid = content.save('公告', '正文\n第二行')
    content.set_published(eid, True)
    site.cookies.set(configs.user_session_cookie, user._issue_session('a@test', sid='a'))
    assert 'data-read' not in site.get('/announcements/' + eid).text
    assert not content.get(eid, email='a@test')['read']
    r = site.post('/announcements/' + eid + '/read', data={'csrf_token': 'csrf', 'email': 'b@test'})
    assert r.status_code == 303
    assert content.get(eid, email='a@test')['read']
    assert not content.get(eid, email='b@test')['read']


def test_write_failure_does_not_return_success(site, monkeypatch):
    content.list_announcements(admin=True)
    original = store._connect
    def denied():
        conn = original()
        conn.set_authorizer(lambda action, *rest: sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_INSERT else sqlite3.SQLITE_OK)
        return conn
    monkeypatch.setattr(store, '_connect', denied)
    r = site.post('/admin/communications/save', data={'csrf_token': 'csrf', 'title': 'Title', 'body': 'Body'})
    assert r.status_code == 503


def test_timeline_ignores_legacy_pinning_and_only_published_is_unread(db, monkeypatch):
    monkeypatch.setattr(content.time, 'time', lambda: 100)
    old = content.save('Old pinned', 'Body', True)
    content.set_published(old, True)
    monkeypatch.setattr(content.time, 'time', lambda: 200)
    newest = content.save('Newest', 'Body')
    content.set_published(newest, True)
    draft = content.save('Draft', 'Body')
    assert [a['announcement_id'] for a in content.list_announcements('a')] == [newest, old]
    assert content.has_unread('a')
    content.mark_seen([old, newest, draft, old], 'a')
    assert not content.has_unread('a')
    assert content.has_unread('b')
    content.set_published(draft, True)
    assert content.has_unread('a'), 'unseen new publication must revive the dot'
    content.set_published(draft, False)
    assert not content.has_unread('a'), 'withdrawn items must not keep a dot alive'


def test_seen_snapshot_cannot_consume_a_concurrent_new_announcement(db):
    first = content.save('First', 'Body'); content.set_published(first, True)
    rendered = [a['announcement_id'] for a in content.list_announcements('a')]
    second = content.save('Concurrent', 'Body'); content.set_published(second, True)
    content.mark_seen(rendered, 'a')
    assert content.has_unread('a')
    assert not content.get(second, email='a')['read']
    content.mark_seen([second], 'a')
    store.init_db()
    assert not content.has_unread('a')


def test_badge_http_auth_csrf_and_no_read_on_get_or_prefetch(site):
    for who in ('a', 'b'):
        store.create_user_with_trial(who+'@test', password_hash='synthetic', seed=who, status='active', trial_tier='plus', trial_total=3)
        store.create_user_session(who, who+'@test')
    eid = content.save('New notice', 'Body'); content.set_published(eid, True)
    assert site.get('/api/user/announcements/unread').status_code == 401
    site.cookies.set(configs.user_session_cookie, user._issue_session('a@test', sid='a'))
    result = site.get('/api/user/announcements/unread')
    assert result.json() == {'unread': True}
    assert result.headers['cache-control'] == 'no-store'
    for headers in ({}, {'sec-purpose':'prefetch;prerender'}):
        r = site.get('/announcements', headers=headers)
        assert r.status_code == 200 and 'data-announcement-dot' in r.text
        assert content.has_unread('a@test')
    endpoint = '/api/user/announcements/seen'
    assert site.post(endpoint, data={'csrf_token':'wrong','announcement_id':eid}).status_code == 403
    r = site.post(endpoint, data={'csrf_token':'csrf','announcement_id':eid,'email':'b@test'})
    assert r.json() == {'unread': False}
    assert r.headers['cache-control'] == 'no-store'
    assert content.has_unread('b@test')
    assert not content.has_unread('a@test')
