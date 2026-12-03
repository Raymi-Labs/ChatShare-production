"""Free uses the same private visitor leases, with three seats per verified account."""
from concurrent.futures import ThreadPoolExecutor

from carpool.db import Db
from carpool.errors import SoldOut
from carpool.public_web import build
from httpx import ASGITransport, AsyncClient

from carpool import clock, public_queue
from carpool import db as db_module
from carpool import public_benefit as pb
from tests.conftest import add_public_account as add_account


def test_free_capacity_race_idempotency_and_private_resume(db, at):
    with clock.frozen(at):
        for n in range(6):
            add_account(db, 'free-'+str(n), tier='free', purpose='free')
        add_account(db, 'plus-a')
        people = [db.write_now(lambda c: pb.create_visitor_on(c, at)) for _ in range(70)]
        def enter(token):
            try:
                return db.write_now(lambda c: pb.acquire_on(c, token, 'free', at))
            except SoldOut:
                return None
        with ThreadPoolExecutor(max_workers=12) as workers:
            results = list(workers.map(enter, people))
        successes = [r for r in results if r]
        assert len(successes) == 6 * pb.SEATS_PER_ACCOUNT
        assert db.read_now(lambda c: pb.capacity_on(c, at))['free'] == {
            'total': 6 * pb.SEATS_PER_ACCOUNT, 'free': 0}
        assert db.read_now(lambda c: pb.capacity_on(c, at))['plus'] == {
            'total': pb.SEATS_PER_ACCOUNT, 'free': pb.SEATS_PER_ACCOUNT}
        owner = people[results.index(successes[0])]
        held = enter(owner)
        assert held.lease_id == successes[0].lease_id
        db.write_now(lambda c: pb.claim_on(c, held.account_id, held.seat, 'free-private', held.binding_id, at))
        assert db.read_now(lambda c: pb.resume_target_on(c, people[-1], 'free-private')) is None
        assert db.write_now(lambda c: pb.release_on(c, owner, held.lease_id, at))
        resumed = db.write_now(lambda c: pb.resume_on(c, owner, 'free-private', at))
        assert resumed.account_id == held.account_id and resumed.owner_id == held.owner_id


async def test_free_http_entry_ticket_and_queue_exclusion(db, at):
    with clock.frozen(at):
        add_account(db, 'free-a', tier='free', purpose='free')
        app = build(db, origin='https://public.test', mirror_origin='https://mirror.test',
                    entry_key='synthetic', queue_enabled=True)
        async with AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as client:
            home = await client.get('/')
            assert '/enter/account/1' in home.text and '进入账号' in home.text
            assert '<option value="free">' not in home.text
            assert '满员不排队' in home.text
            assert (await client.post('/enter/free')).status_code == 403
            await client.post('/identity', headers={'origin':'https://public.test'})
            entered = await client.post('/enter/account/1', headers={'origin':'https://public.test'})
            assert entered.status_code == 303
            from urllib.parse import parse_qs, urlsplit
            ticket = parse_qs(urlsplit(entered.headers['location']).query)['t'][0]
            grant = await client.post('/internal/entry/consume', json={'ticket':ticket}, headers={'x-carpool-key':'synthetic'})
            assert grant.status_code == 200 and grant.json()['account_id'] == 'free-a'
            assert '继续使用' in (await client.get('/')).text
            assert (await client.post('/queue/join', json={'email':'a@example.test','tier':'free'}, headers={'origin':'https://public.test'})).status_code == 403


def test_schema31_preserves_live_leases_tasks_tickets_and_email_archive(tmp_path, monkeypatch, at):
    old = tmp_path / 'migrations'; old.mkdir()
    for source in db_module._MIGRATIONS.glob('*.sql'):
        if int(source.name.split('_')[0]) <= 30:
            (old/source.name).write_bytes(source.read_bytes())
    current = db_module._MIGRATIONS
    monkeypatch.setattr(db_module, '_MIGRATIONS', old)
    db = Db(tmp_path/'upgrade.sqlite3'); db.migrate()
    try:
        with clock.frozen(at):
            add_account(db, 'plus-a')
            token = db.write_now(lambda c: pb.create_visitor_on(c, at))
            lease = db.write_now(lambda c: pb.acquire_on(c, token, 'plus', at))
            db.write_now(lambda c: pb.start_task_on(c, lease.lease_id, 'running', 'chat', at))
            db.write_now(lambda c: c.execute('INSERT INTO pb_tickets VALUES (?,?,?,NULL)', ('ticket',lease.lease_id,at+60)))
            db.write_now(lambda c: public_queue.request_on(c, 'archive@example.test', 'plus', 'test', 'synthetic', at))
            archive_before = db.read_now(lambda c: [tuple(r) for r in c.execute('SELECT * FROM pb_email_archive')])
            # 加列会改变 `SELECT *` 的宽度（0043 给 pb_leases 加了 external）。
            # 这条测试要证明的是**已有列一个字都没变**，不是元组长度不变。
            columns = db.read_now(lambda c: len(c.execute('PRAGMA table_info(pb_leases)').fetchall()))
            before = db.read_now(lambda c: tuple(c.execute('SELECT * FROM pb_leases').fetchone()))
            monkeypatch.setattr(db_module, '_MIGRATIONS', current)
            db.migrate(); db.migrate()
            after = db.read_now(lambda c: tuple(c.execute('SELECT * FROM pb_leases').fetchone()))
            assert after[:columns] == before
            assert not db.read_now(lambda c: c.execute('PRAGMA foreign_key_check').fetchall())
            assert db.read_now(lambda c: c.execute('SELECT state FROM pb_tasks').fetchone()[0]) == 'running'
            assert db.read_now(lambda c: c.execute('SELECT count(*) FROM pb_tickets').fetchone()[0]) == 1
            assert db.read_now(lambda c: [tuple(r) for r in c.execute('SELECT * FROM pb_email_archive')]) == archive_before
            add_account(db, 'free-a', tier='free')
            assert db.write_now(lambda c: pb.acquire_on(c, token, 'free', at)).tier == 'free'
    finally:
        db.close()
