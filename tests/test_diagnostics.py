import asyncio
import json
import os
import time
from types import SimpleNamespace

import httpx
import pytest
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from utils import diagnostics as d


@pytest.fixture
def events(monkeypatch):
    result = []
    monkeypatch.setattr(d, '_emit', result.append)
    return result


def test_parallel_users_and_stream_failure_are_correlated_without_bodies(events):
    async def endpoint(request):
        d.bind(user_id=request.path_params['uid'], identity_state='authorized')
        d.event('upstream_response', upstream_status=400)
        async def body():
            yield b'PRIVATE CHAT CONTENT'
            await asyncio.sleep(.01)
            raise RuntimeError('SECRET URL TOKEN')
        return StreamingResponse(body())
    app = d.DiagnosticsMiddleware(Starlette(routes=[Route('/{uid}', endpoint)]))
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app, raise_app_exceptions=False), base_url='http://test') as client:
            return await asyncio.gather(client.get('/user-a?token=SECRET'), client.get('/user-b'))
    responses = asyncio.run(run())
    for uid, response in zip(('user-a', 'user-b'), responses):
        rows = [e for e in events if e['request_id'] == response.headers['x-request-id']]
        assert rows and all(row['user_id'] == uid for row in rows)
        assert rows[-1]['outcome'] == 'exception'
        assert rows[-1]['status'] == 200  # Headers alone cannot mean success.
        assert any(e['event'] == 'upstream_response' and e['upstream_status'] == 400 for e in rows)
    assert 'SECRET' not in json.dumps(events) and 'PRIVATE' not in json.dumps(events)
    assert d._current.get() is None


def test_stream_chunks_are_forwarded_immediately_and_request_id_is_server_generated(events):
    async def run():
        sent = []
        async def downstream(scope, receive, send):
            d.bind(user_id='user-a')
            await send({'type': 'http.response.start', 'status': 200, 'headers': []})
            await send({'type': 'http.response.body', 'body': b'one', 'more_body': True})
            assert sent[-1]['body'] == b'one'
            await send({'type': 'http.response.body', 'body': b'two'})
        async def send(message):
            sent.append(message)
        await d.DiagnosticsMiddleware(downstream)({'type': 'http', 'path': '/', 'method': 'GET',
            'headers': [(b'x-request-id', b'forged'), (b'x-chatshare-page', b'a' * 32)]}, None, send)
        assert dict(sent[0]['headers'])[b'x-request-id'] != b'forged'
    asyncio.run(run())
    assert events[-1]['outcome'] == 'response_complete'
    assert events[-1]['page_id'] == 'a' * 32


def test_socket_rejection_logs_safe_route_and_reason(events):
    async def run():
        async def reject(scope, receive, send):
            d.bind(user_id='user-a', reason='socket_reference_invalid')
            await send({'type': 'websocket.close', 'code': 1008})
        async def send(message):
            pass
        await d.DiagnosticsMiddleware(reject)({'type': 'websocket', 'path': '/celsius/ws-relay/ref/SECRET',
                                               'headers': []}, None, send)
    asyncio.run(run())
    assert events[-1]['status'] == 403
    assert events[-1]['reason'] == 'socket_reference_invalid'
    assert 'SECRET' not in json.dumps(events)


def test_browser_report_auth_origin_size_rate_and_identity_spoof(events, monkeypatch):
    from gateway.diagnostics import client_diagnostic, _rates
    from gateway import chat_access
    from utils import configs
    _rates.clear()
    monkeypatch.setattr(configs, 'chat_origins', {'plus': 'https://plus.test'})
    monkeypatch.setattr(chat_access, 'current', lambda: SimpleNamespace(user_id='real-user'))
    async def endpoint(request):
        d.bind(user_id='real-user')
        return await client_diagnostic(request)
    client = TestClient(d.DiagnosticsMiddleware(Starlette(routes=[Route('/diagnostics/client', endpoint, methods=['POST'])])),
                        base_url='https://plus.test')
    payload = {'category': 'http_error', 'status': 400, 'user_id': 'victim', 'message': 'SECRET',
               'page_id': 'a' * 32, 'related_request_id': 'b' * 32}
    assert client.post('/diagnostics/client', json=payload).status_code == 403
    headers = {'origin': 'https://plus.test'}
    assert client.post('/diagnostics/client', json=payload, headers=headers).status_code == 204
    row = next(e for e in events if e['event'] == 'browser_report')
    assert row['user_id'] == 'real-user' and row['related_request_id'] == 'b' * 32
    assert 'SECRET' not in json.dumps(events) and 'victim' not in json.dumps(events)
    assert client.post('/diagnostics/client', json={'category': []}, headers=headers).status_code == 400
    assert client.post('/diagnostics/client', content=b'x' * 2049, headers=headers).status_code == 413
    for _ in range(30):
        response = client.post('/diagnostics/client', json=payload, headers=headers)
    assert response.status_code == 429
    monkeypatch.setattr(chat_access, 'current', lambda: None)
    assert client.post('/diagnostics/client', json=payload, headers=headers).status_code == 401


