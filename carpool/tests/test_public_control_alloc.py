"""公益借用商业盈余席位（账本合并 · M2）。

这三条是合并后才会出现的路径：

1. 目录里出现一个本地"不可服务"、但控制面说可以借的商业号；
2. 进入它时，本地租约用的是控制面给的租约号——释放时两边一次对上；
3. 控制面说没有位置时，不建本地租约，也不偷偷从本地池里捞一个。
"""
from __future__ import annotations

import re
from urllib.parse import parse_qs, urlsplit

import pytest
from carpool.control_alloc import AllocUnavailable
from carpool.public_web import build
from httpx import ASGITransport, AsyncClient

from carpool import clock
from carpool import public_benefit as pb
from carpool import public_directory as directory
from tests.conftest import add_public_account as add_account

COMMERCIAL = 'plus-commercial'


def directory_view(accounts, categories=None):
    """The control's ``GET /internal/alloc/directory?site=public`` body."""
    return {'site': 'public', 'categories': categories or [],
            'accounts': accounts}


def account(account_id, *, tier='plus', category='plus:5', capacity=5,
            commercial_occupied=0, public_occupied=0, free=None, can_enter=False):
    return {'account_id': account_id, 'tier': tier, 'category': category,
            'capacity': capacity, 'commercial_occupied': commercial_occupied,
            'public_occupied': public_occupied,
            'free': capacity - commercial_occupied - public_occupied
            if free is None else free,
            'can_enter': can_enter}


def category(*, name='plus:5', seat_count=5, capacity=25,
             commercial_occupied=0, public_occupied=0, reserve=0, quota=None):
    return {'category': name, 'seat_count': seat_count, 'capacity': capacity,
            'commercial_occupied': commercial_occupied,
            'public_occupied': public_occupied, 'reserve': reserve,
            'quota': capacity - commercial_occupied - reserve
            if quota is None else quota,
            'available': (capacity - commercial_occupied - reserve
                          if quota is None else quota) - public_occupied}


class FakeAlloc:
    """控制面的替身：只实现公益站用到的那几个方法。"""

    def __init__(self, directory=None, grant=None, credential_policy='shared_5',
                 directory_error=None):
        self.directory_view = directory
        self.directory_error = directory_error
        self.grant = grant
        self.credential_policy = credential_policy
        self.reserved = []
        self.released = []
        self.requested_credentials = []

    async def directory(self, site='public'):
        if self.directory_error is not None:
            raise self.directory_error
        return self.directory_view or directory_view([])

    async def reserve(self, request_id, *, preferred='', reserve_before):
        self.reserved.append((request_id, preferred))
        if self.grant is None:
            return None
        return {'lease_id': 'public-' + request_id, 'account_id': self.grant['account_id'],
                'tier': self.grant['tier'], 'seat': 'p-' + request_id,
                'expires_at': self.grant.get('expires_at', clock.now()+1800)}

    async def release(self, lease_id):
        self.released.append(lease_id)

    async def credentials(self, account_id):
        self.requested_credentials.append(account_id)
        if self.credential_policy is None:
            return None
        return {'account_id': account_id, 'tier': 'plus', 'plan': 'plus',
                'session_token_v2': 'synthetic', 'jar': {}, 'version': 1,
                'pool_policy': self.credential_policy}


COMMERCIAL_SITE = 'https://commercial.test'
SIGNIN_KEY = 'synthetic-signin-key-0123456789abcdef'


def _app(db, alloc, commercial_origin='', signin_key=''):
    return build(db, origin='https://public.test', mirror_origin='https://mirror.test',
                 entry_key='synthetic', queue_enabled=False, alloc=alloc,
                 commercial_origin=commercial_origin, signin_key=signin_key)


async def _signed_in(client):
    await client.post('/identity', headers={'origin': 'https://public.test'})


async def borrow_in_test(db, client):
    await client.get('/')
    await _signed_in(client)
    number = db.read_now(lambda c:c.execute(
        'SELECT number FROM pb_account_names WHERE account_id=?',(COMMERCIAL,)).fetchone()[0])
    return await client.post(f'/enter/account/{number}', headers={'origin':'https://public.test'})


