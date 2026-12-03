"""An idle configured runtime must admit imports without fabricating a browser."""
from types import SimpleNamespace
import httpx
import pytest
from tests.test_linux_chrome_runtime import runtime_module


def test_partitioned_cookies_are_not_flattened(runtime_module):
    from capture import exportable_cookies
    normal = {'name':'oai-did','value':'synthetic'}
    partitioned = {'name':'cf_clearance','value':'synthetic','partitionKey':'https://chatgpt.com'}
    assert exportable_cookies([normal, partitioned]) == [normal]
    assert 'partitionKey' in partitioned
    for name in ('oai-did','__Secure-next-auth.session-token.0'):
        with pytest.raises(ValueError,match='partitioned_identity_cookie'):
            exportable_cookies([dict(partitioned,name=name)])


async def test_idle_runtime_ready_but_browser_not_running(runtime_module, tmp_path, monkeypatch):
    novnc = tmp_path / 'novnc'
    novnc.mkdir()
    (novnc / 'vnc.html').write_text('synthetic')
    monkeypatch.setattr(runtime_module.shutil, 'which', lambda name: '/bin/' + name)
    monkeypatch.setattr(runtime_module.subprocess, 'run', lambda *a, **k: SimpleNamespace(stdout='Google Chrome 150.0.0.0'))
    app = runtime_module.create_app({'api_key':'synthetic', 'profiles_dir':str(tmp_path/'profiles'),
        'chrome_version':'150.0.0.0','novnc_dir':str(novnc)})
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),base_url='http://test') as client:
        response = await client.get('/health',headers={'Authorization':'Bearer synthetic'})
        assert response.json() == {'ready':True,'running':True,'browser_running':False}
        monkeypatch.setattr(runtime_module.shutil, 'which', lambda name: None)
        assert (await client.get('/health',headers={'Authorization':'Bearer synthetic'})).json()['ready'] is False
        assert (await client.get('/health')).status_code == 403


async def test_loopback_noauth_requires_explicit_literal_local_target(runtime_module):
    import proxy_bridge
    for config in ({'host':'127.0.0.1','port':1},
                   {'host':'proxy.test','port':1,'allow_loopback_noauth':True},
                   {'host':'192.0.2.1','port':1,'allow_loopback_noauth':True}):
        with pytest.raises(ValueError, match='authenticated_proxy_required'):
            await proxy_bridge.start(config, 0)
    server = await proxy_bridge.start({'host':'127.0.0.1','port':1,'allow_loopback_noauth':True},0)
    server.close()
    await server.wait_closed()
