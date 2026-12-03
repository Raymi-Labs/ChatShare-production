import pytest
from httpx import ASGITransport, AsyncClient
from tests.test_web import client, _make_admin, _admin_login
from carpool.csrf import token_for


async def test_admin_csrf_origin_token_and_form(client):
    _make_admin(client)
    await _admin_login(client)
    page=await client.get('/admin')
    expected=token_for(client.cookies.get('admin_sid'))
    assert 'name="csrf_token"' in page.text and expected in page.text
    async with AsyncClient(transport=ASGITransport(app=client.app_module.app),base_url='http://test',cookies=client.cookies) as raw:
        for headers in ({}, {'origin':'http://sibling.test','x-csrf-token':expected},
                        {'origin':'http://test'}, {'origin':'http://test','x-csrf-token':'wrong'}):
            assert (await raw.post('/admin/logout',headers=headers)).status_code==403
            assert (await raw.get('/admin')).status_code==200
        assert (await raw.post('/admin/logout',headers={'origin':'http://test','x-csrf-token':expected})).status_code==303


async def test_admin_login_refuses_sibling_origin(client):
    async with AsyncClient(transport=ASGITransport(app=client.app_module.app),base_url='http://test') as raw:
        r=await raw.post('/admin/login',headers={'origin':'http://sibling.test'},data={'username':'any','password':'any'})
        assert r.status_code==403 and 'set-cookie' not in r.headers
