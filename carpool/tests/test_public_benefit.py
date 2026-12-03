"""PB02/03/07/08/09/12: real SQLite, server clock, no upstream claims."""
from concurrent.futures import ThreadPoolExecutor

import pytest
from carpool.errors import Denied, SoldOut

from carpool import clock
from carpool import public_benefit as pb
from tests.conftest import add_public_account as add_account


@pytest.fixture
def pool(db, at):
    with clock.frozen(at):
        add_account(db, 'plus', at=at)
        add_account(db, 'pro', tier='pro', at=at)
        add_account(db, 'free', tier='free', at=at)
        yield db


def visitor(db):
    return db.write_now(lambda c: pb.create_visitor_on(c, clock.now()))


def enter(db, who, tier='plus', account_id=''):
    return db.write_now(lambda c: pb.acquire_on(c, who, tier, clock.now(), account_id=account_id))


def test_capacity_and_disabled_accounts(pool):
    cap = pb.SEATS_PER_ACCOUNT
    assert pool.read_now(pb.capacity_on) == {
        tier: {'total': cap, 'free': cap} for tier in ('free', 'plus', 'pro')}
    pool.write_now(lambda c: c.execute("UPDATE accounts SET status='paused' WHERE account_id='pro'"))
    assert pool.read_now(pb.capacity_on)['pro'] == {'total': 0, 'free': 0}
    assert enter(pool, visitor(pool), 'free').tier == 'free'
    with pytest.raises(Denied):
        enter(pool, visitor(pool), 'unknown')


def test_last_seat_race_and_idempotency(pool):
    people = [visitor(pool) for _ in range(30)]
    def attempt(who):
        try:
            return enter(pool, who)
        except SoldOut:
            return None
    with ThreadPoolExecutor(max_workers=16) as workers:
        results = list(workers.map(attempt, people))
    successes = [x for x in results if x]
    assert len(successes) == pb.SEATS_PER_ACCOUNT
    assert len({x.lease_id for x in successes}) == pb.SEATS_PER_ACCOUNT
    owner = people[results.index(successes[0])]
    with ThreadPoolExecutor(max_workers=8) as workers:
        repeated = list(workers.map(lambda _: enter(pool, owner), range(16)))
    assert {x.lease_id for x in repeated} == {successes[0].lease_id}
    assert pool.read_now(pb.capacity_on)['plus']['free'] == 0


@pytest.mark.parametrize('seconds,expected', [(899, 0), (900, 1), (901, 1)])
def test_actual_sweeper_boundaries_and_heartbeat(pool, seconds, expected):
    who = visitor(pool)
    enter(pool, who)
    clock.advance(seconds)
    # Resolving identity and reading capacity must not renew business activity.
    assert pool.read_now(lambda c: pb.resolve_visitor_on(c, who)) == who
    pool.read_now(pb.capacity_on)
    assert pool.write_now(lambda c: pb.sweep_on(c, clock.now())) == expected


def test_long_task_release_terminal_and_restart(pool):
    who = visitor(pool)
    lease = enter(pool, who)
    pool.write_now(lambda c: pb.start_task_on(c, lease.lease_id, 'task-a', 'research', clock.now()))
    clock.advance(3600)
    assert pool.write_now(lambda c: pb.sweep_on(c, clock.now())) == 0
    assert not pool.write_now(lambda c: pb.release_on(c, who, lease.lease_id, clock.now()))
    from carpool.db import Db
    restarted = Db(pool.path)
    try:
        assert restarted.write_now(lambda c: pb.sweep_on(c, clock.now())) == 0
        assert restarted.write_now(lambda c: pb.finish_task_on(c, lease.lease_id, 'task-a', 'completed', clock.now()))
        clock.advance(899)
        assert restarted.write_now(lambda c: pb.sweep_on(c, clock.now())) == 0
        # Replayed completion does not extend the idle deadline.
        assert not restarted.write_now(lambda c: pb.finish_task_on(c, lease.lease_id, 'task-a', 'completed', clock.now()))
        clock.advance(1)
        assert restarted.write_now(lambda c: pb.sweep_on(c, clock.now())) == 1
    finally:
        restarted.close()


def test_identity_and_history_survive_capacity_release(pool):
    who = visitor(pool)
    first = enter(pool, who)
    assert pool.write_now(lambda c: pb.release_on(c, who, first.lease_id, clock.now()))
    other = enter(pool, visitor(pool))
    again = enter(pool, who, account_id=first.account_id)
    assert first.binding_id == again.binding_id
    assert first.seat == again.seat
    assert other.seat != first.seat
    assert first.lease_id != again.lease_id
    assert not pool.write_now(lambda c: pb.release_on(c, 'unknown', again.lease_id, clock.now()))


def test_no_visitor_generation_quota_and_task_id_fencing(pool):
    lease = enter(pool, visitor(pool))
    for index in range(20):
        pool.write_now(lambda c: pb.start_task_on(c, lease.lease_id, f't-{index}', 'chat', clock.now()))
    other = enter(pool, visitor(pool))
    with pytest.raises(Denied):
        pool.write_now(lambda c: pb.start_task_on(c, other.lease_id, 't-0', 'chat', clock.now()))
    assert not pool.write_now(lambda c: pb.finish_task_on(c, other.lease_id, 't-0', 'completed', clock.now()))


