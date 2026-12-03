"""PB15: independent admin identity, CSRF and stale writes."""
from carpool.public_web import build
from httpx import ASGITransport, AsyncClient

from carpool import admins, clock, csrf
from carpool import public_benefit as pb
from tests.conftest import add_public_account as add_account


async def test_admin_auth_maintenance_and_conflict(db, at):
    with clock.frozen(at):
        aid = add_account(db, 'plus')
        await db.run(lambda c: admins.create_on(c, 'operator', 'synthetic-password'))
        visitor = await db.run(lambda c: pb.create_visitor_on(c, at))
        lease = await db.run(lambda c: pb.acquire_on(c, visitor, 'plus', at))
        await db.run(lambda c: pb.start_task_on(c, lease.lease_id, 'synthetic-running', 'research', at))
        app = build(db, origin='https://public.test', mirror_origin='https://mirror.test', entry_key='synthetic-key')
        async with AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as client:
            assert (await client.get('/admin')).status_code == 401
            data = {'username': 'operator', 'password': 'synthetic-password'}
            assert (await client.post('/admin/login', data=data)).status_code == 403
            headers = {'origin': 'https://public.test'}
            login = await client.post('/admin/login', data=data, headers=headers)
            assert login.status_code == 303
            assert 'Secure' in login.headers['set-cookie']
            page = await client.get('/admin')
            assert page.status_code == 200 and '账号维护' in page.text
            assert '匿名会话' in page.text and 'research' in page.text
            assert visitor not in page.text and pb._digest(visitor) not in page.text
            assert lease.lease_id not in page.text
            assert '观测可服务' in page.text
            revision = db.read_now(lambda c: c.execute('SELECT revision FROM accounts WHERE account_id=?', (aid,)).fetchone()[0])
            change = {'revision': str(revision), 'state': 'paused'}
            path = f'/admin/accounts/{aid}/state'
            assert (await client.post(path, data=change, headers=headers)).status_code == 403
            change['csrf_token'] = csrf.token_for(client.cookies[admins.COOKIE])
            assert (await client.post(path, data=change, headers=headers)).status_code == 303
            assert (await client.post(path, data=change, headers=headers)).status_code == 409
            assert (await client.get('/capacity')).json()['plus']['total'] == 0
            assert (await client.post('/admin/logout', data=change, headers=headers)).status_code == 303
            assert (await client.get('/admin')).status_code == 401
