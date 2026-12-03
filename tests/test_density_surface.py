"""Seat-owned density governs shared/exclusive UI and backend surfaces."""
import pytest
from gateway import account_surface, chat_access
from utils import store, seat_store

@pytest.fixture
def solo(db):
    context=chat_access.ChatAccess('u','e','pro','a',1)
    with store._connect() as c:
        c.execute("INSERT INTO user_entitlements(entitlement_id,user_id,tier,delivery_state) VALUES('e','u','pro','adopted')")
        c.execute("INSERT INTO entitlement_seats VALUES('e','a','o','solo',1,0)")
        c.commit()
    token=chat_access._current.set(context)
    yield context
    chat_access._current.reset(token)

@pytest.mark.parametrize('path', ['/projects','/health','/scheduled','/plugins','/sites','/library','/images','/gpts',
 '/backend-api/gizmos/snorlax/upsert','/backend-alt/ps/plugins/installed','/backend-api/websites',
 '/backend-api/files/library/nodes','/backend-api/tasks','/backend-api/health','/backend-api/connectors',
 '/backend-api/user_system_messages','/backend-api/images/bootstrap','/backend-api/aip/connectors/batch'])
def test_shared_restricted_surfaces(path):
    assert account_surface.account_surface_response(path,'GET').status_code == 403

@pytest.mark.parametrize('path', ['/projects','/health','/scheduled','/plugins','/sites','/library','/images','/gpts',
 '/settings','/backend-api/gizmos/snorlax/upsert','/backend-alt/ps/plugins/installed','/backend-api/websites',
 '/backend-api/files/library/nodes','/backend-api/tasks','/backend-api/health','/backend-api/connectors',
 '/backend-api/user_system_messages','/backend-api/images/bootstrap','/backend-api/aip/connectors/batch'])
def test_solo_opens_supported_surfaces(solo,path):
    assert account_surface.account_surface_response(path,'GET') is None

@pytest.mark.parametrize('path,method', [('/api/auth/session','GET'),('/backend-api/files','POST'),
 ('/backend-api/files/file-1/download','GET'),('/backend-api/ecosystem/widget','GET'),
 ('/backend-api/f/conversation','POST')])
def test_core_tools_remain_open(path,method):
    assert account_surface.account_surface_response(path,method) is None

def test_solo_is_derived_from_current_seat_not_client_or_stale_context(solo):
    assert account_surface.is_exclusive()
    with store._connect() as c:
        c.execute("UPDATE entitlement_seats SET density='shared' WHERE entitlement_id='e'");c.commit()
    assert not account_surface.is_exclusive()

@pytest.mark.parametrize('change', ["released=1","account_id='other'","generation=2"])
def test_stale_or_released_solo_cannot_elevate(solo,change):
    with store._connect() as c:
        c.execute('UPDATE entitlement_seats SET '+change);c.commit()
    assert not account_surface.is_exclusive()

@pytest.mark.parametrize('path', ['/backend-api/payments/checkout','/backend-api/accounts/deactivate','/auth/login'])
def test_solo_still_cannot_change_account_ownership(solo,path):
    assert account_surface.account_surface_response(path,'POST').status_code==403

@pytest.mark.asyncio
@pytest.mark.parametrize('path', ['projects', 'health', 'scheduled', 'plugins', 'sites', 'library', 'images', 'gpts'])
async def test_solo_reload_uses_sanitized_chat_renderer(solo, monkeypatch, path):
    from gateway import backend
    from starlette.requests import Request
    from starlette.responses import HTMLResponse
    async def render(request):
        return HTMLResponse('sanitized personal space')
    async def raw(*args, **kwargs):
        pytest.fail('Personal page must not use raw upstream HTML')
    monkeypatch.setattr(backend, 'chatgpt_html', render)
    monkeypatch.setattr(backend, 'chatgpt_reverse_proxy', raw)
    request = Request({'type':'http', 'method':'GET', 'path':'/'+path,
                       'query_string':b'', 'headers':[(b'accept', b'text/html')]})
    response = await backend.reverse_proxy(request, path)
    assert response.body == b'sanitized personal space'