@pytest.mark.anyio
async def test_shared_deadline_caps_quota_and_stops_tasks(db, at):
    from carpool import public_borrow, public_quota, public_signin
    with clock.frozen(at):
        add_account(db, COMMERCIAL, purpose='off', status='paused', profile=False, credentials=False)
        alloc = FakeAlloc(directory={**directory_view([account(COMMERCIAL, can_enter=True)]), 'lease_max_seconds':1800},
                          grant={'account_id':COMMERCIAL,'tier':'plus','expires_at':at+1800})
        app = build(db, origin='https://public.test', mirror_origin='https://mirror.test',
                    entry_key='synthetic', queue_enabled=False, alloc=alloc, quota_epoch=at-60,
                    commercial_origin='https://commercial.test',signin_key=SIGNIN_KEY)
        async with AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as client:
            client.cookies.set(public_signin.COOKIE,db.write_now(lambda c:public_signin.establish_on(
                c,'state','test-subject',at+120,at-30,at)))
            home = await client.get('/')
            assert '本次最多 30 分钟' in home.text
            number = db.read_now(lambda c:c.execute(
                'SELECT number FROM pb_account_names WHERE account_id=?',(COMMERCIAL,)).fetchone()[0])
            entered = await client.post(f'/enter/account/{number}', headers={'origin':'https://public.test'})
            ticket, = parse_qs(urlsplit(entered.headers['location']).query)['t']
            lease_id = 'public-'+entered.headers['x-request-id']
            clock.advance(10)
            headers={'x-carpool-key':'synthetic'}
            resp = await client.post('/internal/entry/consume', json={'ticket':ticket}, headers=headers)
            assert resp.status_code == 200
            grant = resp.json()
            binding = {**{k: grant[k] for k in ('account_id','seat','binding_id')},'grant_id':ticket}
            assert db.read_now(lambda c:c.execute('SELECT deadline FROM pb_quota_leases').fetchone()[0]) == at+1800
            task = await client.post('/internal/tasks/start', json={**binding,'kind':'chat','task_id':'task'}, headers=headers)
            assert task.status_code == 200
            clock.advance(1790)
            assert (await client.post('/internal/entry/validate',json=binding,headers=headers)).status_code == 403
            control = await client.get('/internal/tasks/control',params={'lease_id':lease_id,'task_id':'task'},headers=headers)
            assert control.json() == {'interrupted':True,'task':{}}
            db.write_now(lambda c:public_quota.expire_borrowed_on(c,clock.now()))
            assert db.read_now(lambda c:c.execute('SELECT state FROM pb_tasks').fetchone()[0]) == 'cancelled'
            await public_borrow.return_due(db,alloc)
            assert alloc.released == [lease_id]


@pytest.mark.anyio
@pytest.mark.parametrize('reason', ['idle','quota_expired','entry_failed','admin_maintenance'])
async def test_every_local_release_is_durable_and_failed_return_retries(db, at, reason):
    from carpool import public_borrow
    class TemporaryFailure(FakeAlloc):
        async def release(self, lease_id):
            await super().release(lease_id)
            if len(self.released)==1:
                raise AllocUnavailable('synthetic failure')
    with clock.frozen(at):
        add_account(db, COMMERCIAL, purpose='off', status='paused', profile=False, credentials=False)
        alloc = TemporaryFailure(directory=directory_view([account(COMMERCIAL, can_enter=True)]),
                                 grant={'account_id':COMMERCIAL,'tier':'plus'})
        async with AsyncClient(transport=ASGITransport(app=_app(db,alloc)), base_url='https://public.test') as client:
            entered = await borrow_in_test(db,client)
        lease_id = 'public-'+entered.headers['x-request-id']
        db.write_now(lambda c:c.execute('UPDATE pb_leases SET released_at=?,release_reason=? WHERE lease_id=?',
                                        (at,reason,lease_id)))
        await public_borrow.return_due(db,alloc)
        assert alloc.released == [lease_id]
        assert db.read_now(lambda c:c.execute('SELECT due_at FROM pb_borrow_returns').fetchone()[0])==at+15
        await public_borrow.return_due(db,alloc)
        assert alloc.released == [lease_id]
        clock.advance(15)
        await public_borrow.return_due(db,alloc)
        assert alloc.released == [lease_id,lease_id]
        assert not db.read_now(lambda c:c.execute('SELECT 1 FROM pb_borrow_returns').fetchone())


@pytest.mark.anyio
async def test_ambiguous_reserve_keeps_return_intent_until_confirm_window_closes(db, at):
    from carpool import public_borrow
    class LostResponse(FakeAlloc):
        async def reserve(self, request_id, *, preferred='', reserve_before):
            self.reserved.append((request_id,reserve_before))
            raise AllocUnavailable('response lost')
    with clock.frozen(at):
        add_account(db, COMMERCIAL, purpose='off', status='paused', profile=False, credentials=False)
        alloc = LostResponse(directory=directory_view([account(COMMERCIAL, can_enter=True)]))
        async with AsyncClient(transport=ASGITransport(app=_app(db,alloc)), base_url='https://public.test') as client:
            entered = await borrow_in_test(db,client)
        assert 'm=full' in entered.headers['location']
        request_id = entered.headers['x-request-id']
        assert alloc.reserved == [(request_id,at+15)]
        await public_borrow.return_due(db,alloc)
        assert alloc.released == []
        clock.advance(15)
        await public_borrow.return_due(db,alloc)
        assert alloc.released == ['public-'+request_id]
        assert not db.read_now(lambda c:c.execute('SELECT 1 FROM pb_leases').fetchone())


