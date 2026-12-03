"""Adversarial regressions for review findings 03–06, 13, 28, 32–33."""
import asyncio
import json

import pytest
from fastapi.responses import Response

from mirror import app, screen
from tests.conftest import as_seat


@pytest.mark.parametrize('method,path,body', [
    ('GET', 'backend-api/files/download/foreign-file', None),
    ('POST', 'backend-api/files/upload_reservations/foreign-file/complete', {}),
    ('POST', app.SEND_PATH, {'messages': [{'metadata': {'attachments': [{'id': 'foreign-file'}]}}]}),
    ('POST', 'backend-api/f/conversation/prepare', {'conversation_id': 'foreign-conversation'}),
    ('POST', app.SEND_PATH, {'messages': [{'content': {'parts': [{'asset_pointer': 'file-service://foreign-file'}]}}]}),
])
async def test_resources_refused_before_any_gate_call(proxy, method, path, body, monkeypatch):
    client, base, _, upstream = proxy
    async def forbidden(*args, **kwargs):
        pytest.fail('unauthorized resource reached Gate')
    monkeypatch.setattr(app.Gate, 'open', forbidden)
    monkeypatch.setattr(app.Gate, 'access_token', forbidden)
    monkeypatch.setattr(app.Gate, 'prime', forbidden)
    r = await client.request(method, base + '/' + path, json=body, headers=as_seat('seat-2'))
    assert r.status_code == 403


@pytest.mark.parametrize('host', [
    '127.0.0.1#.oaiusercontent.com', '127.0.0.1?.oaiusercontent.com',
    'a%23.oaiusercontent.com', 'a%253f.oaiusercontent.com', 'a@b.oaiusercontent.com',
    'a:443.oaiusercontent.com', '-a.oaiusercontent.com', 'a..oaiusercontent.com',
    'a\\.oaiusercontent.com', 'a\n.oaiusercontent.com',
])
def test_upload_authority_is_dns_only(host):
    assert app._blob_target('__upload/' + host + '/x') is None


def test_valid_upload_authority():
    assert app._blob_target('__upload/blob-1.oaiusercontent.com/x') == ('blob-1.oaiusercontent.com', 'x')


@pytest.mark.parametrize('depth', [0, 1, 2, 3])
def test_nested_json_credentials(depth):
    data = {'accessToken': 'synthetic-secret', 'sessionToken': 'synthetic-session', 'cf_clearance': 'synthetic-clearance'}
    for _ in range(depth):
        data = {'payload': json.dumps(data)}
    out = screen.Screener('', 'account').scrub(json.dumps(data))
    assert 'synthetic-' not in out


@pytest.mark.parametrize('mime', ['application/json', 'application/octet-stream', 'text/event-stream'])
async def test_session_cannot_bypass_screen_by_mime(proxy, mime):
    client, base, _, upstream = proxy
    upstream.pages['/api/auth/session'] = (mime, b'{"sessionToken":"synthetic-secret"}')
    r = await client.get(base + '/api/auth/session')
    assert b'synthetic-secret' not in r.content


async def test_large_account_body_fails_closed(proxy, monkeypatch):
    client, base, _, upstream = proxy
    monkeypatch.setattr(app, 'MAX_BUFFER', 1024)
    upstream.pages['/backend-api/me'] = ('application/json', b'{"sessionToken":"synthetic-secret","padding":"' + b'x'*1200 + b'"}')
    r = await client.get(base + '/backend-api/me')
    assert r.status_code == 502
    assert b'synthetic-secret' not in r.content


def test_cookie_risk_families_never_leave_server():
    from types import SimpleNamespace
    r = Response()
    upstream = SimpleNamespace(pairs=[('set-cookie', n + '=synthetic-secret; Path=/') for n in
        ['cf_clearance', '__cf_bm', '_cfuvid', '__Secure-next-auth.session-token.9']])
    app._attach_set_cookies(r, upstream)
    assert 'synthetic-secret' not in str(r.raw_headers)


@pytest.mark.parametrize('name', ['access_token', 'refreshToken', 'session_token.2',
                                  '__Secure-next-auth.session-token.9'])
def test_sensitive_cookie_cleanup_preserves_exact_cookie_name(name):
    from types import SimpleNamespace
    response = Response()
    app._attach_set_cookies(response, SimpleNamespace(pairs=[
        ('set-cookie', name + '=synthetic-secret; Path=/')]))
    headers = response.headers.getlist('set-cookie')
    assert all('synthetic-secret' not in header for header in headers)
    assert any(header.startswith(name + '=') and 'Max-Age=0' in header for header in headers)


async def test_cancelled_open_is_reaped():
    closed = asyncio.Event()
    proceed = asyncio.Event()
    class Up:
        async def close(self):
            closed.set()
    async def opening():
        await proceed.wait()
        return Up()
    task = asyncio.create_task(app._open_with_deadline(opening(), 10))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    proceed.set()
    await asyncio.wait_for(closed.wait(), 1)


async def test_send_error_redacts_nested_credentials_headers_and_logs(proxy,monkeypatch,caplog):
    client,base,_,upstream=proxy
    async def response(writer,path):
        if path=='/'+app.SEND_PATH:
            body=b'<script>const data="{\\"sessionToken\\":\\"synthetic-error-secret\\"}";</script>'
            await upstream._send(writer,'500 Server Error',{'content-type':'text/html','x-debug':'test-token'},body)
        else:
            await original(writer,path)
    original=upstream._respond
    monkeypatch.setattr(upstream,'_respond',response)
    caplog.set_level('INFO')
    r=await client.post(base+'/'+app.SEND_PATH,json={},headers=as_seat('seat-2'))
    assert r.status_code==500
    assert b'synthetic-error-secret' not in r.content
    assert 'synthetic-error-secret' not in caplog.text
    assert 'test-token' not in r.headers.get('x-debug', '')
    assert 'test-token' not in caplog.text


async def test_gzip_response_length_is_recomputed(proxy,monkeypatch):
    import gzip
    client,base,_,upstream=proxy
    body=b'{"message":"a longer decoded response"}'
    encoded=gzip.compress(body)
    original=upstream._respond
    async def response(writer,path):
        if path=='/backend-api/me':
            await upstream._send(writer,'500 Server Error',{'content-type':'application/json','content-encoding':'gzip','content-length':str(len(encoded))},encoded)
        else:await original(writer,path)
    monkeypatch.setattr(upstream,'_respond',response)
    r=await client.get(base+'/backend-api/me')
    assert r.content==body and r.headers['content-length']==str(len(body))
    assert 'content-encoding' not in r.headers


async def test_sse_secret_split_across_transport_chunks_is_redacted():
    raw=b'data: {"sessionToken":"synthetic-secret"}\n\n'
    for cut in range(1,len(raw)):
        async def source():
            yield raw[:cut]
            yield raw[cut:]
        output=b''.join([part async for part in app._screen_stream(source(),screen.Screener('','a'))])
        assert b'synthetic-secret' not in output


def test_cached_bodies_have_entry_and_byte_limits(monkeypatch):
    import time
    monkeypatch.setattr(app,'CACHE_MAX_ENTRIES',4)
    monkeypatch.setattr(app,'CACHE_MAX_BYTES',10)
    for n in range(100):
        app._cache[('list',str(n))]=(time.monotonic(),200,[],b'12345')
        app._prune_cache()
    assert len(app._cache)<=2 and sum(len(v[3]) for v in app._cache.values())<=10
