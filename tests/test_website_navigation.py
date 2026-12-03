"""NAV1–5: live route contracts for private, session-scoped navigation.

No auth monkeypatching: real signed cookies, persisted devices and revocation.
Client behavior is exercised separately by website_navigation_browser.cjs.
"""
from html.parser import HTMLParser
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app
from gateway import saas, user  # noqa: F401: register actual user routes
from utils import configs, store

PAGES = ('/dashboard', '/store', '/wallet', '/usage')
PROBE = '/api/user/navigation-session'
EMAIL = 'navigation@example.test'


class Document(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.tags = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))

    @property
    def scope(self):
        values = [a['data-navigation-session'] for t, a in self.tags
                  if t in ('body', 'main') and a.get('data-navigation-session')]
        assert len(set(values)) == 1, 'page must expose exactly one consistent nonsecret scope'
        return values[0]


@pytest.fixture
def client(db, monkeypatch):
    monkeypatch.setattr(app.templates.env.loader, 'searchpath',
                        [str(Path(__file__).resolve().parents[1] / 'templates')])
    app.templates.env.cache.clear()
    for email in (EMAIL, 'other-navigation@example.test'):
        store.create_user_with_trial(email, password_hash='synthetic', seed='synthetic-' + email,
                                     status='active', trial_tier='plus', trial_total=3)
    # Exercise production routes without starting background maintenance jobs.
    surface = FastAPI()
    surface.router.routes.extend(route for route in app.app.routes
        if getattr(route, 'path', '') in (*PAGES, PROBE, '/signin')
        or getattr(route, 'path', '').startswith('/website-assets/'))
    value = TestClient(surface, follow_redirects=False)
    try:
        yield value
    finally:
        value.close()
        app.templates.env.cache.clear()


def authenticate(client, email=EMAIL, sid='navigation-device'):
    store.create_user_session(sid, email, user_agent='Navigation acceptance', ip='127.0.0.1')
    token = user._issue_session(email, sid=sid)
    client.cookies.set(configs.user_session_cookie, token)
    return token


def scope(client):
    response = client.get(PROBE)
    assert response.status_code == 200, response.text
    assert 'no-store' in response.headers.get('cache-control', '')
    value = response.json()['scope']
    assert isinstance(value, str) and value
    return value


@pytest.mark.parametrize('path', PAGES)
def test_private_page_has_scope_and_complete_fallback_navigation(client, path):
    token = authenticate(client)
    expected = scope(client)
    response = client.get(path)
    assert response.status_code == 200
    assert 'no-store' in response.headers.get('cache-control', '')
    doc = Document(response.text)
    assert doc.scope == expected == response.headers.get('X-Navigation-Session')
    assert any(tag == 'main' and attrs.get('id') == 'website-content' for tag, attrs in doc.tags)
    assert all(any(tag == 'a' and attrs.get('href') == href for tag, attrs in doc.tags) for href in PAGES)
    assert token not in response.text and token not in expected
    assert EMAIL not in expected and 'navigation-device' not in expected


def test_public_navigation_code_is_versioned_and_immutable_but_pages_are_not(client):
    authenticate(client)
    doc = Document(client.get('/dashboard').text)
    scripts = [a['src'] for t, a in doc.tags if t == 'script' and
               'navigation' in a.get('src', '') and a['src'].startswith('/website-assets/')]
    assert len(scripts) == 1, 'one shared versioned navigation script is needed'
    asset = client.get(scripts[0])
    assert asset.status_code == 200
    assert 'javascript' in asset.headers.get('content-type', '')
    assert 'immutable' in asset.headers.get('cache-control', '')
    assert 'public' in asset.headers.get('cache-control', '')
    assert 'set-cookie' not in asset.headers
    assert EMAIL not in asset.text


def test_probe_scope_is_stable_but_isolated_by_user_and_device(client):
    token = authenticate(client)
    first = scope(client)
    assert scope(client) == first
    authenticate(client, sid='navigation-second-device')
    assert scope(client) != first
    authenticate(client, email='other-navigation@example.test', sid='other-navigation-device')
    assert scope(client) != first
    client.cookies.set(configs.user_session_cookie, token)
    assert scope(client) == first


@pytest.mark.parametrize('revoke', ['device', 'password', 'banned'])
def test_probe_revalidates_current_authority_instead_of_trusting_cached_scope(client, revoke):
    authenticate(client)
    original = scope(client)
    if revoke == 'device':
        store.revoke_user_session('navigation-device', email=EMAIL)
    elif revoke == 'password':
        store.bump_pw_version(EMAIL)
    else:
        store.upsert_user_auth(EMAIL, status='banned')
    response = client.get(PROBE)
    assert response.status_code in (401, 403)
    assert 'no-store' in response.headers.get('cache-control', '')
    assert original not in response.text
    for path in PAGES:
        denied = client.get(path)
        assert denied.status_code in (302, 303, 401, 403)
        assert original not in denied.text


def test_anonymous_probe_cannot_return_a_private_scope(client):
    response = client.get(PROBE)
    assert response.status_code in (401, 403)
    assert 'no-store' in response.headers.get('cache-control', '')
    assert not response.json().get('scope')


def test_navigation_requests_keep_user_order_data_and_filters_isolated(client):
    store.create_order('nav-owned-order', EMAIL, 'plus-shared-1m', '31')
    store.create_order('nav-foreign-order', 'other-navigation@example.test', 'plus-shared-1m', '31')
    authenticate(client)
    for path in ('/wallet', '/wallet?order_id=nav-owned-order', '/wallet?order_id=nav-foreign-order'):
        response = client.get(path, headers={'X-Website-Navigation': '1'})
        assert response.status_code == 200
        assert Document(response.text).scope == scope(client)
        # A filter's echoed value may contain the foreign id; its order detail link must never exist.
        assert 'href="/orders/nav-foreign-order"' not in response.text
    own = client.get('/wallet?order_id=nav-owned-order')
    assert 'href="/orders/nav-owned-order"' in own.text