@pytest.mark.anyio
async def test_expired_borrow_reply_cannot_attach_and_return_worker_is_unblocked(db, at):
    from carpool import public_borrow
    class LateResponse(FakeAlloc):
        async def reserve(self, request_id, **kwargs):
            result = await super().reserve(request_id, **kwargs)
            clock.advance(public_borrow.RESERVE_WINDOW)
            # The first return failed and moved its retry into the future.
            # That must never extend the original attachment window.
            await public_borrow.return_due(db,self)
            return result
        async def release(self, lease_id):
            await super().release(lease_id)
            if len(self.released)==1:
                raise AllocUnavailable('first return failed')
    with clock.frozen(at):
        add_account(db, COMMERCIAL, purpose='off', status='paused', profile=False, credentials=False)
        alloc = LateResponse(directory=directory_view([account(COMMERCIAL, can_enter=True)]),
                             grant={'account_id':COMMERCIAL,'tier':'plus'})
        async with AsyncClient(transport=ASGITransport(app=_app(db,alloc)), base_url='https://public.test') as client:
            entered = await borrow_in_test(db,client)
        assert 'm=full' in entered.headers['location']
        assert not db.read_now(lambda c:c.execute('SELECT 1 FROM pb_leases').fetchone())
        clock.advance(public_borrow.RETURN_INTERVAL)
        await public_borrow.return_due(db,alloc)
        assert alloc.released == ['public-'+entered.headers['x-request-id']]*2


@pytest.mark.anyio
async def test_reconcile_legacy_updates_live_hold_and_closes_missing_hold(db, at):
    from carpool import public_borrow
    class Legacy(FakeAlloc):
        async def public_deadline(self, lease_id, account_id):
            assert account_id == COMMERCIAL
            return at+600 if lease_id == self.live else None
    with clock.frozen(at):
        add_account(db, COMMERCIAL, purpose='off', status='paused', profile=False, credentials=False)
        alloc = Legacy(directory=directory_view([account(COMMERCIAL, can_enter=True)]),
                       grant={'account_id':COMMERCIAL,'tier':'plus'})
        for label in ('live','missing'):
            async with AsyncClient(transport=ASGITransport(app=_app(db,alloc)),base_url='https://public.test') as client:
                entered = await borrow_in_test(db,client)
            setattr(alloc,label,'public-'+entered.headers['x-request-id'])
        db.write_now(lambda c:c.execute('UPDATE pb_leases SET shared_expires_at=NULL'))
        await public_borrow.reconcile_legacy(db,alloc)
        facts = db.read_now(lambda c:{r[0]:tuple(r[1:]) for r in c.execute(
            'SELECT lease_id,shared_expires_at,released_at,release_reason FROM pb_leases')})
        assert facts[alloc.live] == (at+600,None,'')
        assert facts[alloc.missing] == (at,at,'shared_expired')


@pytest.mark.anyio
@pytest.mark.parametrize('occupied', [0, 2, 6])
async def test_six_seat_authority_renders_one_account_with_six_real_rows(db, at, occupied):
    with clock.frozen(at):
        add_account(db, COMMERCIAL, purpose='off', status='paused', profile=False,
                    credentials=False)
        alloc = FakeAlloc(directory=directory_view(
            [account(COMMERCIAL, category='plus:6', capacity=6,
                     can_enter=occupied < 6, public_occupied=occupied)],
            [category(name='plus:6', seat_count=6, capacity=6,
                      public_occupied=occupied, quota=6)]))
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            home = await client.get('/')
            capacity = await client.get('/capacity')
    assert home.status_code == 200
    assert capacity.json()['plus'] == {'total': 6, 'free': 6 - occupied}
    assert home.text.count('class="account-row"') == 1
    seat_list = re.search(r'<ol class="account-seat-list"[^>]*>(.*?)</ol>',
                          home.text, re.S).group(1)
    assert seat_list.count('<li>') == 6
    assert seat_list.count('已占用') == occupied
    assert seat_list.count('空闲') == 6 - occupied


@pytest.mark.anyio
async def test_borrowed_account_appears_in_the_directory(db, at):
    with clock.frozen(at):
        add_account(db, 'plus-local')
        # 商业号在本地是"不可服务"的：purpose=off、status=paused。
        add_account(db, COMMERCIAL, purpose='off', status='paused', profile=False,
                    credentials=False)
        alloc = FakeAlloc(directory=directory_view(
            [account(COMMERCIAL, can_enter=True, public_occupied=1)],
            [category(public_occupied=1, quota=4)]))
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            home = await client.get('/')
            assert home.status_code == 200
            number = db.read_now(lambda c: c.execute(
                'SELECT number FROM pb_account_names WHERE account_id=?',
                (COMMERCIAL,)).fetchone())[0]
            assert f'/enter/account/{number}' in home.text
            # The name link in the row must agree with the directory.
            link = await client.get(f'/accounts/{number}')
            assert link.headers['location'] == f'/#account-{number}'


