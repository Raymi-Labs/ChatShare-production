import pytest
from starlette.applications import Starlette
from starlette.responses import Response
from starlette.routing import Route
from starlette.testclient import TestClient
from gateway import public_assets as cache
from utils import configs


@pytest.fixture
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(cache, 'ROOT', tmp_path/'assets')
    monkeypatch.setattr(configs, 'chat_hosts', {'plus': 'plus.test', 'pro': 'pro.test'})
    calls = []
    async def upstream(request):
        calls.append(request.url.path)
        return Response(request.headers['host'].encode()+b'\x00\xff', media_type='application/octet-stream')
    app = Starlette(routes=[Route('/{path:path}', upstream)])
    app.add_middleware(cache.PublicAssetCache)
    return TestClient(app, base_url='https://plus.test'), calls


def test_final_bytes_persist_across_middleware_instances_and_origin_isolation(setup):
    client, calls = setup
    first = client.get('/cdn/assets/font-123.woff2')
    assert first.content == b'plus.test\x00\xff'
    assert client.get('/cdn/assets/font-123.woff2').headers['x-asset-cache'] == 'disk'
    assert len(calls) == 1
    replacement = Starlette(routes=client.app.routes)
    replacement.add_middleware(cache.PublicAssetCache)
    with TestClient(replacement, base_url='https://plus.test') as restarted:
        assert restarted.get('/cdn/assets/font-123.woff2').content == first.content
        assert len(calls) == 1
    assert client.get('/cdn/assets/font-123.woff2', headers={'host':'pro.test'}).content == b'pro.test\x00\xff'
    assert len(calls) == 2
    assert client.head('/cdn/assets/font-123.woff2').content == b''
    assert len(calls) == 2


@pytest.mark.parametrize('path', ['/backend-api/models', '/', '/cdn/assets/app.js?private=1', '/cdn/assets/../secret'])
def test_private_or_ambiguous_requests_never_enter_disk_cache(setup, path):
    client, calls = setup
    for _ in range(2):
        assert 'x-asset-cache' not in client.get(path).headers
    assert len(calls) == 2


@pytest.mark.parametrize('status,headers', [(403,{}),(200,{'set-cookie':'private=x'}),(200,{'content-type':'text/html'}),(200,{'content-type':'application/json'}),
                                           (200,{'cache-control':'private'}),(200,{'cache-control':'no-store'})])
def test_errors_and_session_responses_are_not_saved(setup, status, headers):
    client, _ = setup
    async def endpoint(request):return Response(b'error',status_code=status,headers=headers)
    app = Starlette(routes=[Route('/{path:path}',endpoint)])
    app.add_middleware(cache.PublicAssetCache)
    with TestClient(app,base_url='https://plus.test') as browser:
        browser.get('/cdn/assets/app.js')
        assert 'x-asset-cache' not in browser.get('/cdn/assets/app.js').headers


def test_cache_evicts_generated_files_at_byte_budget(setup, monkeypatch):
    client, _ = setup
    monkeypatch.setattr(cache,'MAX_BYTES',24)
    for n in range(4):client.get(f'/cdn/assets/font-{n}.woff2')
    assert sum(p.stat().st_size for p in cache.ROOT.glob('*.body')) <= 24


def test_bounded_stylesheet_recovery_reuses_public_disk_cache(setup):
    client,calls=setup
    first=client.get('/cdn/assets/root-test.css')
    retry=client.get('/cdn/assets/root-test.css?chatshare_recover=1')
    assert retry.content==first.content
    assert retry.headers['x-asset-cache']=='disk'
    assert len(calls)==1
    client.get('/cdn/assets/root-test.css?chatshare_recover=1&private=1')
    assert len(calls)==2
