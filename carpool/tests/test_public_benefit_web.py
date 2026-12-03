"""PB01/04/06/15 HTTP boundary with real SQLite and synthetic accounts."""
import pytest
from httpx import ASGITransport, AsyncClient

from carpool import clock
from tests.conftest import add_public_account as add_account


async def test_voluntary_release_interrupts_only_own_lease_and_stops_quota(db, at):
    from carpool.public_web import build

    from carpool import public_benefit as pb
    from carpool import public_quota as quota
    from carpool import public_recovery

    with clock.frozen(at):
        add_account(db, 'plus')
    origin = 'https://public.test'
    app = build(db, origin=origin, mirror_origin='https://mirror.test', entry_key='test-key')
    headers = {'origin': origin}
    internal = {'x-carpool-key': 'test-key'}
    async with AsyncClient(transport=ASGITransport(app=app), base_url=origin) as client:
        await client.post('/identity', headers=headers)
        token = client.cookies[pb.COOKIE]
        visitor = pb._digest(token)
        def seed(c):
            own = pb.acquire_on(c, token, 'plus', at)
            other = pb.acquire_on(c, pb.create_visitor_on(c, at), 'plus', at)
            c.execute('INSERT INTO pb_quota_leases(lease_id,visitor_hash,reserved_until,started_at,deadline,document_ok) VALUES (?,?,?,?,?,1)',
                      (own.lease_id, visitor, at, at, at+1800))
            pb.start_task_on(c, own.lease_id, 'lost-chat', 'chat', at)
            pb.start_task_on(c, other.lease_id, 'other-task', 'chat', at)
            public_recovery.snapshot_on(c, at, ['other-task'], at+121)
            pb.start_task_on(c, own.lease_id, 'live-upload', 'upload', at+122)
            return own, other, pb.issue_on(c, token, own.lease_id, at+125)
        own, other, ticket = db.write_now(seed)
        with clock.frozen(at+130):
            denied = await client.post('/release/'+other.lease_id, headers=headers)
            assert 'm=released' not in denied.headers['location']
            assert (await client.post('/release/'+own.lease_id)).status_code == 403
            result = await client.post('/release/'+own.lease_id, headers=headers)
            assert 'm=released' in result.headers['location']
            control = await client.get('/internal/tasks/control', params={'lease_id':own.lease_id,'task_id':'live-upload'}, headers=internal)
            assert control.json()['interrupted'] is True
            revoked = await client.post('/internal/entry/consume', json={'ticket':ticket}, headers=internal)
            assert revoked.status_code != 200
        def read(c):
            lease = tuple(c.execute('SELECT released_at,release_reason FROM pb_leases WHERE lease_id=?',(own.lease_id,)).fetchone())
            tasks = dict(tuple(r) for r in c.execute('SELECT task_id,state FROM pb_tasks'))
            short = quota.snapshot(c, visitor, at+200, at-1)['plus']['short']
            recovered = c.execute("SELECT released_at FROM pb_task_recovery WHERE task_id='lost-chat'").fetchone()[0]
            return lease, tasks, short, recovered
        assert db.read_now(read) == ((at+130,'explicit'),
            {'lost-chat':'cancelled','live-upload':'cancelled','other-task':'running'}, 45*60-130+900, at+130)
        assert not db.write_now(lambda c: pb.finish_task_on(c, own.lease_id, 'lost-chat', 'completed', at+140))


async def test_anonymous_entry_cookie_csrf_and_commerce_closed(db, at):
    from carpool.public_web import build
    with clock.frozen(at):
        add_account(db, 'plus')
        app = build(db, origin='https://public.test', mirror_origin='https://mirror.test', entry_key='test-key')
        async with AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as client:
            home = await client.get('/')
            assert home.status_code == 200
            assert "form-action 'self' https://mirror.test;" in home.headers['content-security-policy']
            assert 'set-cookie' not in home.headers
            assert (await client.post('/identity')).status_code == 403
            identity = await client.post('/identity', headers={'origin': 'https://public.test'})
            assert identity.status_code == 204
            cookie = identity.headers['set-cookie']
            assert '__Host-cs_public=' in cookie and 'Secure' in cookie and 'HttpOnly' in cookie and 'SameSite=lax' in cookie
            before = dict(client.cookies)
            await client.get('/')
            repeated = await client.post('/identity', headers={'origin': 'https://public.test'})
            assert 'set-cookie' not in repeated.headers
            assert dict(client.cookies) == before
            for path in ('/register', '/login', '/store', '/orders', '/redeem'):
                assert (await client.get(path)).status_code == 404
                assert (await client.post(path)).status_code == 404
            assert (await client.post('/enter/plus')).status_code == 403
            assert (await client.get('/admin')).status_code in (303, 401, 403)
            entered = await client.post('/enter/account/1', headers={'origin': 'https://public.test'})
            assert entered.status_code == 303
            from urllib.parse import parse_qs, urlsplit
            ticket = parse_qs(urlsplit(entered.headers['location']).query)['t'][0]
            assert (await client.post('/internal/entry/consume', json={'ticket':ticket})).status_code == 403
            grant = await client.post('/internal/entry/consume', json={'ticket':ticket}, headers={'x-carpool-key':'test-key'})
            assert grant.status_code == 200
            assert grant.json()['seat'].startswith('pb-')
            assert 'access_token' not in grant.text and 'session_token' not in grant.text
            assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM users').fetchone()[0]) == 0
            assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM orders').fetchone()[0]) == 0


