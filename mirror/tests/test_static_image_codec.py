"""Regression for admitted static icons incorrectly decoded as UTF-8 text."""
import pytest

from mirror.capabilities import Codec, response_plan
from tests.conftest import as_seat
from tests.final_harness import Upstream, setup


ICON_PATHS = [
    'images/ecosystem/apps/gmail/icon.png',
    'images/ecosystem/apps/google_drive/icon.png',
    'images/ecosystem/apps/google_calendar/icon.png',
    'images/ecosystem/apps/notion/icon_dark.png',
    'favicon.ico',
]


@pytest.mark.parametrize('path', ICON_PATHS)
@pytest.mark.parametrize('status', [200, 206])
async def test_static_icon_preserves_binary_body(monkeypatch, path, status):
    pool, client, calls, replies = setup(monkeypatch)
    body = b'\x89PNG\r\n\x1a\n\xff\x00' if path.endswith('.png') else b'\x00\x00\x01\x00\xff'
    mime = 'image/png' if path.endswith('.png') else 'image/x-icon'
    replies['/' + path] = Upstream(body, mime, status)
    try:
        response = await client.get('/' + path, headers=as_seat('A'))
        assert response.status_code == status
        assert response.content == body
        assert response.headers['content-type'] == mime
    finally:
        await client.aclose()
        await pool.aclose()


@pytest.mark.parametrize('path', ['backend-api/me', 'api/auth/session', 'backend-api/unlisted'])
def test_private_api_image_mime_keeps_json_screening(path):
    assert response_plan(path, 'GET', 200, 'image/png') is Codec.JSON


@pytest.mark.parametrize('mime', ['application/json', 'text/html', 'text/plain'])
def test_icon_text_responses_do_not_use_binary_passthrough(mime):
    assert response_plan(ICON_PATHS[0], 'GET', 200, mime) is not Codec.BYTES


@pytest.mark.parametrize('path,method,status,mime', [
    ('images/ecosystem/apps/gmail/private.png', 'GET', 200, 'image/png'),
    ('images/ecosystem/apps/notion/icon_dark_extra.png', 'GET', 200, 'image/png'),
    ('images/ecosystem/apps/notion/icon_dark.png', 'GET', 200, 'text/html'),
    ('images/ecosystem/apps/gmail/icon.png', 'POST', 200, 'image/png'),
    ('images/ecosystem/apps/gmail/icon.png', 'GET', 403, 'image/png'),
    ('images/ecosystem/apps/gmail/icon.png', 'GET', 200, 'application/octet-stream'),
])
def test_binary_contract_does_not_expand(path, method, status, mime):
    assert response_plan(path, method, status, mime) is not Codec.BYTES