def test_failed_session_attribution_does_not_authorize_or_cross_host(db, events):
    from utils import store, chat_sessions
    with store._connect() as conn:
        chat_sessions.migrate(conn)
        conn.execute('INSERT INTO chat_sessions(session_digest,sid,user_id,entitlement_id,account_id,generation,pw_version,host,created_at,expires_at) '
                     'VALUES(?,?,?,?,?,?,?,?,?,?)', (chat_sessions._digest('s' * 32), 'sid', 'user-a', 'trial', 'account', 1, 1, 'plus.test', 1, 2))
    token = d._current.set({})
    try:
        assert d.failed_session('s' * 32, 'pro.test') is None
        assert 'user_id' not in d._current.get()
        assert d.failed_session('s' * 32, 'plus.test') is None
        assert d._current.get()['identity_state'] == 'rejected_session'
        assert d._current.get()['user_id'] == 'user-a'
        assert chat_sessions.authorize_session('s' * 32, 'plus.test') is None
    finally:
        d._current.reset(token)


def test_retention_and_user_query(tmp_path):
    from scripts.support_trace import query
    active = tmp_path / 'requests-1.jsonl'
    active.write_text(json.dumps({'user_id': 'user-a', 'ts': time.time(), 'event': 'failed'}) + '\n' +
                      json.dumps({'user_id': 'user-b', 'ts': time.time()}) + '\npartial')
    old = tmp_path / 'requests-2.jsonl.1'
    old.write_text('old')
    os.utime(old, (1, 1))
    d._prune(tmp_path, active)
    assert not old.exists() and active.exists()
    assert [r['event'] for r in query(tmp_path, 'user-a')] == ['failed']


def test_disk_writer_persists_safe_records():
    token = d._current.set({'request_id': 'a' * 32})
    try:
        d.bind(user_id='test-persist')
        d.event('forced_failure', reason='init_failed', token='SECRET', body='PRIVATE')
    finally:
        d._current.reset(token)
    d._queue.join()
    from scripts.support_trace import query
    rows = query(d.directory(), 'test-persist')
    assert rows[-1]['reason'] == 'init_failed'
    assert 'SECRET' not in json.dumps(rows) and 'PRIVATE' not in json.dumps(rows)


def test_enabled_app_mounts_reports_before_mirror_catchall(tmp_path):
    import subprocess
    import sys
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    (tmp_path / 'templates').symlink_to(root / 'templates', target_is_directory=True)
    (tmp_path / 'version.txt').write_text('test-diagnostics')
    env = {**os.environ, 'ENABLE_GATEWAY': 'true',
           'PYTHONPATH': str(Path(__file__).resolve().parents[1]),
           'CHAT_WEBSITE_ORIGIN': 'https://site.test', 'CHAT_PLUS_ORIGIN': 'https://plus.site.test',
           'CHAT_PRO_ORIGIN': 'https://pro.site.test'}
    source = '''
from app import app
from starlette.testclient import TestClient
paths = [getattr(r, 'path', '') for r in app.routes]
assert paths.index('/diagnostics/client') < paths.index('/{path:path}')
client = TestClient(app, base_url='https://site.test')
response = client.post('/diagnostics/client', json={'category': 'observer_ready'}, headers={'origin': 'https://site.test'})
assert response.status_code == 401, response.status_code
assert len(response.headers['x-request-id']) == 32
print('diagnostic route mounted and rejects anonymous reports')
'''
    result = subprocess.run([sys.executable, '-c', source], env=env, cwd=tmp_path,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr[-3000:]


def test_handled_protocol_failure_has_reason_and_code_location(events):
    from fastapi import FastAPI, HTTPException
    from starlette.exceptions import HTTPException as StarletteHTTPException
    app = FastAPI()
    app.add_exception_handler(StarletteHTTPException, d.http_exception_handler)
    @app.get('/backend-api/conversation')
    def reject():
        d.bind(user_id='user-a')
        raise HTTPException(422, 'protocol_unsupported: conversation cannot be classified')
    client = TestClient(d.DiagnosticsMiddleware(app))
    assert client.get('/backend-api/conversation').status_code == 422
    row = next(e for e in events if e['event'] == 'http_rejected')
    assert row['reason'] == 'conversation_unclassified'
    assert row['error_location'].startswith('test_diagnostics.py:')
    assert row['user_id'] == 'user-a'
