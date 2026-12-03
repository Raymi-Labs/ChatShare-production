"""Explicit upstream session errors must not poison durable credentials."""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from curl_cffi.requests.headers import Headers
from mirror.cookie_checkpoint import CheckpointJar
from mirror.upstream import Gate, Upstream
from mirror.config import Settings

COOKIE = '__Secure-next-auth.session-token'


def response(error=True, deletion=False):
    data = {'accessToken': 'apparently-usable', 'user': {'id': 'fixture'}}
    if error:
        data['error'] = 'RefreshAccessTokenError'
    headers = Headers([('set-cookie', COOKIE + ('=; Path=/; Max-Age=0' if deletion else '=poisoned; Path=/')),
                       ('set-cookie', 'cf_clearance=updated; Path=/')])
    async def chunks():
        raw = json.dumps(data).encode()
        yield raw[:10]
        yield raw[10:]
    return SimpleNamespace(aiter_content=chunks, status_code=200, headers=headers, json=lambda: data,
                           acontent=AsyncMock(return_value=json.dumps(data).encode()),
                           aclose=AsyncMock())


@pytest.mark.parametrize('proxied', [False, 'read', 'bounded'])
@pytest.mark.parametrize('error,deletion', [(True, False), (True, True), (False, False)])
async def test_session_error_never_commits_positive_cookie_or_usable_token(tmp_path, proxied, error, deletion):
    origin = 'https://chatgpt.com'
    jar = CheckpointJar({COOKIE: 'verified'}, origin, tmp_path, 'fixture', 1, 1)
    reply = response(error, deletion)
    gate = None
    try:
        if proxied:
            upstream = Upstream(reply, jar, origin=origin + '/api/auth/session')
            assert jar.get(COOKIE) == 'verified', 'session must be read before cookie adoption'
            from mirror.app import _read_bounded
            body = await _read_bounded(upstream) if proxied == 'bounded' else await upstream.read()
            assert json.loads(body)['accessToken'] == 'apparently-usable'
        else:
            gate = Gate(Settings(cookies={}, upstream_origin=origin, proxy=None, user_agent="fixture", originator=""))
            gate.jar = jar
            gate._session.get = AsyncMock(return_value=reply)
            assert await gate.access_token() == ('' if error else 'apparently-usable')
        expected = '' if deletion else ('verified' if error else 'poisoned')
        assert jar.get(COOKIE) == expected
        assert jar.get('cf_clearance') == 'updated'
    finally:
        if gate:
            await gate.aclose()
        jar.close()
    restarted = CheckpointJar({COOKIE: 'capture'}, origin, tmp_path, 'fixture', 1, 1)
    try:
        assert restarted.get(COOKIE) == expected
    finally:
        restarted.close()


@pytest.mark.parametrize('failure', ['oversized', 'interrupted'])
async def test_session_stream_never_adopts_incomplete_or_oversized_rotation(tmp_path, failure):
    jar = CheckpointJar({COOKIE: 'verified'}, 'https://chatgpt.com', tmp_path, 'fixture', 1, 1)
    reply = response(error=False)
    async def chunks():
        yield b'{"padding":"' + b'x' * (1024 * 1024)
        if failure == 'interrupted':
            raise OSError('fixture interruption')
        yield b'"}'
    reply.aiter_content = chunks
    upstream = Upstream(reply, jar, origin='https://chatgpt.com/api/auth/session')
    try:
        from mirror.app import _read_bounded
        if failure == 'interrupted':
            with pytest.raises(OSError):
                await _read_bounded(upstream)
        else:
            assert len(await _read_bounded(upstream)) > 1024 * 1024
        assert jar.get(COOKIE) == 'verified'
        assert not jar.get('cf_clearance')
        reply.aclose.assert_awaited_once()
    finally:
        jar.close()


@pytest.mark.parametrize('document', [b'not-json', b'[]', b'null'])
async def test_session_rotation_requires_object_document(tmp_path, document):
    jar = CheckpointJar({COOKIE: 'verified'}, 'https://chatgpt.com', tmp_path, 'fixture', 1, 1)
    reply = response(error=False)
    reply.acontent = AsyncMock(return_value=document)
    try:
        upstream = Upstream(reply, jar, origin='https://chatgpt.com/api/auth/session')
        assert await upstream.read() == document
        assert jar.get(COOKIE) == 'verified'
    finally:
        jar.close()
