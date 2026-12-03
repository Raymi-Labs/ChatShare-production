import json
from urllib.parse import unquote

import pytest
from mirror.accesslog import SafeAccessLog
from starlette.requests import Request

from mirror import app, isolate, screen


@pytest.mark.parametrize('method', ['GET', 'PATCH', 'DELETE'])
@pytest.mark.parametrize('resource', ['conversation', 'files'])
@pytest.mark.parametrize('suffix', ['mine/%2e%2e/foreign', 'mine/../foreign', 'mine/%2e/foreign',
    'mine%2fforeign', 'mine%5cforeign', 'mine/%252e%252e/foreign', 'mine//foreign'])
async def test_path_rejected_before_pool_or_gate(method, resource, suffix):
    raw = f'/backend-api/{resource}/{suffix}'
    path = unquote(raw)
    request = Request({'type': 'http', 'path': path, 'raw_path': raw.encode(), 'method': method})
    class NoPool:
        def __getattr__(self, name):
            pytest.fail('path reached pool before rejection: ' + name)
    response = await app._forward(request, path[1:], NoPool(), b'')
    assert response.status_code == 400
    assert b'foreign' not in response.body


@pytest.mark.parametrize('newline', ['\n', '\r\n'])
@pytest.mark.parametrize('key', ['sessionToken', r'session\u0054oken', 'refreshToken', 'cf_clearance'])
async def test_multiline_sse_every_split(newline, key):
    raw = newline.join(['event: message', f'data: {{"{key}":', 'data: "new-rotation-canary"}', '', '']).encode()
    for cut in range(len(raw)+1):
        async def source():
            yield raw[:cut]
            yield raw[cut:]
        out = b''.join([c async for c in app._screen_stream(source(), screen.Screener('', 'a'))])
        assert b'new-rotation-canary' not in out
        assert b'event: message' in out


async def test_upload_json_lines_screened_at_every_chunk_split():
    raw=b'{"session\\u0054oken":"upload-secret","status":"processing"}\n{"status":"ready"}\n'
    for cut in range(len(raw)+1):
        async def source():
            yield raw[:cut]
            yield raw[cut:]
        out=b''.join([c async for c in app._screen_stream(source(),screen.Screener('','a'),allow_json_lines=True)])
        assert b'upload-secret' not in out
        assert [json.loads(line)['status'] for line in out.splitlines()]==['processing','ready']


@pytest.mark.parametrize('raw', [b'{"status":"ready"}', b'{"status":\n', b'{"status":"ready"}\ndata: [DONE]\n'])
async def test_upload_json_lines_reject_truncated_or_mixed_frames(raw):
    async def source():
        yield raw
    with pytest.raises((app.UnsafeResponse,ValueError)):
        async for _ in app._screen_stream(source(),screen.Screener('','a'),allow_json_lines=True):
            pass


async def test_regular_sse_rejects_json_lines():
    async def source():
        yield b'{"status":"ready"}\n'
    with pytest.raises(app.UnsafeResponse):
        async for _ in app._screen_stream(source(),screen.Screener('','a')):
            pass


@pytest.mark.parametrize('doc', [None, [], {'conversations': [{'id': 'foreign'}]},
    {'items': {}}, {'items': [], 'error': {'items': [{'id': 'foreign'}]}},
    {'items': [], 'total': 'foreign'}])
def test_unknown_list_schema_refused(doc):
    with pytest.raises(isolate.UnsafeList):
        isolate.filter_list(json.dumps(doc).encode(), 'id', None, 'seat')


def test_mixed_list_rows_never_expose_unknown_rows():
    from types import SimpleNamespace
    book = SimpleNamespace(owns=lambda key, seat: key == 'mine')
    out = isolate.filter_list(b'{"items":["foreign",null,{"title":"foreign"},{"id":"mine"}],"total":4}', 'id', book, 'seat')
    assert json.loads(out) == {'items': [{'id': 'mine'}], 'total': 1}


@pytest.mark.parametrize('path', ['/reset', '/enter', '/verify', '/cancel-deletion'])
async def test_access_log_never_records_query(path, caplog):
    caplog.set_level('INFO')
    async def target(scope, receive, send):
        await send({'type': 'http.response.start', 'status': 200, 'headers': []})
    async def send(message):
        pass
    await SafeAccessLog(target)({'type':'http', 'method':'GET', 'path':path,
        'query_string': b't=query-capability-canary'}, None, send)
    assert 'query-capability-canary' not in caplog.text
    assert path in caplog.text and 'ms=' in caplog.text


@pytest.mark.parametrize('body', [b'{"conversations":[{"id":"foreign","title":"foreign-marker"}]}', b'[]', b'not-json'])
async def test_unknown_list_schema_full_forward_never_returns_resources(proxy, body):
    from tests.conftest import as_seat
    client,base,_,upstream=proxy
    upstream.pages['/backend-api/conversations']=('application/json',body)
    response=await client.get(base+'/backend-api/conversations',headers=as_seat('seat-2'))
    assert response.status_code==502
    assert b'foreign-marker' not in response.content