@pytest.mark.anyio
async def test_entering_a_borrowed_account_uses_the_control_lease(db, at):
    with clock.frozen(at):
        add_account(db, COMMERCIAL, purpose='off', status='paused', profile=False,
                    credentials=False)
        grant = {'lease_id': 'public-abc123', 'account_id': COMMERCIAL, 'tier': 'plus'}
        alloc = FakeAlloc(directory=directory_view(
            [account(COMMERCIAL, can_enter=True)],
            [category(public_occupied=0, quota=4)]), grant=grant)
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            await client.get('/')  # 目录先给借来的号分配序号
            await _signed_in(client)
            number = db.read_now(lambda c: c.execute(
                'SELECT number FROM pb_account_names WHERE account_id=?',
                (COMMERCIAL,)).fetchone())[0]
            entered = await client.post(f'/enter/account/{number}',
                                        headers={'origin': 'https://public.test'})
            assert entered.status_code == 303
            assert alloc.reserved and alloc.reserved[0][1] == COMMERCIAL
            assert alloc.reserved[0][0] == entered.headers['x-request-id']
            ticket = parse_qs(urlsplit(entered.headers['location']).query)['t'][0]
            grant_resp = await client.post('/internal/entry/consume', json={'ticket': ticket},
                                           headers={'x-carpool-key': 'synthetic'})
            assert grant_resp.status_code == 200
            assert grant_resp.json()['account_id'] == COMMERCIAL
            lease_id = db.read_now(lambda c: c.execute(
                'SELECT lease_id FROM pb_leases WHERE account_id=? AND released_at IS NULL',
                (COMMERCIAL,)).fetchone())[0]
            assert lease_id == 'public-' + entered.headers['x-request-id']
            reopened = await client.post(f'/enter/account/{number}', headers={'origin': 'https://public.test'})
            assert parse_qs(urlsplit(reopened.headers['location']).query).get('t')
            assert len(alloc.reserved) == 1


@pytest.mark.anyio
async def test_sold_out_at_the_control_plane_creates_no_local_lease(db, at):
    with clock.frozen(at):
        add_account(db, COMMERCIAL, purpose='off', status='paused', profile=False,
                    credentials=False)
        alloc = FakeAlloc(directory=directory_view(
            [account(COMMERCIAL, can_enter=False, public_occupied=1,
                     commercial_occupied=4)],
            [category(public_occupied=1, quota=1)]), grant=None)
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            await client.get('/')  # 目录先给借来的号分配序号
            await _signed_in(client)
            number = db.read_now(lambda c: c.execute(
                'SELECT number FROM pb_account_names WHERE account_id=?',
                (COMMERCIAL,)).fetchone())[0]
            entered = await client.post(f'/enter/account/{number}',
                                        headers={'origin': 'https://public.test'})
            assert entered.status_code == 303
            assert 'm=full' in entered.headers['location']
            assert db.read_now(lambda c: c.execute(
                'SELECT COUNT(*) FROM pb_leases WHERE account_id=? AND released_at IS NULL',
                (COMMERCIAL,)).fetchone()[0]) == 0


@pytest.mark.anyio
async def test_credentials_are_proxied_for_a_borrowed_account(db, at):
    with clock.frozen(at):
        add_account(db, COMMERCIAL, purpose='off', status='paused', profile=False,
                    credentials=False)
        alloc = FakeAlloc()
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            response = await client.post('/internal/account/credentials',
                                         json={'account_id': COMMERCIAL},
                                         headers={'x-carpool-key': 'synthetic'})
            assert response.status_code == 200
            assert response.json()['account_id'] == COMMERCIAL
            assert alloc.requested_credentials == [COMMERCIAL]


@pytest.mark.anyio
async def test_credentials_come_from_control_even_for_a_local_account(db, at):
    """控制面给出的 `pool_policy` 决定历史是否共享，本地包没有这个字段。

    本地包按 legacy 处理 = 把商业乘客的对话开放给免费用户。所以只要控制面
    在，凭据就由它答——即使这个号本地也有。
    """
    with clock.frozen(at):
        add_account(db, 'plus-local')
        alloc = FakeAlloc(credential_policy='shared_5')
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            response = await client.post('/internal/account/credentials',
                                         json={'account_id': 'plus-local'},
                                         headers={'x-carpool-key': 'synthetic'})
            assert response.status_code == 200
            assert response.json()['pool_policy'] == 'shared_5'
            assert alloc.requested_credentials == ['plus-local']


@pytest.mark.anyio
async def test_local_fallback_is_marked_legacy(db, at):
    """控制面不认识这个号时回落到本地，并显式标成公益的 legacy 口径。"""
    with clock.frozen(at):
        add_account(db, 'plus-local')
        alloc = FakeAlloc(credential_policy=None)
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            response = await client.post('/internal/account/credentials',
                                         json={'account_id': 'plus-local'},
                                         headers={'x-carpool-key': 'synthetic'})
            assert response.status_code == 200
            assert response.json()['pool_policy'] == 'legacy'


