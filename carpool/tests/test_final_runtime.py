"""ASGI runtime boundaries; no browser, child process or listening socket."""
import httpx
import pytest
from tests.test_linux_chrome_runtime import runtime_module, runtime


@pytest.mark.parametrize('error,status,code',[
    (ValueError('profile_busy'),409,'profile_busy'),
    (ValueError('chrome_version_mismatch'),422,'chrome_config_invalid'),
    (RuntimeError('synthetic failure'),502,'chrome_runtime_failed'),
    (TimeoutError(),504,'chrome_service_timeout')])
async def test_runtime_classifies_failure_without_busy_retry(runtime_module,runtime,monkeypatch,error,status,code):
    async def fail(data):raise error
    monkeypatch.setattr(runtime,'open',fail)
    monkeypatch.setattr(runtime_module,'Runtime',lambda cfg:runtime)
    app=runtime_module.create_app({'api_key':'synthetic-key'})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as c:
        response=await c.post('/sessions',json={},headers={'Authorization':'Bearer synthetic-key'})
    assert response.status_code==status and response.json()=={'error':code}


@pytest.mark.parametrize('payload,ready', [({'ready':True,'running':True},True),
    ({'ready':True,'running':False},False),({'ready':False,'running':True},False),({},False),
    ([],False),(None,False),(True,False),('ready',False)])
def test_runtime_health_probe_requires_actual_running_response(monkeypatch,payload,ready):
    from carpool import chrome_transport
    factory=httpx.Client
    seen=[]
    def transport(request):
        seen.append(request.url.path)
        return httpx.Response(200,json=payload)
    monkeypatch.setattr(chrome_transport.httpx,'Client',lambda **kw:factory(transport=httpx.MockTransport(transport),**kw))
    assert chrome_transport.runtime_ready({'base_url':'http://synthetic.test:8793','api_key':'synthetic'}) is ready
    assert seen==['/health']


@pytest.mark.parametrize('status,code,expected',[(409,'profile_busy','profile_busy'),
    (409,'unknown','chrome_service_http_409'),(422,'chrome_config_invalid','chrome_config_invalid'),
    (502,'chrome_runtime_failed','chrome_runtime_failed'),(504,'chrome_service_timeout','chrome_service_timeout')])
async def test_transport_preserves_only_known_error_codes(monkeypatch,status,code,expected):
    from carpool import chrome_transport
    factory=httpx.AsyncClient
    transport=httpx.MockTransport(lambda request:httpx.Response(status,json={'error':code}))
    monkeypatch.setattr(chrome_transport.httpx,'AsyncClient',lambda **kw:factory(transport=transport,**kw))
    with pytest.raises(ValueError,match='^'+expected+'$'):
        await chrome_transport.request({'base_url':'http://synthetic.test:8793','api_key':'synthetic'},'POST','/sessions',{})