def test_ticket_single_use_expiry_and_lease_revocation(pool):
    who = visitor(pool)
    lease = enter(pool, who)
    ticket = pool.write_now(lambda c: pb.issue_on(c, who, lease.lease_id, clock.now()))
    grant = pool.write_now(lambda c: pb.consume_on(c, ticket, clock.now()))
    assert grant.account_id == lease.account_id and grant.binding_id == lease.binding_id
    with pytest.raises(Denied):
        pool.write_now(lambda c: pb.consume_on(c, ticket, clock.now()))
    assert pool.read_now(lambda c: pb.validate_on(c, ticket, grant.account_id, grant.seat, grant.binding_id, clock.now()))
    assert not pool.read_now(lambda c: pb.validate_on(c, ticket, grant.account_id, 'pb-999', grant.binding_id, clock.now()))
    pool.write_now(lambda c: pb.release_on(c, who, lease.lease_id, clock.now()))
    assert not pool.read_now(lambda c: pb.validate_on(c, ticket, grant.account_id, grant.seat, grant.binding_id, clock.now()))
    again = enter(pool, who)
    expiring = pool.write_now(lambda c: pb.issue_on(c, who, again.lease_id, clock.now()))
    clock.advance(60)
    with pytest.raises(Denied):
        pool.write_now(lambda c: pb.consume_on(c, expiring, clock.now()))


def test_private_claims_survive_reentry_and_never_import_commercial_history(pool):
    who = visitor(pool)
    a, b = enter(pool, who), enter(pool, visitor(pool))
    assert pool.write_now(lambda c: pb.claim_on(c, a.account_id, a.seat, 'file-private', a.binding_id, clock.now()))
    assert not pool.write_now(lambda c: pb.claim_on(c, b.account_id, b.seat, 'file-private', b.binding_id, clock.now()))
    snapshot = pool.read_now(lambda c: pb.snapshot_on(c, a.account_id))
    assert snapshot['owned'] == {'file-private': a.seat+'@'+a.binding_id}
    pool.write_now(lambda c: pb.release_on(c, who, a.lease_id, clock.now()))
    assert a.seat not in pool.read_now(lambda c: pb.snapshot_on(c, a.account_id))['bindings']
    again = enter(pool, who, account_id=a.account_id)
    snapshot = pool.read_now(lambda c: pb.snapshot_on(c, a.account_id))
    assert snapshot['owned']['file-private'] == again.seat+'@'+again.binding_id


def test_foreground_activity_and_warning_use_server_clock(pool):
    who = visitor(pool); lease = enter(pool, who)
    ticket = pool.write_now(lambda c: pb.issue_on(c, who, lease.lease_id, clock.now()))
    pool.write_now(lambda c: pb.consume_on(c, ticket, clock.now()))
    def status(touch=False):
        return pool.write_now(lambda c: pb.activity_on(c, ticket, lease.account_id, lease.seat, lease.binding_id, clock.now(), touch=touch))
    clock.advance(599)
    assert status()['idle_seconds'] == 599
    clock.advance(1)
    assert status()['idle_seconds'] == 600
    assert status(True)['idle_seconds'] == 0
    clock.advance(899)
    assert pool.write_now(lambda c: pb.sweep_on(c, clock.now())) == 0
    assert status()['idle_seconds'] == 899
    clock.advance(1)
    with pytest.raises(Denied): status(True)
    assert pool.write_now(lambda c: pb.sweep_on(c, clock.now())) == 1
    with pytest.raises(Denied): status(True)


def test_activity_rejects_foreign_binding_and_preserves_running_tasks(pool):
    who = visitor(pool); lease = enter(pool, who)
    ticket = pool.write_now(lambda c: pb.issue_on(c, who, lease.lease_id, clock.now()))
    pool.write_now(lambda c: pb.consume_on(c, ticket, clock.now()))
    clock.advance(600)
    with pytest.raises(Denied):
        pool.write_now(lambda c: pb.activity_on(c, ticket, lease.account_id, 'pb-other', lease.binding_id, clock.now(), touch=True))
    pool.write_now(lambda c: pb.start_task_on(c, lease.lease_id, 'protected', 'chat', clock.now()))
    clock.advance(1000)
    result = pool.write_now(lambda c: pb.activity_on(c, ticket, lease.account_id, lease.seat, lease.binding_id, clock.now(), touch=False))
    assert result['running'] is True
    assert result['idle_seconds'] == 1000
    assert pool.write_now(lambda c: pb.sweep_on(c, clock.now())) == 0


@pytest.mark.parametrize('tier', ['free', 'plus', 'pro'])
def test_seat_cap_shrink_preserves_existing_leases(pool, monkeypatch, tier):
    with monkeypatch.context() as old:
        old.setattr(pb, 'SEATS_PER_ACCOUNT', 10)
        people = [visitor(pool) for _ in range(10)]
        leases = [enter(pool, person, tier) for person in people]
    cap = pb.SEATS_PER_ACCOUNT
    assert cap == 5
    newcomer = visitor(pool)
    for remaining in range(10, cap - 1, -1):
        assert pool.read_now(pb.capacity_on)[tier] == {'total': cap, 'free': 0}
        for i in range(remaining):
            assert enter(pool, people[i], tier).lease_id == leases[i].lease_id
        with pytest.raises(SoldOut):
            enter(pool, newcomer, tier)
        i = remaining - 1
        assert pool.write_now(lambda c: pb.release_on(c, people[i], leases[i].lease_id, clock.now()))
    assert pool.read_now(pb.capacity_on)[tier] == {'total': cap, 'free': 1}
    enter(pool, newcomer, tier)
    assert pool.read_now(pb.capacity_on)[tier] == {'total': cap, 'free': 0}
