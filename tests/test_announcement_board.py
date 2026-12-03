"""Public community asset and lightweight board rendering contract."""
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient
from gateway import website_assets


def test_qr_asset_is_versioned_cacheable_and_exact_source():
    app = FastAPI()
    app.add_api_route('/website-assets/community-{version}.png', website_assets.community_qr)
    client = TestClient(app)
    url = website_assets.templates.env.globals['community_qr_url']
    response = client.get(url)
    assert response.status_code == 200
    assert response.headers['content-type'] == 'image/png'
    assert 'immutable' in response.headers['cache-control']
    source = Path(__file__).resolve().parents[1] / 'templates/community-qq.png'
    assert response.content == source.read_bytes()
    assert client.get('/website-assets/community-old.png').status_code == 404


def test_help_has_group_number_image_and_download(monkeypatch):
    from app import templates
    monkeypatch.setattr(templates.env.loader, 'searchpath', [str(Path(__file__).resolve().parents[1] / 'templates')])
    templates.env.cache.clear()
    template = templates.env.get_template('help.html')
    page = template.render(request={}, support={}, email='')
    assert '1126584370' in page
    assert 'id="community"' in page
    assert website_assets.templates.env.globals['community_qr_url'] in page
    assert 'download="ChatShare-QQ群.png"' in page
    assert '客服就在群里' in page
    assert '客服尚未配置' not in page
    assert 'support-contact' not in page


def test_announcement_list_is_a_safe_login_return_target():
    from gateway.user import _safe_return_target
    assert _safe_return_target('/announcements') == '/announcements'
    assert not _safe_return_target('//evil.test/announcements')


def test_help_does_not_depend_on_legacy_support_configuration(monkeypatch):
    from fastapi import Request
    from gateway import saas
    monkeypatch.setattr(saas.communications, 'support', lambda: (_ for _ in ()).throw(AssertionError('Legacy config must not be read')))
    monkeypatch.setattr(saas, '_render_with_csrf', lambda request, template, context: context)
    import asyncio
    assert asyncio.run(saas.help_page(Request({'type': 'http', 'method': 'GET', 'path': '/help', 'scheme': 'http', 'headers': [], 'server': ('test', 80)}))) == {'nav_active': 'help', 'public_guest': True}