@pytest.mark.anyio
async def test_a_borrowed_accounts_local_tier_is_aligned_to_the_authority(db, at):
    """本地表里的档位是历史导入的；控制面是库存权威。

    实测 2026-11-21：一个 Pro 号在公益本地被记成 free，目录显示 Pro、租约行却是
    free，额度与容量报表各说各话。
    """
    with clock.frozen(at):
        add_account(db, COMMERCIAL, tier='free', purpose='off', status='paused',
                    profile=False, credentials=False)
        alloc = FakeAlloc(directory=directory_view(
            [account(COMMERCIAL, tier='pro', category='pro:5', can_enter=True)],
            [category(name='pro:5', public_occupied=0, quota=4)]))
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            assert (await client.get('/')).status_code == 200
        assert db.read_now(lambda c: c.execute(
            'SELECT tier FROM accounts WHERE account_id=?', (COMMERCIAL,)).fetchone()[0]) == 'pro'


@pytest.mark.anyio
async def test_directory_seat_numbers_come_from_the_control_view(db, at):
    """The page must show the allocator's occupied/capacity, not 5 - local leases."""
    with clock.frozen(at):
        add_account(db, 'plus-local', at=at)  # fresh health via the fixture
        alloc = FakeAlloc(directory=directory_view(
            [account('plus-local', can_enter=True, public_occupied=4)],
            [category(public_occupied=4, quota=5)]))
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            home = await client.get('/')
            assert '4 / 5' in home.text
            assert '0 / 5' not in home.text
            assert '可进入' in home.text


@pytest.mark.anyio
async def test_reserve_waterline_shows_no_borrowable_seat(db, at):
    """At the category reserve the control plane lists nothing; the site must not
    resurrect the account from local arithmetic."""
    with clock.frozen(at):
        add_account(db, 'plus-local', at=at)
        alloc = FakeAlloc(directory=directory_view([]))
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            home = await client.get('/')
            assert '风清扬' not in home.text
            assert '/enter/account/' not in home.text
            assert 'class="account-group"' not in home.text
            assert '当前没有可借出的公共席位' in home.text
            link = await client.get('/accounts/1')
            assert 'm=unavailable' in link.headers['location']


@pytest.mark.anyio
async def test_stale_free_account_is_not_offered_even_if_the_control_lists_it(db, at):
    """The control plane's own health can be stale; public eligibility is the
    second gate and refuses an account with no fresh health observation."""
    from tests.conftest import add_account as add_raw
    with clock.frozen(at):
        add_raw(db, 'free-stale', tier='free', purpose='free', at=at)
        alloc = FakeAlloc(directory=directory_view(
            [account('free-stale', tier='free', category='free:5',
                     can_enter=True)],
            [category(name='free:5', public_occupied=0, quota=4)]))
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            home = await client.get('/')
            assert '风清扬' not in home.text
            assert 'free-stale' not in home.text
            assert '/enter/account/' not in home.text
            assert '当前没有可借出的公共席位' in home.text


def tier_section(page, tier):
    """The ``<section data-tier=...>`` fragment, so empty tiers cannot pollute
    an assertion about a tier that does have serviceable accounts."""
    marker = f'data-tier="{tier}"'
    start = page.rindex('<section', 0, page.index(marker))
    return page[start:page.index('</section>', start)]


@pytest.mark.anyio
async def test_full_category_keeps_rows_and_shows_used_over_quota(db, at):
    """quota 3 / used 3: accounts stay visible, all 已满, and the heading is
    ``已用 3 / 共 3 席`` — never 「暂无账号」."""
    with clock.frozen(at):
        add_account(db, 'plus-a', at=at)
        add_account(db, 'plus-b', at=at)
        add_account(db, 'free-a', tier='free', purpose='free', at=at)
        add_account(db, 'pro-a', tier='pro', at=at)
        alloc = FakeAlloc(directory=directory_view(
            [account('plus-a', can_enter=False, commercial_occupied=3,
                     public_occupied=2),
             account('plus-b', can_enter=False, commercial_occupied=4,
                     public_occupied=1),
             account('free-a', tier='free', category='free:5',
                     can_enter=True),
             account('pro-a', tier='pro', category='pro:5', can_enter=True)],
            [category(public_occupied=3, quota=3),
             category(name='free:5', public_occupied=0, quota=4),
             category(name='pro:5', public_occupied=0, quota=4)]))
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            home = await client.get('/')
        plus = tier_section(home.text, 'plus')
        assert '已用 3 / 共 3 席' in plus
        assert plus.count('<span class="account-state">已满</span>') == 2
        assert '可进入' not in plus
        assert '暂无账号' not in plus
        assert plus.count('class="account-row"') == 2


