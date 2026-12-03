"""HTTP entry rejects malformed origins and does not leak flow queries to logs."""
import logging

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app import ChatExchangeLogFilter
from gateway import chat_entry
from utils import configs

WEBSITE = 'https://chatshare.test'
PLUS = 'https://plus.chatshare.test'
PRO = 'https://pro.chatshare.test'


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(configs, 'chat_website_origin', WEBSITE)
    monkeypatch.setattr(configs, 'chat_origins', {'plus': PLUS, 'pro': PRO})
    monkeypatch.setattr(configs, 'chat_hosts', {'plus': 'plus.chatshare.test', 'pro': 'pro.chatshare.test'})
    surface = FastAPI()
    surface.include_router(chat_entry.router)
    surface.add_middleware(chat_entry.ChatEntryBoundary)
    with TestClient(surface, base_url=PLUS, follow_redirects=False) as browser:
        yield browser


@pytest.mark.parametrize('url', [
    'http://chatshare.test', 'https://user:pass@chatshare.test',
    'https://chatshare.test/path', 'https://chatshare.test?code=secret',
    'https://chatshare.test#fragment', 'https://chatshare.test:bad',
    '//chatshare.test', '',
])
def test_origin_configuration_rejects_non_origin_urls(url):
    with pytest.raises(ValueError):
        configs.parse_chat_origin(url)


@pytest.mark.parametrize('headers', [
    {'origin': 'https://attacker.test'}, {'origin': 'null'},
    {'sec-fetch-site': 'cross-site'},
])
def test_cross_site_start_never_sets_flow_cookie(client, headers):
    response = client.get('/chat/start?entitlement_id=synthetic', headers=headers)
    assert response.status_code == 403
    assert 'set-cookie' not in response.headers
    assert response.headers['cache-control'] == 'no-store'
    assert response.headers['referrer-policy'] == 'no-referrer'


def test_same_site_redirect_navigation_is_allowed(client):
    response = client.get('/chat/start?entitlement_id=synthetic',
                          headers={'origin': WEBSITE, 'sec-fetch-site': 'same-site'})
    assert response.status_code == 303
    assert response.headers['location'].startswith(WEBSITE + '/chat/authorize?')


@pytest.mark.parametrize('query', ['', '?entitlement_id=one&entitlement_id=two'])
def test_missing_or_duplicate_parameters_are_private_errors(client, query):
    response = client.get('/chat/start' + query)
    assert response.status_code == 400
    assert response.headers['cache-control'] == 'no-store'
    assert response.headers['referrer-policy'] == 'no-referrer'


def test_unconfigured_hosts_fail_closed(client, monkeypatch):
    monkeypatch.setattr(configs, 'chat_origins', {})
    response = client.get('/chat/start?entitlement_id=synthetic')
    assert response.status_code == 503
    assert response.headers['cache-control'] == 'no-store'
    assert 'set-cookie' not in response.headers


def test_uvicorn_access_filter_removes_code_and_nonce_queries():
    for path in ('/chat/consume?code=secret-code', '/chat/authorize?nonce=secret-nonce'):
        record = logging.LogRecord('uvicorn.access', logging.INFO, '', 0, '%s - "%s %s HTTP/%s" %s',
                                   ('client', 'GET', path, '1.1', 303), None)
        assert ChatExchangeLogFilter().filter(record)
        assert 'secret-' not in record.getMessage()
        assert path.split('?')[0] in record.getMessage()


@pytest.mark.parametrize('method,path,status', [
    ('POST', '/chat/start', 405), ('OPTIONS', '/chat/consume', 405),
    ('GET', '/chat/unknown', 404),
])
def test_namespace_errors_are_private_and_never_become_proxy_requests(client, method, path, status):
    response = client.request(method, path, headers={'origin': 'https://attacker.test'})
    assert response.status_code == status
    assert response.headers['cache-control'] == 'no-store'
    assert response.headers['referrer-policy'] == 'no-referrer'
    assert not any(name.startswith('access-control-') for name in response.headers)


@pytest.mark.parametrize('purpose', ['prefetch', 'prefetch;prerender'])
def test_speculative_trial_navigation_does_not_start_timer(client, monkeypatch, purpose):
    from utils import trial_window
    monkeypatch.setattr(chat_entry, '_device', lambda request: ('hour@example.test', 'hour-device'))
    def unexpected(*args, **kwargs):
        raise AssertionError('Speculation must not start a trial')
    monkeypatch.setattr(trial_window, 'start', unexpected)
    response = client.get(WEBSITE + '/chat/enter/trial', headers={'sec-purpose': purpose})
    assert response.status_code == 409


def test_mirror_entry_redirects_to_website_without_replaying_query(client):
    r=client.get('/chat/enter/trial?token=do-not-forward', headers={'sec-fetch-site':'same-site'})
    assert r.status_code==303
    assert r.headers['location']==WEBSITE+'/chat/enter/trial'
    assert 'set-cookie' not in r.headers


def test_mirror_entry_still_rejects_foreign_origin(client):
    r=client.get('/chat/enter/trial',headers={'origin':'https://attacker.test'})
    assert r.status_code==403