async def test_public_log_receiver_does_not_block_terminal_outbox(db, monkeypatch):
    from carpool.console import batch
    commercial_calls = []
    async def forbidden(*args, **kwargs):
        commercial_calls.append(True)
    monkeypatch.setattr(batch, 'loop', forbidden)
    from carpool.public_web import build
    app = build(db, origin='https://public.test', mirror_origin='https://mirror.test', entry_key='test-key')
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as client:
            body = {'request_id': 'synthetic-ref', 'account_id': 'synthetic-account',
                    'seat': 'pb-1', 'ok': False, 'ms': 23, 'detail': 'upstream timeout'}
            assert (await client.post('/internal/log', json=body)).status_code == 403
            response = await client.post('/internal/log', json=body, headers={'x-carpool-key': 'test-key'})
            assert response.status_code == 200
            assert response.json()['accepted'] == 1
            home = await client.get('/')
            assert home.headers.get('x-cs-trace')
            assert commercial_calls == []


async def test_concurrent_first_home_pages_cannot_replace_identity(db):
    import asyncio

    from carpool.public_web import build
    app = build(db, origin='https://public.test', mirror_origin='https://mirror.test', entry_key='test-key')
    async with AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as client:
        responses = await asyncio.gather(*(client.get('/') for _ in range(8)))
        assert all('set-cookie' not in r.headers for r in responses)
        assert db.read_now(lambda c: c.execute('SELECT COUNT(*) FROM pb_visitors').fetchone()[0]) == 0


async def test_reentry_keeps_original_account_and_full_requires_explicit_new(db, at):
    from urllib.parse import parse_qs, urlsplit

    from carpool.public_web import build

    from carpool import public_benefit as pb
    with clock.frozen(at):
        add_account(db, 'original')
        app = build(db, origin='https://public.test', mirror_origin='https://mirror.test', entry_key='test-key')
        headers = {'origin': 'https://public.test'}
        async with AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as client:
            await client.post('/identity', headers=headers)
            token = client.cookies[pb.COOKIE]
            original = db.write_now(lambda c: pb.acquire_on(c, token, 'plus', at))
            db.write_now(lambda c: pb.claim_on(c, original.account_id, original.seat, 'old-conversation', original.binding_id, at))
            db.write_now(lambda c: pb.release_on(c, token, original.lease_id, at))
            await client.get('/')
            add_account(db, 'aaa-other')
            await client.get('/')
            response = await client.post('/enter/account/1', headers=headers)
            ticket = parse_qs(urlsplit(response.headers['location']).query)['t'][0]
            grant = db.write_now(lambda c: pb.consume_on(c, ticket, at))
            assert grant.account_id == 'original'  # Explicit selection, no history lookup.
            assert grant.seat == original.seat
            db.write_now(lambda c: c.execute("UPDATE pb_leases SET released_at=? WHERE visitor_hash=?", (at, pb._digest(token))))
            for _ in range(pb.SEATS_PER_ACCOUNT):
                other = db.write_now(lambda c: pb.create_visitor_on(c, at))
                db.write_now(lambda c: pb.acquire_on(c, other, 'plus', at, account_id='original'))
            response = await client.post('/enter/account/1', headers=headers)
            assert 'm=full' in response.headers['location']
            response = await client.post('/enter/account/2', headers=headers)
            ticket = parse_qs(urlsplit(response.headers['location']).query)['t'][0]
            grant = db.write_now(lambda c: pb.consume_on(c, ticket, at))
            assert grant.account_id == 'aaa-other'
            # A second fresh click must not discard a currently active lease.
            again = await client.post('/enter/account/2', headers=headers)
            ticket = parse_qs(urlsplit(again.headers['location']).query)['t'][0]
            assert db.write_now(lambda c: pb.consume_on(c, ticket, at)).seat == grant.seat
            assert db.read_now(lambda c: c.execute("SELECT owner_id FROM pb_content WHERE content_id='old-conversation'").fetchone()[0]) == original.owner_id


