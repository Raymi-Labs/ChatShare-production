"""Public bundles must not acquire synthetic Set-Cookie cache blockers."""
import pytest

from tests.conftest import as_seat
from tests.final_harness import Upstream, setup


@pytest.mark.parametrize('cookies', [[], [('set-cookie', '__Secure-next-auth.session-token=synthetic-secret; Path=/')]])
async def test_static_bundle_has_no_cookie_side_effects(monkeypatch, cookies):
    pool, client, calls, replies = setup(monkeypatch)
    path = '/cdn/assets/fixture.abcdef.css'
    replies[path] = Upstream(b'body{color:red}', 'text/css', headers=cookies)
    try:
        response = await client.get(path)
        assert response.status_code == 200
        assert response.content == b'body{color:red}'
        assert 'set-cookie' not in response.headers
        assert 'public' in response.headers['cache-control']
        assert all(gate is pool.public_gate for _, gate in calls)
    finally:
        await client.aclose()
        await pool.aclose()


async def test_private_response_still_clears_legacy_credentials(monkeypatch):
    pool, client, _, replies = setup(monkeypatch)
    replies['/backend-api/me'] = Upstream(b'{}')
    try:
        response = await client.get('/backend-api/me', headers=as_seat('A'))
        assert response.status_code == 200
        assert any('__Secure-next-auth.session-token=' in value and 'Max-Age=0' in value
                   for value in response.headers.get_list('set-cookie'))
    finally:
        await client.aclose()
        await pool.aclose()
