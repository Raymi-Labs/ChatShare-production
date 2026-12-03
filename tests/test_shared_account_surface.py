"""Shared users get Chat, not the upstream account's billing/auth controls."""
import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from gateway import chat_access, login
from utils import configs

@pytest.fixture
def origins(monkeypatch):
    monkeypatch.setattr(configs, 'chat_hosts', {'plus': 'plus.chatshare.test'})
    monkeypatch.setattr(configs, 'chat_origins', {'plus': 'https://plus.chatshare.test'})
    monkeypatch.setattr(configs, 'chat_website_origin', 'https://chatshare.test')
    monkeypatch.setattr(chat_access.chat_sessions, 'authorize_session', lambda *a: dict(
        user_id='u', entitlement_id='e', tier='plus', account_id='a', generation=1))
    monkeypatch.setattr(chat_access, 'credential', lambda: 'synthetic')

@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['/auth/logout', '/auth/logout/', '/logout', '/login'])
async def test_chat_exit_returns_website_without_upstream_or_seed_form(origins, path):
    async def forbidden(*args):
        pytest.fail('Account exit reached legacy/upstream routing')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=chat_access.ChatAccessBoundary(forbidden))) as c:
        r = await c.get('https://plus.chatshare.test'+path+'?callbackUrl=https://evil.test')
    assert r.status_code == 303
    assert r.headers['location'] == 'https://chatshare.test/dashboard'
    assert r.headers['cache-control'] == 'no-store'
    assert 'set-cookie' not in r.headers  # Website login is intentionally retained.

@pytest.mark.asyncio
async def test_nextauth_signout_returns_local_destination_without_revoking_owner(origins):
    async def forbidden(*args):
        pytest.fail('Signout reached upstream')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=chat_access.ChatAccessBoundary(forbidden))) as c:
        r = await c.post('https://plus.chatshare.test/api/auth/signout',
                         headers={'origin':'https://plus.chatshare.test'})
    assert r.status_code == 200
    assert r.json() == {'url':'https://chatshare.test/dashboard'}

@pytest.mark.asyncio
@pytest.mark.parametrize('method,path', [
    ('GET','/settings'), ('GET','/pricing'), ('GET','/upgrade'), ('GET','/help'),
    ('GET','/profile'), ('GET','/personalization'), ('GET','/auth/login'),
    ('GET','/api/auth/signin'), ('POST','/backend-api/payments/checkout'),
    ('GET','/backend-alt/subscriptions'), ('POST','/backend-api/settings/profile'),
    ('DELETE','/backend-alt/accounts/deactivate'), ('GET','/backend-api/accounts/mfa_info'),
    ('PATCH','/backend-api/me'),
])
async def test_account_management_never_reaches_upstream(origins, method, path):
    async def forbidden(*args):
        pytest.fail('Account management reached upstream')
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=chat_access.ChatAccessBoundary(forbidden))) as c:
        r = await c.request(method,'https://plus.chatshare.test'+path,headers={'origin':'https://plus.chatshare.test'})
    assert r.status_code == 403

@pytest.mark.asyncio
@pytest.mark.parametrize('host,path,method', [
    ('chatshare.test','/settings','POST'), ('chatshare.test','/help','GET'),
    ('chatshare.test','/signout','POST'), ('plus.chatshare.test','/api/auth/session','GET'),
    ('plus.chatshare.test','/backend-api/accounts/check/v4-2023-04-27','GET'),
    ('plus.chatshare.test','/backend-api/settings','GET'),
    ('plus.chatshare.test','/backend-api/f/conversation','POST'),
])
async def test_chat_bootstrap_generation_and_website_account_pages_are_preserved(origins,host,path,method):
    from starlette.responses import Response
    async def downstream(scope,receive,send):
        await Response('allowed')(scope,receive,send)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=chat_access.ChatAccessBoundary(downstream))) as c:
        r = await c.request(method,'https://'+host+path,headers={'origin':'https://'+host})
    assert r.status_code == 200
    assert r.text == 'allowed'

def test_legacy_login_no_longer_renders_token_form(origins):
    app=FastAPI()
    app.add_api_route('/login',login.login_html)
    r=TestClient(app).get('/login',follow_redirects=False)
    assert r.status_code == 303
    assert r.headers['location'] == 'https://chatshare.test/dashboard'

def test_profile_menu_uses_local_controls_with_keyboard_and_dynamic_mounts(origins, tmp_path):
    import subprocess
    from pathlib import Path
    from gateway.chat_ui_policy import inject_chat_ui_policy
    html='''<html><head></head><body>
    <div role="button" tabindex="0" data-testid="accounts-profile-button">ChatGPT Plus</div>
    <textarea>draft survives</textarea>
    <script>
    window.accountOpens=0;
    for(const type of ['pointerdown','click','keydown']) document.addEventListener(type,e=>{
      if(e.target.closest('[data-testid="accounts-profile-button"]')) window.accountOpens++;
    });
    </script></body></html>'''
    file=tmp_path/'menu.html'
    file.write_text(inject_chat_ui_policy(html))
    result=subprocess.run(['node',str(Path(__file__).with_name('shared_account_menu_browser.cjs')),str(file)],
                          capture_output=True,text=True,timeout=40)
    assert result.returncode == 0, result.stdout+result.stderr


@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['backend-api/settings/user', 'backend-alt/settings/account_user_setting'])
async def test_direct_account_setting_changes_are_rejected_before_forwarding(origins, path, monkeypatch):
    from starlette.requests import Request
    from fastapi import HTTPException
    from gateway import backend
    async def forbidden(*args, **kwargs):
        pytest.fail('Account settings reached upstream')
    monkeypatch.setattr(backend, 'chatgpt_reverse_proxy', forbidden)
    async def receive():
        return {'type':'http.request', 'body':b'{"email":"other@example.test"}', 'more_body':False}
    request=Request({'type':'http','method':'PATCH','path':'/'+path,'query_string':b'',
                     'headers':[(b'content-type',b'application/json')]},receive)
    with pytest.raises(HTTPException) as exc:
        await backend.reverse_proxy(request,path)
    assert exc.value.status_code == 403

@pytest.mark.asyncio
@pytest.mark.parametrize('prefix', ['backend-api', 'backend-alt'])
async def test_builtin_research_catalog_remains_available_without_personal_plugins(origins, prefix):
    from starlette.responses import Response
    async def downstream(scope, receive, send):
        await Response('builtin catalog')(scope, receive, send)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=chat_access.ChatAccessBoundary(downstream))) as client:
        base = 'https://plus.chatshare.test/' + prefix + '/ps/plugins/canonical-app/'
        assert (await client.get(base+'connector_openai_deep_research')).status_code == 200
        assert (await client.get(base+'connector_gmail')).status_code == 403
        assert (await client.post(base+'connector_openai_deep_research', headers={'origin':'https://plus.chatshare.test'})).status_code == 403
