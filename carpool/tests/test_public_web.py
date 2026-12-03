"""公益站 web 层的 face 路由测试。

本模块测试 public_web.py 中针对 face 账号的两条路由：
  - GET  /accounts/{number}  : face 行不走控制面可见性判断
  - POST /enter/account/{number}: face 行不走控制面借号路径

faces-core 分支的 public_directory._account_on 还未合并，
这里用 unittest.mock.patch 注入 is_face=True 的行来隔离 web 层行为。
"""
from __future__ import annotations

from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import pytest
from carpool.public_web import build
from httpx import ASGITransport, AsyncClient

from carpool import clock
from carpool import public_benefit as pb
from tests.conftest import add_public_account

FACE_ACCOUNT = 'acc-face-1'
FACE_NUMBER = 9901
MIRROR = 'https://mirror.test'
ORIGIN = 'https://public.test'


def _face_row(account_id=FACE_ACCOUNT, tier='plus', number=FACE_NUMBER,
              real_seats=2, display_seats=2):
    return {
        'account_id': account_id,
        'tier': tier,
        'real_seats': real_seats,
        'display_seats': display_seats,
        'is_face': True,
    }


class FakeAlloc:
    """控制面替身——face 进入路径不会调用它，但 build() 需要 alloc 非 None。"""
    async def directory(self, site='public'):
        return {'site': site, 'categories': [], 'accounts': []}

    async def reserve(self, request_id, *, preferred='', reserve_before):
        return None

    async def release(self, lease_id):
        pass


def _app(db, alloc=None):
    return build(db, origin=ORIGIN, mirror_origin=MIRROR,
                 entry_key='synthetic', queue_enabled=False, alloc=alloc)


# ---------------------------------------------------------------------------
# GET /accounts/{number} — face 行可见
# ---------------------------------------------------------------------------

@pytest.mark.anyio
async def test_web_face_account_link_visible(db, at):
    """face 账号可见时，/accounts/{n} 应直接 303 到 /#account-N，不调用控制面。"""
    with clock.frozen(at):
        add_public_account(db, FACE_ACCOUNT)
        app = _app(db, alloc=FakeAlloc())

        face = _face_row()

        with patch('carpool.public_directory._account_on', return_value=face), \
             patch('carpool.public_directory.visible_on', return_value=True):
            async with AsyncClient(transport=ASGITransport(app=app),
                                   base_url=ORIGIN) as client:
                resp = await client.get(f'/accounts/{FACE_NUMBER}',
                                        follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers['location'] == f'/#account-{FACE_NUMBER}'


# ---------------------------------------------------------------------------
# GET /accounts/{number} — face 行不可见
# ---------------------------------------------------------------------------

@pytest.mark.anyio
async def test_web_face_account_link_unavailable(db, at):
    """face 账号不健康时，/accounts/{n} 应 303 到 /?m=unavailable#accounts，不调用控制面。"""
    with clock.frozen(at):
        add_public_account(db, FACE_ACCOUNT)
        app = _app(db, alloc=FakeAlloc())

        face = _face_row()

        with patch('carpool.public_directory._account_on', return_value=face), \
             patch('carpool.public_directory.visible_on', return_value=False):
            async with AsyncClient(transport=ASGITransport(app=app),
                                   base_url=ORIGIN) as client:
                resp = await client.get(f'/accounts/{FACE_NUMBER}',
                                        follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers['location'] == '/?m=unavailable#accounts'


# ---------------------------------------------------------------------------
# POST /enter/account/{number} — face 行直接走本地 acquire_on
# ---------------------------------------------------------------------------

@pytest.mark.anyio
async def test_web_face_enter_redirects_to_mirror(db, at):
    """face 账号进入时，POST /enter/account/{n} 应跳过借号路径，303 到 mirror/enter?t=…"""
    with clock.frozen(at):
        add_public_account(db, FACE_ACCOUNT)
        app = _app(db, alloc=FakeAlloc())

        face = _face_row()

        # acquire_on 调用真实的 directory.acquire_on（faces-core 版本），
        # 但 web-layer 的 acquire_on 还不认识 is_face，会走到
        # "账号不可用" 分支。所以直接 patch directory.acquire_on 返回一个
        # 真实写好的本地 lease，从而让 pb.issue_on 能工作。
        def _real_acquire(c, token, number, at_, account_limit):
            return pb.acquire_on(c, token, face['tier'], at_,
                                 account_id=face['account_id'],
                                 account_limit=account_limit,
                                 queue_enabled=False)

        with patch('carpool.public_directory._account_on', return_value=face), \
             patch('carpool.public_directory.visible_on', return_value=True), \
             patch('carpool.public_directory.acquire_on', side_effect=_real_acquire):
            async with AsyncClient(transport=ASGITransport(app=app),
                                   base_url=ORIGIN) as client:
                # 建立匿名 visitor token
                await client.post('/identity',
                                   headers={'origin': ORIGIN})
                resp = await client.post(f'/enter/account/{FACE_NUMBER}',
                                         headers={'origin': ORIGIN},
                                         follow_redirects=False)

    assert resp.status_code == 303
    loc = resp.headers['location']
    assert loc.startswith(f'{MIRROR}/enter?t=')
    # ticket 值非空
    ticket = parse_qs(urlsplit(loc).query).get('t', [''])[0]
    assert len(ticket) > 10
