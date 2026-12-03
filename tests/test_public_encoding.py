"""Compression changes representation only, never protected response semantics."""
import gzip
import brotli
import pytest
from gateway.public_encoding import public_response

BODY = (b'/* Chinese UI still loaded */\n.component { color: #123456; }\n' * 200)
HEADERS = {'content-type': 'text/css; charset=utf-8', 'cache-control': 'public, max-age=31536000, immutable'}


@pytest.mark.parametrize('accept,encoding', [
    ('br, gzip', 'br'), ('gzip', 'gzip'), ('gzip;q=1, br;q=0.1', 'gzip'),
    ('br;q=0, gzip;q=0', None), ('', None), ('identity', None),
    ('*;q=1,br;q=0', 'gzip'), ('br;q=garbage', None),
])
def test_negotiation_and_exact_decoded_bytes(accept, encoding):
    response = public_response(BODY, HEADERS, accept)
    assert response.headers.get('content-encoding') == encoding
    restored = (brotli.decompress(response.body) if encoding == 'br' else
                gzip.decompress(response.body) if encoding == 'gzip' else response.body)
    assert restored == BODY
    assert int(response.headers['content-length']) == len(response.body)
    assert response.headers['cache-control'] == HEADERS['cache-control']
    assert response.headers['vary'] == 'Accept-Encoding'


@pytest.mark.parametrize('headers', [
    {**HEADERS, 'set-cookie': 'private=value'},
    {**HEADERS, 'cache-control': ''},
    {**HEADERS, 'cache-control': 'private'},
    {**HEADERS, 'cache-control': 'public, no-store'},
    {**HEADERS, 'cache-control': 'public, no-transform'},
    {**HEADERS, 'content-encoding': 'gzip'},
    {**HEADERS, 'content-type': 'text/html'},
    {**HEADERS, 'content-type': 'text/event-stream'},
    {**HEADERS, 'content-type': 'application/json'},
    {**HEADERS, 'content-type': 'image/png'},
])
def test_private_streams_and_already_encoded_responses_unchanged(headers):
    response = public_response(BODY, headers, 'br')
    assert response.body == BODY
    assert response.headers.get('content-encoding') == headers.get('content-encoding')


def test_vary_preserved_and_strong_validator_removed():
    response = public_response(BODY, {**HEADERS, 'vary': 'Origin', 'etag': '"identity"'}, 'br')
    assert response.headers['vary'] == 'Origin, Accept-Encoding'
    assert 'etag' not in response.headers


def test_different_source_bytes_never_share_compressed_output():
    for body in [BODY, BODY + b'changed']:
        assert brotli.decompress(public_response(body, HEADERS, 'br').body) == body


def test_compressed_memory_cache_has_byte_budget(monkeypatch):
    from gateway import public_encoding as module
    monkeypatch.setattr(module, 'MAX_CACHE_BYTES', 100)
    module._cache.clear()
    module._cache_bytes = 0
    for i in range(10):
        response = public_response(BODY + bytes([i]), HEADERS, 'br')
        assert brotli.decompress(response.body) == BODY + bytes([i])
    assert module._cache_bytes <= module.MAX_CACHE_BYTES
    assert module._cache_bytes == sum(len(body) for body in module._cache.values())


def test_disk_cache_negotiates_each_request_and_head(monkeypatch, tmp_path):
    from gateway import public_assets
    from utils import configs
    from starlette.applications import Starlette
    from starlette.routing import Route
    from starlette.responses import Response
    from starlette.testclient import TestClient
    calls = []
    async def upstream(request):
        calls.append(request.url.path)
        return Response(BODY, headers=HEADERS)
    monkeypatch.setattr(public_assets, 'ROOT', tmp_path / 'assets')
    monkeypatch.setattr(configs, 'chat_hosts', {'free': 'free.test'})
    app = Starlette(routes=[Route('/{path:path}', upstream)])
    app.add_middleware(public_assets.PublicAssetCache)
    with TestClient(app, base_url='https://free.test') as client:
        assert client.get('/cdn/assets/root.css').content == BODY
        for accept, encoding in [('br', 'br'), ('gzip', 'gzip'), ('identity', None)]:
            response = client.get('/cdn/assets/root.css', headers={'accept-encoding': accept})
            assert response.content == BODY
            assert response.headers.get('content-encoding') == encoding
            head = client.head('/cdn/assets/root.css', headers={'accept-encoding': accept})
            assert not head.content
            assert head.headers['content-length'] == response.headers['content-length']
            assert head.headers.get('content-encoding') == encoding
        assert len(calls) == 1
        assert (next(public_assets.ROOT.glob('*.body'))).read_bytes() == BODY


def test_website_static_payload_budget():
    from pathlib import Path
    root = Path(__file__).resolve().parents[1] / 'templates'
    names = ['_theme.css', 'chat_preparation.js', 'announcement_badge.js', 'feature_quotas.js', 'website_navigation.js']
    # Same two requests as production; lock the transmitted bytes, not source formatting.
    bundles = [root.joinpath(names[0]).read_bytes(), b'\n'.join(root.joinpath(name).read_bytes() for name in names[1:])]
    assert sum(len(public_response(body, HEADERS, 'br').body) for body in bundles) <= 15000
