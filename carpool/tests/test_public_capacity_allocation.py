"""Busy-account entry regression; real SQLite and synthetic visitors/tasks."""
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, urlsplit

import pytest
from carpool.errors import SoldOut
from httpx import ASGITransport, AsyncClient

from carpool import clock
from carpool import public_benefit as pb
from carpool import public_queue as q
from tests.conftest import add_public_account as add_account


def enter(db, at, account=''):
    who = db.write_now(lambda c: pb.create_visitor_on(c, at))
    lease = db.write_now(lambda c: pb.acquire_on(c, who, 'plus', at, account_id=account))
    return who, lease


def busy_pool(db, at, count=pb.DEFAULT_ACCOUNT_LIMIT):
    add_account(db, 'a-busy', at=at)
    add_account(db, 'b-idle', at=at)
    who, lease = enter(db, at, 'a-busy')
    for n in range(count):
        db.write_now(lambda c: pb.start_task_on(c, lease.lease_id, f'task-{n}', 'chat', at))
    enter(db, at, 'b-idle')
    enter(db, at, 'b-idle')
    return who, lease


def test_new_visitor_avoids_saturated_account(db, at):
    with clock.frozen(at):
        busy_pool(db, at)
        who, lease = enter(db, at)
        assert lease.account_id == 'b-idle'
        ticket = db.write_now(lambda c: pb.issue_on(c, who, lease.lease_id, at))
        db.write_now(lambda c: pb.consume_on(c, ticket, at))
        assert db.write_now(lambda c: pb.admit_task_on(c, ticket, lease.account_id,
            lease.seat, lease.binding_id, 'first-message', 'chat', at, account_limit=4))


@pytest.mark.parametrize('limit,expected', [(2, 'a-busy'), (7, 'a-busy')])
async def test_http_entry_uses_configured_task_limit(db, at, limit, expected):
    from carpool.public_web import build
    with clock.frozen(at):
        busy_pool(db, at, count=2)
        app = build(db, origin='https://public.test', mirror_origin='https://mirror.test',
                    entry_key='test-key', account_limit=limit, queue_enabled=False)
        async with AsyncClient(transport=ASGITransport(app=app), base_url='https://public.test') as client:
            headers = {'origin': 'https://public.test'}
            await client.post('/identity', headers=headers)
            await client.get('/')
            response = await client.post('/enter/account/1', headers=headers)
            ticket = parse_qs(urlsplit(response.headers['location']).query)['t'][0]
            grant = db.write_now(lambda c: pb.consume_on(c, ticket, at))
            assert grant.account_id == expected


def test_held_and_history_leases_do_not_migrate(db, at):
    with clock.frozen(at):
        who, original = busy_pool(db, at)
        assert db.write_now(lambda c: pb.acquire_on(c, who, 'plus', at)) == original
        assert db.write_now(lambda c: pb.claim_on(c, original.account_id, original.seat,
                                               'own-history', original.binding_id, at))
        for n in range(pb.DEFAULT_ACCOUNT_LIMIT):
            db.write_now(lambda c: pb.finish_task_on(c, original.lease_id, f'task-{n}', 'completed', at))
        assert db.write_now(lambda c: pb.release_on(c, who, original.lease_id, at))
        _, other = enter(db, at, 'a-busy')
        for n in range(pb.DEFAULT_ACCOUNT_LIMIT):
            db.write_now(lambda c: pb.start_task_on(c, other.lease_id, f'other-{n}', 'chat', at))
        restored = db.write_now(lambda c: pb.resume_on(c, who, 'own-history', at))
        assert (restored.account_id, restored.owner_id) == (original.account_id, original.owner_id)


def test_all_busy_does_not_invalidate_seats_or_oversell(db, at):
    with clock.frozen(at):
        busy_pool(db, at)
        _, b = enter(db, at, 'b-idle')
        for n in range(pb.DEFAULT_ACCOUNT_LIMIT):
            db.write_now(lambda c: pb.start_task_on(c, b.lease_id, f'b-{n}', 'chat', at))
        def attempt(_):
            try:
                return enter(db, at)[1]
            except SoldOut:
                return None
        with ThreadPoolExecutor(max_workers=8) as workers:
            leases = [x for x in workers.map(attempt, range(30)) if x]
        # busy_pool 先占了 4 个位子（a-busy 1 个、b-idle 3 个），两辆车都能继续坐，
        # 所以剩下的位子会被坐满，而不是只卖 2 个。
        cap = pb.SEATS_PER_ACCOUNT
        assert len(leases) == 2 * cap - 4
        counts = db.read_now(lambda c: dict(c.execute(
            'SELECT account_id,count(*) FROM pb_leases WHERE released_at IS NULL GROUP BY account_id')))
        assert counts == {'a-busy': cap, 'b-idle': cap}


def test_queue_prefers_ready_account_and_keeps_reservation(db, at):
    with clock.frozen(at):
        busy_pool(db, at, count=2)
        db.write_now(lambda c: q.request_on(c, 'test@example.test', 'plus', 'test', 'key', at))
        id = db.read_now(lambda c: c.execute('SELECT id FROM pb_queue').fetchone()[0])
        db.write_now(lambda c: q.confirm_on(c, id, at))
        db.write_now(lambda c: q.reserve_on(c, at, account_limit=2))
        assert db.read_now(lambda c: c.execute('SELECT account_id FROM pb_queue').fetchone()[0]) == 'b-idle'
        b_id = db.read_now(lambda c: c.execute("SELECT lease_id FROM pb_leases WHERE account_id='b-idle' AND released_at IS NULL LIMIT 1").fetchone()[0])
        for n in range(pb.DEFAULT_ACCOUNT_LIMIT):
            db.write_now(lambda c: pb.start_task_on(c, b_id, f'b-{n}', 'chat', at))
        who = db.write_now(lambda c: pb.create_visitor_on(c, at))
        ticket = db.write_now(lambda c: q.claim_on(c, id, who, at))
        assert db.write_now(lambda c: pb.consume_on(c, ticket, at)).account_id == 'b-idle'


async def test_queue_tick_uses_custom_task_capacity(db, at):
    with clock.frozen(at):
        busy_pool(db, at, count=2)
        db.write_now(lambda c: q.request_on(c, 'tick@example.test', 'plus', 'tick', 'key', at))
        id = db.read_now(lambda c: c.execute('SELECT id FROM pb_queue').fetchone()[0])
        db.write_now(lambda c: q.confirm_on(c, id, at))
        sent = []
        async def send(*args, **kwargs):
            sent.append(args)
        await q.tick(db, 'https://public.test', 'key', send, account_limit=2)
        assert len(sent) == 1
        assert db.read_now(lambda c: c.execute('SELECT account_id FROM pb_queue').fetchone()[0]) == 'b-idle'
