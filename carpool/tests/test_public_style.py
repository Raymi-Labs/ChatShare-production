"""公益站 CSS token 验收：深林主题色、无 purple 旧色、WCAG AA 对比度。"""
from __future__ import annotations

import re

import pytest
from carpool.public_web import build
from httpx import ASGITransport, AsyncClient


def _relative_luminance(hex_color: str) -> float:
    hex_color = hex_color.lstrip('#')
    r, g, b = (int(hex_color[i:i+2], 16) / 255 for i in (0, 2, 4))

    def _lin(c: float) -> float:
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    return 0.2126 * _lin(r) + 0.7152 * _lin(g) + 0.0722 * _lin(b)


def _contrast(fg: str, bg: str) -> float:
    l1 = _relative_luminance(fg)
    l2 = _relative_luminance(bg)
    lighter, darker = max(l1, l2), min(l1, l2)
    return (lighter + 0.05) / (darker + 0.05)


@pytest.fixture
def app(db):
    return build(db, origin='https://public.test', mirror_origin='https://mirror.test',
                 entry_key='synthetic-key')


async def test_homepage_serves_cs_accent_token(app):
    """首页加载的 shenlin-tokens.css 必须包含 --cs-accent: #0F3D2E。"""
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url='https://public.test') as client:
        resp = await client.get('/')
        assert resp.status_code == 200

        links = re.findall(r'href="(/static/shenlin-tokens\.css[^"]*)"', resp.text)
        assert links, 'homepage does not link shenlin-tokens.css'

        css_resp = await client.get(links[0])
        assert css_resp.status_code == 200
        assert '--cs-accent' in css_resp.text
        assert '#0F3D2E' in css_resp.text


async def test_homepage_no_legacy_purple(app):
    """首页及其目录 CSS 不应包含旧 purple/indigo 渐变关键字。"""
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url='https://public.test') as client:
        resp = await client.get('/')
        assert resp.status_code == 200

        for bad in ('#6B4EFF', 'purple', 'indigo'):
            assert bad not in resp.text, f'homepage HTML contains legacy color keyword: {bad}'

        dir_links = re.findall(r'href="(/static/public-directory\.css[^"]*)"', resp.text)
        assert dir_links
        css_resp = await client.get(dir_links[0])
        assert css_resp.status_code == 200
        for bad in ('#6B4EFF', 'purple', 'indigo'):
            message = f'public-directory.css contains legacy color keyword: {bad}'
            assert bad not in css_resp.text, message


def test_body_text_contrast_wcag_aa():
    """正文色 #1A1917 在象牙底 #FAF9F6 上的对比度不低于 4.5:1（WCAG AA）。"""
    ratio = _contrast('#1A1917', '#FAF9F6')
    assert ratio >= 4.5, f'contrast {ratio:.2f} < 4.5 (WCAG AA)'
