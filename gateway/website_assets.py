"""Public website theme: cache bytes by content version, never private pages."""
import hashlib
from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import Response

from app import app, templates
from gateway.public_encoding import public_response

_THEME = (Path(__file__).resolve().parents[1] / 'templates' / '_theme.css').read_bytes()
_THEME_VERSION = hashlib.sha256(_THEME).hexdigest()[:16]
THEME_URL = f'/website-assets/theme-{_THEME_VERSION}.css'
templates.env.globals['website_theme_url'] = THEME_URL


@app.get('/website-assets/theme-{version}.css')
def website_theme(version: str, request: Request):
    if version != _THEME_VERSION:
        raise HTTPException(404, 'Asset version not found')
    return public_response(_THEME, {
        'content-type': 'text/css; charset=utf-8',
        'Cache-Control': 'public, max-age=31536000, immutable',
        'X-Content-Type-Options': 'nosniff',
    }, request.headers.get('accept-encoding', ''))

_NAVIGATION = b'\n'.join((Path(__file__).resolve().parents[1] / 'templates' / name).read_bytes()
                         for name in ('diagnostics.js', 'chat_preparation.js', 'announcement_badge.js', 'feature_quotas.js', 'community_join.js', 'website_navigation.js'))
# Include the release identity: a retained document must not combine old/new page code.
_BUILD = (Path(__file__).resolve().parents[1] / 'version.txt').read_bytes()
NAVIGATION_VERSION = hashlib.sha256(_NAVIGATION + _BUILD).hexdigest()[:16]
NAVIGATION_URL = f'/website-assets/navigation-{NAVIGATION_VERSION}.js'
templates.env.globals['website_navigation_url'] = NAVIGATION_URL


@app.get('/website-assets/navigation-{version}.js')
def website_navigation(version: str, request: Request):
    if version != NAVIGATION_VERSION:
        raise HTTPException(404, 'Asset version not found')
    return public_response(_NAVIGATION, {
        'content-type': 'application/javascript; charset=utf-8',
        'Cache-Control': 'public, max-age=31536000, immutable',
        'X-Content-Type-Options': 'nosniff',
    }, request.headers.get('accept-encoding', ''))


# User-supplied public QQ group card; content hash permits safe browser caching.
_COMMUNITY_QR = (Path(__file__).resolve().parents[1] / 'templates' / 'community-qq.png').read_bytes()
_COMMUNITY_VERSION = hashlib.sha256(_COMMUNITY_QR).hexdigest()[:16]
templates.env.globals['community_qr_url'] = f'/website-assets/community-{_COMMUNITY_VERSION}.png'
from utils.community import GROUP_NUMBER, JOIN_URL
templates.env.globals.update(community_group_number=GROUP_NUMBER, community_join_url=JOIN_URL)


@app.get('/website-assets/community-{version}.png')
def community_qr(version: str):
    if version != _COMMUNITY_VERSION:
        raise HTTPException(404, 'Asset version not found')
    return Response(_COMMUNITY_QR, media_type='image/png', headers={
        'Cache-Control': 'public, max-age=31536000, immutable',
        'X-Content-Type-Options': 'nosniff',
    })


# Cropped first-party test screenshot: research progress only, no account/sidebar.
_RESEARCH_IMAGE = (Path(__file__).resolve().parents[1] / 'templates' / 'research-progress.webp').read_bytes()
_RESEARCH_VERSION = hashlib.sha256(_RESEARCH_IMAGE).hexdigest()[:16]
templates.env.globals['research_progress_image_url'] = f'/website-assets/research-{_RESEARCH_VERSION}.webp'


@app.get('/website-assets/research-{version}.webp')
def research_progress_image(version: str):
    if version != _RESEARCH_VERSION:
        raise HTTPException(404, 'Asset version not found')
    return Response(_RESEARCH_IMAGE, media_type='image/webp', headers={
        'Cache-Control': 'public, max-age=31536000, immutable',
        'X-Content-Type-Options': 'nosniff',
    })
