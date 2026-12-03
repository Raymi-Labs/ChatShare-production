"""Real ASGI/router/Pool with synthetic Gate transport; never binds a socket."""
import httpx
from mirror.config import Settings
from mirror.upstream import Gate

from mirror import app
from tests.conftest import make_pool


class Upstream:
    def __init__(self, body=b'{}', content_type='application/json', status=200, headers=None):
        self.body, self.status = body, status
        self.pairs = [('content-type', content_type), *(headers or [])]
        self.closed = False
    def header(self, name):
        return next((v for k, v in self.pairs if k.lower() == name.lower()), '')
    async def stream(self):
        try:
            for i in range(0, len(self.body), 8192): yield self.body[i:i+8192]
        finally: self.closed = True
    async def close(self): self.closed = True


def setup(monkeypatch, **options):
    settings = Settings(upstream_origin='http://127.0.0.1:1', proxy=None,
        cookies={}, user_agent='Synthetic', originator='', public_origin='http://mirror.test', **options)
    pool = make_pool(settings)
    calls, replies = [], {}
    async def prime(self): pass
    async def access(self):
        calls.append(('refresh', self))
        return 'synthetic-only'
    async def opening(self, *, method, url, headers, body, learn):
        calls.append((url, self))
        path = httpx.URL(url).path
        answer = replies.get(path, Upstream())
        return answer() if callable(answer) else answer
    monkeypatch.setattr(Gate, 'prime', prime)
    monkeypatch.setattr(Gate, 'access_token', access)
    monkeypatch.setattr(Gate, 'open', opening)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app.create_app(pool)), base_url='http://mirror.test')
    return pool, client, calls, replies