@pytest.mark.anyio
async def test_commercial_full_account_with_no_public_seat_is_hidden(db, at):
    """quota 3 / used 1: the enterable account is shown; a commercial-full
    account with no public seat lent is not part of the public pool and must
    not be rendered as a dead 已满 row."""
    with clock.frozen(at):
        add_account(db, 'plus-a', at=at)
        add_account(db, 'plus-b', at=at)
        alloc = FakeAlloc(directory=directory_view(
            [account('plus-a', can_enter=True, public_occupied=1),
             account('plus-b', can_enter=False, commercial_occupied=5,
                     public_occupied=0)],
            [category(commercial_occupied=5, public_occupied=1, reserve=2,
                     quota=3)]))
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            home = await client.get('/')
        plus = tier_section(home.text, 'plus')
        assert '已用 1 / 共 3 席' in plus
        assert plus.count('<span class="account-state">可进入</span>') == 1
        assert '已满' not in plus
        assert plus.count('class="account-row"') == 1
        hidden = db.read_now(lambda c: c.execute(
            'SELECT number FROM pb_account_names WHERE account_id=?',
            ('plus-b',)).fetchone())[0]
        assert f'id="account-{hidden}"' not in home.text
        assert f'/enter/account/{hidden}' not in home.text


@pytest.mark.anyio
async def test_tier_without_rows_is_not_rendered(db, at):
    """A control category with no account row must not get a heading or a
    「暂无账号」 placeholder; only the tier that still has a row is rendered."""
    with clock.frozen(at):
        add_account(db, 'plus-a', at=at)
        alloc = FakeAlloc(directory=directory_view(
            [account('plus-a', can_enter=True, public_occupied=0)],
            [category(public_occupied=0, quota=4),
             category(name='free:5', public_occupied=0, quota=4),
             category(name='pro:5', public_occupied=0, quota=4)]))
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            home = await client.get('/')
        assert 'data-tier="plus"' in home.text
        assert 'data-tier="free"' not in home.text
        assert 'data-tier="pro"' not in home.text
        assert '暂无账号' not in home.text
        assert '当前没有可借出的公共席位' not in home.text
        plus = tier_section(home.text, 'plus')
        assert plus.count('class="account-row"') == 1
        assert '可进入' in plus


@pytest.mark.anyio
async def test_row_shares_absorb_the_reserve_and_reconcile_with_the_heading(db, at):
    """Plus lends 2 and 5 seats but the category quota is 6: the stable-order
    waterfall grants row denominators 2 and 4, so the row denominators add up
    to the heading and the numerators add up to 已用. The reserve is absorbed,
    never explained. This exercises the reserve reduction (quota < lendable)."""
    with clock.frozen(at):
        add_account(db, 'plus-a', at=at)
        add_account(db, 'plus-b', at=at)
        alloc = FakeAlloc(directory=directory_view(
            [account('plus-a', capacity=5, commercial_occupied=3,
                     public_occupied=0, can_enter=True),
             account('plus-b', capacity=5, commercial_occupied=0,
                     public_occupied=3, can_enter=False)],
            [category(capacity=30, commercial_occupied=23,
                      public_occupied=3, reserve=1, quota=6)]))
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            home = await client.get('/')
        plus = tier_section(home.text, 'plus')
        assert '已用 3 / 共 6 席' in plus
        assert '（另有' not in plus
        assert '保留给商业客户' not in home.text
        pairs = sorted((int(n), int(d)) for n, d in re.findall(
            r'<span>公益占用</span> <strong>(\d+) / (\d+)</strong>', plus))
        assert pairs == [(0, 2), (3, 4)]
        assert sum(n for n, _ in pairs) == 3
        assert sum(d for _, d in pairs) == 6
        assert '0 / 5' not in plus  # raw bus size never leaks into the row


@pytest.mark.anyio
async def test_row_allocations_sum_to_the_heading_used_and_quota(db, at):
    """The same allocation function feeds the heading and the rows: the
    numerators sum to the category occupancy and the denominators sum to the
    granted quota, even when the reserve shrinks the latter."""
    with clock.frozen(at):
        add_account(db, 'plus-a', at=at)
        add_account(db, 'plus-b', at=at)
        alloc = FakeAlloc(directory=directory_view(
            [account('plus-a', capacity=5, commercial_occupied=3,
                     public_occupied=0, can_enter=True),
             account('plus-b', capacity=5, commercial_occupied=0,
                     public_occupied=3, can_enter=False)],
            [category(capacity=30, commercial_occupied=23,
                      public_occupied=3, reserve=1, quota=6)]))
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test'):
            rows, _, tiers = db.write_now(lambda c: directory.list_on(
                c, '', at, alloc.directory_view))
        plus_rows = [row for row in rows if row['tier'] == 'plus']
        assert [(row['occupied'], row['share']) for row in plus_rows] == [(0, 2), (3, 4)]
        assert sum(row['occupied'] for row in plus_rows) == tiers['plus']['used'] == 3
        assert sum(row['share'] for row in plus_rows) == tiers['plus']['quota'] == 6
        # A row never receives more than the seats it can lend to the public.
        assert all(row['share'] <= row['capacity'] for row in plus_rows)