async def test_old_link_resumes_owned_original_account_without_moving_content(db, at):

    from carpool.public_web import build

    from carpool import public_benefit as pb
    with clock.frozen(at):
        add_account(db, 'original')
        add_account(db, 'new')
        app = build(db, origin='https://public.test', mirror_origin='https://mirror.test', entry_key='test-key')
        headers = {'origin':'https://public.test'}
        async with AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as client:
            await client.post('/identity', headers=headers)
            token = client.cookies[pb.COOKIE]
            old = db.write_now(lambda c: pb.acquire_on(c, token, 'plus', at, account_id='original'))
            db.write_now(lambda c: pb.claim_on(c, old.account_id, old.seat, 'original-chat', old.binding_id, at))
            db.write_now(lambda c: pb.release_on(c, token, old.lease_id, at))
            newer = db.write_now(lambda c: pb.acquire_on(c, token, 'plus', at, account_id='new'))
            assert '继续原对话' not in (await client.get('/?resume=original-chat')).text
            assert '继续原对话' not in (await client.get('/?resume=foreign')).text
            assert (await client.post('/resume/original-chat')).status_code == 403
            db.write_now(lambda c: pb.start_task_on(c, newer.lease_id, 'active-chat', 'chat', at))
            retired = await client.post('/resume/original-chat', headers=headers)
            assert retired.status_code == 303 and 'm=choose' in retired.headers['location']
            db.write_now(lambda c: pb.finish_task_on(c, newer.lease_id, 'active-chat', 'completed', at))
            resumed = await client.post('/resume/original-chat', headers=headers)
            assert resumed.status_code == 303
            assert 'm=choose' in resumed.headers['location']
            assert db.read_now(lambda c:c.execute('SELECT account_id FROM pb_leases WHERE released_at IS NULL').fetchone()[0]) == 'new'
            assert 'm=choose' in (await client.post('/resume/foreign', headers=headers)).headers['location']
            assert db.read_now(lambda c: c.execute('SELECT COUNT(*) FROM pb_leases WHERE released_at IS NULL').fetchone()[0]) == 1


async def test_resume_full_rolls_back_release_of_current_account(db, at):
    from carpool.errors import SoldOut

    from carpool import public_benefit as pb
    with clock.frozen(at):
        add_account(db, 'old')
        add_account(db, 'new')
        token = db.write_now(lambda c: pb.create_visitor_on(c, at))
        old = db.write_now(lambda c: pb.acquire_on(c, token, 'plus', at, account_id='old'))
        db.write_now(lambda c: pb.claim_on(c, 'old', old.seat, 'history', old.binding_id, at))
        db.write_now(lambda c: pb.release_on(c, token, old.lease_id, at))
        new = db.write_now(lambda c: pb.acquire_on(c, token, 'plus', at, account_id='new'))
        for _ in range(pb.SEATS_PER_ACCOUNT):
            visitor = db.write_now(lambda c: pb.create_visitor_on(c, at))
            db.write_now(lambda c: pb.acquire_on(c, visitor, 'plus', at, account_id='old'))
        with pytest.raises(SoldOut):
            db.write_now(lambda c: pb.resume_on(c, token, 'history', at))
        assert db.read_now(lambda c: c.execute('SELECT released_at FROM pb_leases WHERE lease_id=?', (new.lease_id,)).fetchone()[0]) is None


async def test_internal_activity_requires_key_and_never_renews_on_status(db, at):
    from carpool.public_web import build

    from carpool import public_benefit as pb
    with clock.frozen(at):
        add_account(db,'plus',at=at)
        token=db.write_now(lambda c:pb.create_visitor_on(c,at))
        lease=db.write_now(lambda c:pb.acquire_on(c,token,'plus',at))
        ticket=db.write_now(lambda c:pb.issue_on(c,token,lease.lease_id,at))
        db.write_now(lambda c:pb.consume_on(c,ticket,at))
        body=dict(grant_id=ticket,account_id=lease.account_id,seat=lease.seat,binding_id=lease.binding_id)
        app=build(db,origin='https://public.test',mirror_origin='https://mirror.test',entry_key='test-key')
        async with AsyncClient(transport=ASGITransport(app=app),base_url='https://public.test') as client:
            clock.advance(600)
            assert (await client.post('/internal/entry/activity',json={**body,'touch':True})).status_code==403
            r=await client.post('/internal/entry/activity',json=body,headers={'x-carpool-key':'test-key'})
            assert r.json()=={'idle_seconds':600,'running':False}
            r=await client.post('/internal/entry/activity',json={**body,'touch':True},headers={'x-carpool-key':'test-key'})
            assert r.json()['idle_seconds']==0
            clock.advance(901)
            assert (await client.post('/internal/entry/activity',json={**body,'touch':True},headers={'x-carpool-key':'test-key'})).status_code==403