@pytest.mark.parametrize('exclusive', [False, True])
def test_density_browser_policy(monkeypatch, tmp_path, exclusive):
    import subprocess
    from pathlib import Path
    from gateway.chat_ui_policy import inject_chat_ui_policy
    monkeypatch.setattr(account_surface, 'is_exclusive', lambda: exclusive)
    fixture = '''<html><head></head><body>
    <a href="/projects">Projects</a><a href="/health">Health</a>
    <div class="__menu-item" data-sidebar-item="true" aria-haspopup="menu">More</div>
    <button data-testid="accounts-profile-button" onclick="window.opened=true">Profile</button>
    <button>Set up MFA</button><button>Billing</button><button aria-label="Download apps"></button><button>Upload from computer</button>
    <button>Deep research</button><div class="__menu-item" tabindex="0">Add from library</div>
    <script>window.opened=false</script></body></html>'''
    file = tmp_path/'density.html'
    file.write_text(inject_chat_ui_policy(fixture))
    result = subprocess.run(['node', str(Path(__file__).with_name('density_surface_browser.cjs')),
        str(file), str(exclusive)], capture_output=True, text=True, timeout=45)
    assert result.returncode == 0, result.stdout+result.stderr

def test_exclusive_subscription_read_is_only_the_sanitized_route(solo):
    assert account_surface.account_surface_response('/backend-api/subscriptions', 'GET') is None
    for path, method in [('/backend-api/subscriptions', 'POST'),
                         ('/backend-alt/subscriptions', 'GET'),
                         ('/backend-api/subscriptions/cancel', 'POST')]:
        assert account_surface.account_surface_response(path, method).status_code == 403

@pytest.mark.parametrize('path', ['/backend-api/accounts/optimized/check', '/backend-alt/accounts/optimized/check'])
def test_account_bootstrap_read_is_not_account_management(path):
    assert account_surface.account_surface_response(path, 'GET') is None
    assert account_surface.account_surface_response(path, 'POST').status_code == 403


def test_store_reload_hydrates_route_data_and_imports_matched_module():
    import json
    import re
    from gateway.chatgpt import _personal_page_loader
    table = [{'_1':2}, 'loaderData', {'_3':4}, 'root', {}]
    stream = json.dumps(json.dumps(table)+'\n')
    html = '<script>window.__reactRouterContext.streamController.enqueue('+stream+');</script>'
    html += '<script type="module">import("/cdn/assets/entry.client-test.js");</script>'
    result = _personal_page_loader(html, '/gpts')
    encoded = re.search(r'enqueue\((.*)\);</script>', result)[1]
    result_table = json.loads(json.loads(encoded))
    loaders = result_table[2]
    names = [result_table[int(key[1:])] for key in loaders]
    assert 'root' in names and 'routes/gpts._index' in names
    assert 'await import(window.__reactRouterManifest.routes["routes/gpts._index"].module)' in result
    assert _personal_page_loader(html, '/') == html

@pytest.mark.parametrize('field', ['project_id', 'gizmo_id'])
def test_shared_cannot_invoke_hidden_spaces_via_chat_body(field):
    from fastapi import HTTPException
    with pytest.raises(HTTPException) as exc:
        account_surface.enforce_personal_conversation({field:'resource'})
    assert exc.value.status_code == 403


def test_solo_can_use_personal_spaces_and_shared_can_use_chat_tools(solo):
    account_surface.enforce_personal_conversation({'gizmo_id':'g-test'})
    token = chat_access._current.set(None)
    try:
        account_surface.enforce_personal_conversation({'gizmo_id':None,
            'system_hints':['research'], 'messages':[{'content':{'parts':['test']}}]})
    finally:
        chat_access._current.reset(token)


def test_image_loader_contains_only_supplied_ui_configuration():
    import json
    from gateway.chatgpt import _personal_page_loader
    from gateway.frontend_sync import FrontendSessionError
    html = '<script>window.__reactRouterContext.streamController.enqueue(' + json.dumps(
        json.dumps([{'_1':2}, 'loaderData', {}])+'\n') + ');</script>'
    html += '<script type="module">import("/cdn/assets/entry.client-test.js");</script>'
    data = {'imagesTitleVersion':'2.5', 'noAuthImagesAppComposerEnabled':False,
            'isNoAuthImageGenPromptCarryoverEnabled':False}
    result = _personal_page_loader(html, '/images', data)
    assert 'routes/($lang).images._index' in result
    assert 'imagesTitleVersion' in result
    with pytest.raises(FrontendSessionError):
        _personal_page_loader(html, '/images')
    with pytest.raises(FrontendSessionError):
        _personal_page_loader('<html></html>', '/gpts')


def test_shared_bootstrap_can_read_sanitized_subscription_without_billing_access():
    assert account_surface.account_surface_response('/backend-api/subscriptions', 'GET') is None
    for path, method in [('/backend-api/subscriptions', 'POST'),
                         ('/backend-alt/subscriptions', 'GET'),
                         ('/backend-api/payments/checkout', 'POST')]:
        assert account_surface.account_surface_response(path, method).status_code == 403
