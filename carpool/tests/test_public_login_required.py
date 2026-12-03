"""B1: 公益站登录强制化 — 未登录路径全部拦截。"""
from __future__ import annotations

import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from carpool import clock
from tests.conftest import add_public_account as add_account

ORIGIN = 'https://public.test'
MIRROR = 'https://mirror.test'
COMMERCIAL = 'https://commercial.test'
SIGNIN_KEY = 'synthetic-signin-key-0123456789abcdef'


def _build(db, at, commercial_origin=COMMERCIAL, signin_key=SIGNIN_KEY):
    from carpool.public_web import build
    with clock.frozen(at):
        add_account(db, 'plus')
    return build(
        db,
        origin=ORIGIN,
        mirror_origin=MIRROR,
        entry_key='test-key',
        commercial_origin=commercial_origin,
        signin_key=signin_key,
    )


_NO_ACCOUNT = 999


def test_enter_account_no_cookie_html_redirects_to_auth_start(db, at):
    async def _run():
        app = _build(db, at)
        async with AsyncClient(transport=ASGITransport(app=app), base_url=ORIGIN) as client:
            response = await client.post(
                f'/enter/account/{_NO_ACCOUNT}',
                headers={'origin': ORIGIN, 'sec-fetch-mode': 'navigate'},
            )
            assert response.status_code == 303
            assert response.headers['location'] == '/auth/start'
    asyncio.run(_run())


def test_enter_account_no_cookie_api_returns_401_json(db, at):
    async def _run():
        app = _build(db, at)
        async with AsyncClient(transport=ASGITransport(app=app), base_url=ORIGIN) as client:
            response = await client.post(
                f'/enter/account/{_NO_ACCOUNT}',
                headers={'origin': ORIGIN, 'accept': 'application/json'},
            )
            assert response.status_code == 401
            assert response.json()['error'] == 'login_required'
    asyncio.run(_run())


def test_home_no_cookie_shows_login_cta(db, at):
    async def _run():
        app = _build(db, at)
        async with AsyncClient(transport=ASGITransport(app=app), base_url=ORIGIN) as client:
            response = await client.get('/')
            assert response.status_code == 200
            assert '/auth/start' in response.text
            assert 'data-authenticated-entry' not in response.text
    asyncio.run(_run())


def test_home_with_valid_signin_session_shows_entry_forms(db, at):
    async def _run():
        from carpool import clock as app_clock
        from carpool import public_signin
        app = _build(db, at)
        now = app_clock.now()
        async with AsyncClient(transport=ASGITransport(app=app), base_url=ORIGIN) as client:
            session = db.write_now(lambda c: public_signin.establish_on(
                c, 'state-token', 'test-subject', now + 3600, now - 30, now))
            assert session
            client.cookies.set(public_signin.COOKIE, session)
            response = await client.get('/')
            assert response.status_code == 200
            assert '登录即可使用' not in response.text
            assert 'href="/auth/start">登录后使用' not in response.text
    asyncio.run(_run())


@pytest.mark.parametrize('commercial,signin_key', [
    ('https://commercial.test', SIGNIN_KEY),
    ('', ''),
])
def test_enter_always_requires_login(db, at, commercial, signin_key):
    async def _run():
        from carpool.public_web import build
        with clock.frozen(at):
            add_account(db, 'plus')
        app = build(db, origin=ORIGIN, mirror_origin=MIRROR, entry_key='test-key',
                    commercial_origin=commercial, signin_key=signin_key)
        async with AsyncClient(transport=ASGITransport(app=app), base_url=ORIGIN) as client:
            html = await client.post(
                f'/enter/account/{_NO_ACCOUNT}',
                headers={'origin': ORIGIN, 'sec-fetch-mode': 'navigate'},
            )
            assert html.status_code == 303
            assert html.headers['location'] == '/auth/start'
            api = await client.post(
                f'/enter/account/{_NO_ACCOUNT}',
                headers={'origin': ORIGIN, 'accept': 'application/json'},
            )
            assert api.status_code == 401
            assert api.json()['error'] == 'login_required'
    asyncio.run(_run())


ORIGIN = 'https://public.test'
MIRROR = 'https://mirror.test'
COMMERCIAL = 'https://commercial.test'
SIGNIN_KEY = 'synthetic-signin-key-0123456789abcdef'


def _build(db, at, commercial_origin=COMMERCIAL, signin_key=SIGNIN_KEY):
    from carpool.public_web import build
    with clock.frozen(at):
        add_account(db, 'plus')
    return build(
        db,
        origin=ORIGIN,
        mirror_origin=MIRROR,
        entry_key='test-key',
        commercial_origin=commercial_origin,
        signin_key=signin_key,
    )


# 未登录时 token 检查发生在 account 查找之前，故用不存在的号码 999 也能触发
_NO_ACCOUNT = 999