@pytest.mark.anyio
async def test_reserve_is_never_explained_even_when_positive(db, at):
    with clock.frozen(at):
        add_account(db, 'plus-a', at=at)
        alloc = FakeAlloc(directory=directory_view(
            [account('plus-a', can_enter=True, public_occupied=0)],
            [category(public_occupied=0, reserve=3, quota=2)]))
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            home = await client.get('/')
        plus = tier_section(home.text, 'plus')
        assert '已用 0 / 共 2 席' in plus
        assert '（另有' not in plus
        assert '保留给商业客户' not in home.text


@pytest.mark.anyio
async def test_a_sale_reduces_the_quota_shown(db, at):
    """The heading's denominator is the control's current ``quota``; a sale
    lowering it must show the new number on the next page load."""
    with clock.frozen(at):
        add_account(db, 'plus-a', at=at)
        alloc = FakeAlloc(directory=directory_view(
            [account('plus-a', can_enter=True, public_occupied=1)],
            [category(public_occupied=1, quota=3)]))
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            assert '已用 1 / 共 3 席' in (await client.get('/')).text
            alloc.directory_view = directory_view(
                [account('plus-a', can_enter=True, public_occupied=1)],
                [category(public_occupied=1, quota=2)])
            assert '已用 1 / 共 2 席' in (await client.get('/')).text


@pytest.mark.anyio
async def test_a_borrow_raises_used_without_changing_quota(db, at):
    """The heading's numerator is ``public_occupied``; borrowing another seat
    raises it while the denominator stays put."""
    with clock.frozen(at):
        add_account(db, 'plus-a', at=at)
        alloc = FakeAlloc(directory=directory_view(
            [account('plus-a', can_enter=True, public_occupied=1)],
            [category(public_occupied=1, quota=3)]))
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            assert '已用 1 / 共 3 席' in (await client.get('/')).text
            alloc.directory_view = directory_view(
                [account('plus-a', can_enter=True, public_occupied=2)],
                [category(public_occupied=2, quota=3)])
            assert '已用 2 / 共 3 席' in (await client.get('/')).text


@pytest.mark.anyio
async def test_commercial_funnel_uses_the_configured_origin(db, at):
    """Below the seats and above 使用说明: one calm pointer to the commercial
    site. Its href is the configured origin, never a hardcoded domain."""
    with clock.frozen(at):
        add_account(db, 'plus-a', at=at)
        alloc = FakeAlloc(directory=directory_view(
            [account('plus-a', can_enter=True, public_occupied=0)],
            [category(public_occupied=0, quota=4)]))
        async with AsyncClient(
                transport=ASGITransport(app=_app(
                    db, alloc, commercial_origin=COMMERCIAL_SITE,
                    signin_key=SIGNIN_KEY)),
                base_url='https://public.test') as client:
            home = await client.get('/')
        message = ('公益席位只开放聊天，大家共用，满员时需要等待。'
                   '商业站开放 Work 工作台，还有随时可用的独享席位。')
        assert message in home.text
        funnel = home.text[home.text.index('class="commercial-funnel"'):]
        funnel = funnel[:funnel.index('</section>')]
        assert 'Work' in funnel
        assert '独享席位' in funnel
        assert '了解商业站 →' in home.text
        assert f'href="{COMMERCIAL_SITE}"' in home.text
        assert home.text.index('了解商业站 →') < home.text.index('使用说明')
        assert home.text.index('class="account-row"') < home.text.index('了解商业站 →')


@pytest.mark.anyio
async def test_full_tier_hint_only_when_every_row_is_full(db, at):
    """A small commercial pointer appears under a tier only when it has rows
    and every one of them is 已满; a tier with an enterable seat gets none."""
    with clock.frozen(at):
        add_account(db, 'plus-a', at=at)
        add_account(db, 'plus-b', at=at)
        add_account(db, 'free-a', tier='free', purpose='free', at=at)
        alloc = FakeAlloc(directory=directory_view(
            [account('plus-a', can_enter=False, commercial_occupied=4,
                     public_occupied=1),
             account('plus-b', can_enter=False, commercial_occupied=4,
                     public_occupied=1),
             account('free-a', tier='free', category='free:5',
                     can_enter=True)],
            [category(public_occupied=2, quota=2),
             category(name='free:5', public_occupied=0, quota=4)]))
        async with AsyncClient(
                transport=ASGITransport(app=_app(
                    db, alloc, commercial_origin=COMMERCIAL_SITE,
                    signin_key=SIGNIN_KEY)),
                base_url='https://public.test') as client:
            home = await client.get('/')
        plus = tier_section(home.text, 'plus')
        free = tier_section(home.text, 'free')
        assert plus.count('class="account-row"') == 2
        assert plus.count('<span class="account-state">已满</span>') == 2
        assert 'tier-commercial-hint">本档已满；' in plus
        assert '商业站开放 Work 工作台，也有独享席位 →' in plus
        assert 'Work' in plus
        assert f'href="{COMMERCIAL_SITE}"' in plus
        assert '商业站开放 Work 工作台' not in free
        assert '可进入' in free


