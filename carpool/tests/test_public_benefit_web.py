"""PB01/04/06/15 HTTP boundary with real SQLite and synthetic accounts."""
import pytest
from httpx import ASGITransport, AsyncClient
from carpool import clock
from tests.conftest import add_account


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
            entered = await client.post('/enter/plus', headers={'origin': 'https://public.test'})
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
    from carpool import public_benefit as pb
    from carpool.public_web import build
    from urllib.parse import parse_qs, urlsplit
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
            add_account(db, 'aaa-other')  # Default load-balancing would choose this account.
            response = await client.post('/enter/plus', headers=headers)
            ticket = parse_qs(urlsplit(response.headers['location']).query)['t'][0]
            grant = db.write_now(lambda c: pb.consume_on(c, ticket, at))
            assert grant.account_id == 'original'
            assert grant.seat == original.seat
            db.write_now(lambda c: c.execute("UPDATE pb_leases SET released_at=? WHERE visitor_hash=?", (at, pb._digest(token))))
            for _ in range(10):
                other = db.write_now(lambda c: pb.create_visitor_on(c, at))
                db.write_now(lambda c: pb.acquire_on(c, other, 'plus', at, account_id='original'))
            response = await client.post('/enter/plus', headers=headers)
            assert response.headers['location'] == '/?m=original-full&tier=plus'
            assert db.read_now(lambda c: c.execute('SELECT COUNT(*) FROM pb_leases WHERE visitor_hash=? AND released_at IS NULL', (pb._digest(token),)).fetchone()[0]) == 0
            home = await client.get(response.headers['location'])
            assert '原对话不会迁移' in home.text
            assert '/enter/plus?fresh=true' in home.text
            fresh = await client.post('/enter/plus?fresh=true', headers=headers)
            ticket = parse_qs(urlsplit(fresh.headers['location']).query)['t'][0]
            grant = db.write_now(lambda c: pb.consume_on(c, ticket, at))
            assert grant.account_id == 'aaa-other'
            # A second fresh click must not discard a currently active lease.
            again = await client.post('/enter/plus?fresh=true', headers=headers)
            ticket = parse_qs(urlsplit(again.headers['location']).query)['t'][0]
            assert db.write_now(lambda c: pb.consume_on(c, ticket, at)).seat == grant.seat
            assert db.read_now(lambda c: c.execute("SELECT owner_id FROM pb_content WHERE content_id='old-conversation'").fetchone()[0]) == original.owner_id


async def test_old_link_resumes_owned_original_account_without_moving_content(db, at):
    from carpool import public_benefit as pb
    from carpool.public_web import build
    from urllib.parse import parse_qs, urlsplit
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
            assert '继续原对话' in (await client.get('/?resume=original-chat')).text
            assert '继续原对话' not in (await client.get('/?resume=foreign')).text
            assert (await client.post('/resume/original-chat')).status_code == 403
            db.write_now(lambda c: pb.start_task_on(c, newer.lease_id, 'active-chat', 'chat', at))
            assert (await client.post('/resume/original-chat', headers=headers)).status_code == 403
            db.write_now(lambda c: pb.finish_task_on(c, newer.lease_id, 'active-chat', 'completed', at))
            resumed = await client.post('/resume/original-chat', headers=headers)
            assert resumed.status_code == 303
            query = parse_qs(urlsplit(resumed.headers['location']).query)
            assert query['next'] == ['/c/original-chat']
            grant = db.write_now(lambda c: pb.consume_on(c, query['t'][0], at))
            assert grant.account_id == 'original' and grant.seat == old.seat
            assert (await client.post('/resume/foreign', headers=headers)).status_code == 403
            assert db.read_now(lambda c: c.execute('SELECT COUNT(*) FROM pb_leases WHERE released_at IS NULL').fetchone()[0]) == 1


async def test_resume_full_rolls_back_release_of_current_account(db, at):
    from carpool import public_benefit as pb
    from carpool.errors import SoldOut
    with clock.frozen(at):
        add_account(db, 'old')
        add_account(db, 'new')
        token = db.write_now(lambda c: pb.create_visitor_on(c, at))
        old = db.write_now(lambda c: pb.acquire_on(c, token, 'plus', at, account_id='old'))
        db.write_now(lambda c: pb.claim_on(c, 'old', old.seat, 'history', old.binding_id, at))
        db.write_now(lambda c: pb.release_on(c, token, old.lease_id, at))
        new = db.write_now(lambda c: pb.acquire_on(c, token, 'plus', at, account_id='new'))
        for _ in range(10):
            visitor = db.write_now(lambda c: pb.create_visitor_on(c, at))
            db.write_now(lambda c: pb.acquire_on(c, visitor, 'plus', at, account_id='old'))
        with pytest.raises(SoldOut):
            db.write_now(lambda c: pb.resume_on(c, token, 'history', at))
        assert db.read_now(lambda c: c.execute('SELECT released_at FROM pb_leases WHERE lease_id=?', (new.lease_id,)).fetchone()[0]) is None
