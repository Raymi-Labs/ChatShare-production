"""PI-05: HTTP recovery for optimistic WEB addresses preserves ownership/auth."""
from dataclasses import asdict
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from gateway import chat_access, chatgpt
from utils import configs, store


OWNED = 'aaaaaaaa-1234-4567-89ab-123456789abc'
FOREIGN = 'bbbbbbbb-1234-4567-89ab-123456789abc'
UNKNOWN = 'cccccccc-1234-4567-89ab-123456789abc'
OPTIMISTIC = 'dddddddd-1234-4567-89ab-123456789abc'


@pytest.fixture
def mirror(db, monkeypatch):
    """Use the real route, ownership DB and ChatAccessBoundary; fake upstream only."""
    monkeypatch.setattr(configs, 'chat_website_origin', 'https://site.test')
    monkeypatch.setattr(configs, 'chat_hosts', {'plus': 'plus.test', 'pro': 'pro.test'})
    monkeypatch.setattr(configs, 'chat_origins', {'plus': 'https://plus.test', 'pro': 'https://pro.test'})
    store.upsert_account('synthetic-account', plan_type='plus', status='healthy')
    account_id = store.get_account('synthetic-account')['account_id']
    owner = chat_access.ChatAccess('owner', 'paid-owner', 'plus', account_id, 1)
    other = chat_access.ChatAccess('other', 'paid-other', 'plus', account_id, 1)
    for context, cid in [(owner, OWNED), (other, FOREIGN)]:
        token = chat_access._current.set(context)
        try:
            assert chat_access.save_conversation(context.owner, cid, 'saved chat', 'now')
        finally:
            chat_access._current.reset(token)
    monkeypatch.setattr(chat_access.chat_sessions, 'authorize_session',
                        lambda secret, host: asdict(owner) if secret == 'valid-device' and host == 'plus.test' else None)
    calls = []

    async def rendered(request, token):
        calls.append(('render', request.url.path, token))
        return HTMLResponse('owned conversation page')

    async def unexpected_upstream(*args, **kwargs):
        calls.append(('unexpected-upstream',))
        raise AssertionError('Optimistic reload must not dispatch to upstream')

    monkeypatch.setattr(chatgpt, '_render_account_page', rendered)
    monkeypatch.setattr(chatgpt, 'get_real_req_token', unexpected_upstream)
    monkeypatch.setattr(chatgpt, 'get_frontend_template', unexpected_upstream)
    page = FastAPI()
    page.add_api_route('/c/{conversation_id}', chatgpt.conversation_page, methods=['GET'], response_class=HTMLResponse)
    with TestClient(chat_access.ChatAccessBoundary(page), base_url='https://plus.test',
                    follow_redirects=False) as client:
        client.cookies.set('__Host-chatshare-session', 'valid-device')
        yield client, calls


@pytest.mark.parametrize('cid', [OPTIMISTIC, OWNED])
def test_optimistic_reload_redirects_to_bare_root_without_selecting_history(mirror, cid):
    client, calls = mirror
    assert str(UUID(cid)) == cid  # Fixture explicitly uses canonical UUID shape.
    response = client.get('/c/WEB:' + cid)
    assert response.status_code == 303
    assert response.headers['location'] == '/'
    assert calls == [], 'Do not render/select a latest or similarly named conversation'
    assert 'owned conversation page' not in response.text


@pytest.mark.parametrize('cid', [FOREIGN, UNKNOWN, 'WEB:not-a-uuid', 'WEB:' + 'x' * 36,
                                 'WEB:' + 'a' * 36, 'WEB:' + OPTIMISTIC.replace('-', ''),
                                 'WEB:{' + OPTIMISTIC + '}', 'WEB:' + OPTIMISTIC + ':suffix',
                                 'web:' + OPTIMISTIC, 'WEB:'])
def test_unknown_foreign_and_malformed_ids_still_404(mirror, cid):
    client, calls = mirror
    response = client.get('/c/' + cid)
    assert response.status_code == 404
    assert 'location' not in response.headers
    assert calls == []


def test_canonical_owned_conversation_still_renders(mirror):
    client, calls = mirror
    response = client.get('/c/' + OWNED)
    assert response.status_code == 200
    assert response.text == 'owned conversation page'
    assert len(calls) == 1
    assert calls[0][:2] == ('render', '/c/' + OWNED)


@pytest.mark.parametrize('secret', ['', 'expired-device'])
@pytest.mark.parametrize('cid', ['WEB:' + OPTIMISTIC, OWNED])
def test_existing_auth_boundary_rejects_unauthorized_before_route(mirror, secret, cid):
    client, calls = mirror
    client.cookies.clear()
    if secret:
        client.cookies.set('__Host-chatshare-session', secret)
    response = client.get('/c/' + cid)
    assert response.status_code == 401
    assert 'location' not in response.headers
    assert calls == []
