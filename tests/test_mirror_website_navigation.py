import pytest
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route
from starlette.testclient import TestClient
from gateway.chat_access import ChatAccessBoundary
from utils import configs

@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(configs,'chat_website_origin','https://chatshare.test')
    monkeypatch.setattr(configs,'chat_hosts',{x:x+'.chatshare.test' for x in ('free','plus','pro')})
    async def endpoint(request): return PlainTextResponse('wrong-host website')
    app=Starlette(routes=[Route('/{path:path}',endpoint,methods=['GET','POST'])])
    app.add_middleware(ChatAccessBoundary)
    return TestClient(app,base_url='https://free.chatshare.test',follow_redirects=False)

@pytest.mark.parametrize('tier',['free','plus','pro'])
@pytest.mark.parametrize('path',['/dashboard','/signin?next=%2Fdashboard','/store','/wallet','/usage'])
def test_website_pages_return_to_canonical_origin_without_chat_cookie(client,tier,path):
    r=client.get(path,headers={'host':tier+'.chatshare.test'})
    assert r.status_code==303
    assert r.headers['location']=='https://chatshare.test'+path
    assert r.headers['cache-control']=='no-store'

def test_does_not_forward_password_post_or_upstream_api(client):
    assert client.post('/signin',data={'password':'not-forwarded'}).status_code==403
    assert client.get('/backend-api/me').status_code==401