@pytest.mark.anyio
async def test_empty_state_renders_the_primary_funnel(db, at):
    """No lendable seats at all: the same message becomes the primary block
    with the button, not a dead end."""
    with clock.frozen(at):
        alloc = FakeAlloc(directory=directory_view([], []))
        async with AsyncClient(
                transport=ASGITransport(app=_app(
                    db, alloc, commercial_origin=COMMERCIAL_SITE,
                    signin_key=SIGNIN_KEY)),
                base_url='https://public.test') as client:
            home = await client.get('/')
        assert 'commercial-funnel-primary' in home.text
        assert '当前没有可借出的公共席位' in home.text
        message = ('公益席位只开放聊天，大家共用，满员时需要等待。'
                   '商业站开放 Work 工作台，还有随时可用的独享席位。')
        assert message in home.text
        assert 'Work' in home.text
        assert '独享席位' in home.text
        assert '了解商业站 →' in home.text
        assert f'href="{COMMERCIAL_SITE}"' in home.text
        assert home.text.count('公益席位只开放聊天') == 1


@pytest.mark.anyio
async def test_no_funnel_when_no_commercial_origin_is_configured(db, at):
    with clock.frozen(at):
        alloc = FakeAlloc(directory=directory_view([], []))
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            home = await client.get('/')
        assert '当前没有可借出的公共席位' in home.text
        assert '了解商业站' not in home.text
        assert '公益席位只开放聊天' not in home.text


@pytest.mark.anyio
async def test_dead_account_is_absent_from_the_display_set(db, at):
    """The control excludes dead accounts; the site must not resurrect one from
    the local table, however healthy its name row looks."""
    with clock.frozen(at):
        add_account(db, 'plus-live', at=at)
        add_account(db, 'plus-dead', at=at)
        alloc = FakeAlloc(directory=directory_view(
            [account('plus-live', can_enter=True)],
            [category(public_occupied=0, quota=4)]))
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            home = await client.get('/')
        numbers = db.read_now(lambda c: dict(c.execute(
            'SELECT account_id,number FROM pb_account_names')))
        assert f'/enter/account/{numbers["plus-live"]}' in home.text
        assert f'id="account-{numbers["plus-dead"]}"' not in home.text
        assert f'/enter/account/{numbers["plus-dead"]}' not in home.text


@pytest.mark.anyio
async def test_local_free_account_is_not_a_row_without_a_control_entry(db, at):
    """The control only knows the commercial pool. A local Free account the
    control does not list lends no public seat, so it is not public inventory:
    it must not render a row, and the empty directory says so explicitly."""
    with clock.frozen(at):
        add_account(db, 'free-local', tier='free', purpose='free', at=at)
        alloc = FakeAlloc(directory=directory_view([], []))
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            home = await client.get('/')
        assert 'data-tier="free"' not in home.text
        assert 'class="account-row"' not in home.text
        assert '/enter/account/' not in home.text
        assert '暂无账号' not in home.text
        assert '当前没有可借出的公共席位' in home.text


@pytest.mark.anyio
async def test_local_free_holder_can_still_release_the_seat(db, at):
    """A local Free account with no control entry is not a row, but its holder
    must still get the hidden-lease release control; hiding the row does not
    strand an existing lease."""
    with clock.frozen(at):
        add_account(db, 'free-local', tier='free', purpose='free', at=at)
        token = db.write_now(lambda c: pb.create_visitor_on(c, at))
        lease = db.write_now(lambda c: pb.acquire_on(
            c, token, 'free', at, account_id='free-local', queue_enabled=False))
        alloc = FakeAlloc(directory=directory_view([], []))
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            client.cookies.set(pb.COOKIE, token)
            home = await client.get('/')
            assert 'class="account-row"' not in home.text
            assert 'data-tier="free"' not in home.text
            assert f'/release/{lease.lease_id}' in home.text
            released = await client.post(f'/release/{lease.lease_id}',
                                         headers={'origin': 'https://public.test'})
            assert released.status_code == 303
            assert 'm=released' in released.headers['location']
        assert alloc.released == []  # The local release never touches the shared ledger.


@pytest.mark.anyio
async def test_unavailable_directory_shows_an_explicit_state(db, at):
    """An unreachable control is not 「暂无账号」 and never local arithmetic: it
    is an explicit 席位数据暂不可用 state."""
    with clock.frozen(at):
        add_account(db, 'plus-local', at=at)
        alloc = FakeAlloc(directory_error=AllocUnavailable('down'))
        async with AsyncClient(transport=ASGITransport(app=_app(db, alloc)),
                               base_url='https://public.test') as client:
            home = await client.get('/')
        assert '席位数据暂不可用' in home.text
        assert '暂无账号' not in home.text
        assert '当前没有可借出的公共席位' not in home.text
        assert '/enter/account/' not in home.text
        assert '风清扬' not in home.text
