"""IR-05 HTTP regression: a history error tells the truth about its recovery time."""
from datetime import datetime, timezone
from email.utils import format_datetime
from types import SimpleNamespace
from uuid import uuid4
import time

import httpx
import pytest
from fastapi import FastAPI, Request

from gateway import history_reads, reverseProxy
from utils import configs
from utils.antiban import protection

CID = '11111111-2222-4333-8444-555555555555'
PATH = '/backend-api/conversations/' + CID


@pytest.fixture
def upstream(monkeypatch, db):
    state = SimpleNamespace(status=429, body='{"detail":"Too many history requests"}',
                            hint=None, calls=0, closes=0, mono=100., wall=float(int(time.time())),
                            token='ir05-' + str(uuid4()), owner='owner-' + str(uuid4()), outcomes={})
    clock = SimpleNamespace(monotonic=lambda: state.mono, time=lambda: state.wall)
    monkeypatch.setattr(history_reads, 'time', clock)
    monkeypatch.setattr(protection, 'time', clock)
    monkeypatch.setattr(configs, 'enable_antiban', True)

    class Response:
        def __init__(self, url):
            self.status_code, self.body = state.outcomes.get(url.split('history-upstream.invalid')[-1], (state.status, state.body))
            self.headers = {'content-type': 'application/json'}
            if state.hint is not None:
                self.headers['Retry-After'] = state.hint
        async def atext(self):
            return self.body

    class Client:
        async def close(self):
            state.closes += 1
        async def discard(self):
            state.closes += 1

    async def request(method, url, **kwargs):
        state.calls += 1
        return Response(url), Client()
    async def noop(*args, **kwargs):
        return None
    async def token(*args):
        return state.token

    monkeypatch.setattr(reverseProxy, '_request_with_retry', request)
    monkeypatch.setattr(reverseProxy, 'resolve_seed_token', lambda request: state.owner)
    monkeypatch.setattr(reverseProxy, 'enforce_tier', lambda *args: None)
    monkeypatch.setattr(reverseProxy, 'get_real_req_token', token)
    monkeypatch.setattr(reverseProxy, 'verify_token', noop)
    monkeypatch.setattr(reverseProxy, 'refresh_cached_frontend', noop)
    monkeypatch.setattr(reverseProxy, 'get_session_cookie', lambda *args: {})
    monkeypatch.setattr(reverseProxy, 'record_usage', lambda *args: None)
    monkeypatch.setattr(reverseProxy, 'pick_chatgpt_base_url', lambda: 'https://history-upstream.invalid')
    monkeypatch.setattr(reverseProxy, 'get_fp', lambda token: {})
    app = FastAPI()
    @app.get('/{path:path}')
    async def detail(request: Request, path: str):
        return await reverseProxy.chatgpt_reverse_proxy(request, path)

    async def get(path=PATH):
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                base_url='https://mirror.invalid', cookies={'token': state.owner}) as client:
            return await client.get(path)
    def advance(seconds):
        state.mono += seconds
        state.wall += seconds
    state.get, state.advance = get, advance
    return state


@pytest.mark.parametrize('hint', [None, 'nonsense', 'NaN', '0', '5'])
async def test_first_history_429_wait_covers_actual_protection_cooldown(upstream, hint):
    upstream.hint = hint
    response = await upstream.get()
    assert response.status_code == 429
    assert response.text == upstream.body
    wait = protection.remaining(upstream.token, protection.request_family(PATH, 'GET'))
    assert wait >= 30, 'fixture must exercise enabled real protection'
    assert response.headers.get('retry-after', '').isdigit(), 'first error needs normalized delay-seconds'
    assert int(response.headers['retry-after']) >= wait
    upstream.advance(int(response.headers['retry-after']) + 1)
    upstream.status = 200
    upstream.body = '{"conversation_id":"' + CID + '","conversation_origin":null}'
    recovered = await upstream.get()
    assert recovered.status_code == 200, 'advertised wait must not lead straight into another local cooldown'
    assert upstream.calls == upstream.closes == 2


@pytest.mark.parametrize('kind', ['http-date', 'long-seconds', 'oversized-body'])
async def test_first_error_normalization_preserves_long_wait_and_large_error_body(upstream, kind):
    expected = 86400 if kind == 'long-seconds' else 60
    upstream.hint = str(expected)
    if kind == 'http-date':
        upstream.hint = format_datetime(datetime.fromtimestamp(upstream.wall + expected, timezone.utc), usegmt=True)
    if kind == 'oversized-body':
        upstream.hint = None
        upstream.body = '{"detail":"' + 'x' * 20000 + '"}'
        expected = 30
    response = await upstream.get()
    assert response.status_code == 429 and response.text == upstream.body
    assert response.headers.get('retry-after', '').isdigit(), 'normalization also applies when error is too large to cache'
    assert int(response.headers['retry-after']) >= expected
    assert upstream.calls == upstream.closes == 1


async def test_cached_history_error_keeps_real_cooldown_and_same_body(upstream):
    first = await upstream.get()
    upstream.advance(6)
    second = await upstream.get('/backend-alt/conversations/' + CID)
    assert first.status_code == second.status_code == 429
    assert second.text == upstream.body
    assert int(second.headers['retry-after']) >= protection.remaining(upstream.token, protection.request_family(PATH, 'GET'))
    assert upstream.calls == 1


@pytest.mark.parametrize('status', [401, 403, 404])
async def test_auth_and_ownership_errors_are_not_changed_into_recovery_wait(upstream, status):
    upstream.status = status
    response = await upstream.get()
    assert response.status_code == status
    assert response.text == upstream.body
    assert 'retry-after' not in response.headers


async def test_plural_rate_limit_keeps_singular_fallback_available(upstream):
    singular = '/backend-api/conversation/' + CID
    payload = '{"conversation_id":"' + CID + '","conversation_origin":null,"mapping":{}}'
    upstream.outcomes[singular] = (200, payload)
    plural = await upstream.get()
    assert plural.status_code == 429
    fallback = await upstream.get(singular)
    assert fallback.status_code == 200, 'plural-only 429 must not poison the working legacy detail endpoint'
    assert fallback.text == payload
    assert upstream.calls == 2
    again = await upstream.get('/backend-alt/conversations/' + CID)
    assert again.status_code == 429 and again.text == plural.text
    assert upstream.calls == 2, 'plural alias still shares its own cooldown'


@pytest.mark.parametrize('changed', ['owner', 'account', 'generation'])
async def test_rate_limit_scope_remains_private(changed):
    args = dict(owner=str(uuid4()), account=str(uuid4()), generation=1,
                base='https://history-upstream.invalid',path=PATH,query=())
    key = history_reads.read_key('GET', **args)
    async def limited():
        return history_reads.Result(429, 'limited', {'retry-after':'30'})
    await history_reads.read(key, limited)
    args[changed] = 2 if changed == 'generation' else str(uuid4())
    calls=[]
    async def available():
        calls.append(1)
        return history_reads.Result(200, '{}', {})
    result, _ = await history_reads.read(history_reads.read_key('GET', **args), available)
    assert result.status == 200 and calls == [1]
