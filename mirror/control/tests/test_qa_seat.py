from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from mirror_control import access, clock, commerce, public_benefit, qa_seat, runtime
from mirror_control.errors import Denied, SoldOut

from tests.conftest import add_account


@pytest.fixture
def shared(db, at):
    with clock.frozen(at):
        aid = add_account(db)
        def seed(c):
            commerce.set_policy_on(c, aid, 'shared_3', at)
            c.execute("UPDATE accounts SET client_profile_source='linux-chrome' WHERE account_id=?", (aid,))
            c.execute("INSERT INTO account_health(account_id,state,checked_at) VALUES (?,'ok',?)", (aid, at))
            runtime.claim_on(c, aid, 'owner', 3600, at)
        db.write_now(seed)
        return aid


def open_seat(db, at, aid, run, owner='owner'):
    return db.write_now(lambda c: qa_seat.open_on(
        c, run_id=run, account_id=aid, instance_id=owner, at=at))


def purchase(db, at, subject):
    def apply(c):
        r = commerce.reserve_on(c, client_id='business', subject_ref=subject, tier='plus',
                                pool_policy='shared_3', duration_seconds=86400,
                                request_key='reserve:'+subject, at=at)
        return commerce.activate_on(c, client_id='business', reservation_id=r['reservation_id'],
                                    request_key='activate:'+subject, at=at)
    return db.write_now(apply)


def test_real_grant_validation_replay_and_close_leave_buyer_unchanged(db, at, shared):
    run = str(uuid4())
    buyer = purchase(db, at, 'existing')
    ticket = open_seat(db, at, shared, run)
    seat = db.write_now(lambda c: public_benefit.consume_on(c, ticket, at))
    buyer_ticket = db.write_now(lambda c: access.ticket_on(c, 'business', buyer['grant_id'], at))
    buyer_seat = db.write_now(lambda c: public_benefit.consume_on(c, buyer_ticket, at))
    assert seat.account_id == shared
    assert buyer_seat.account_id == shared
    assert seat.ends_at == at + qa_seat.TTL
    buyer_binding = db.read_now(lambda c: c.execute(
        'SELECT owner_id FROM pb_leases WHERE lease_id=?', (buyer['grant_id'],)).fetchone()[0])
    assert seat.seat != f'pb-{buyer_binding}'
    assert seat.binding_id != buyer_seat.binding_id
    for own, foreign, own_ticket in ((seat, buyer_seat, ticket), (buyer_seat, seat, buyer_ticket)):
        assert db.read_now(lambda c: public_benefit.validate_on(
            c, own_ticket, shared, own.seat, own.binding_id, at))
        assert not db.read_now(lambda c: public_benefit.validate_on(
            c, own_ticket, shared, foreign.seat, foreign.binding_id, at))
    with pytest.raises(Denied):
        db.write_now(lambda c: public_benefit.consume_on(c, ticket, at))
    second = open_seat(db, at+1, shared, run)
    assert second != ticket
    assert db.read_now(lambda c: commerce.occupied_on(c, shared, at)) == 2
    gid = db.read_now(lambda c: c.execute(
        'SELECT grant_id FROM access_grants WHERE client_id=?', (qa_seat.CLIENT,)).fetchone()[0])
    with pytest.raises(Denied):
        db.read_now(lambda c: access.get_on(c, 'business', gid))
    with pytest.raises(Denied, match='qa_run_active'):
        open_seat(db, at, shared, str(uuid4()))
    for _ in range(2):
        assert db.write_now(lambda c: qa_seat.close_on(c, run, at+2)) == {'state':'released'}
    assert not db.read_now(lambda c: public_benefit.validate_on(
        c, ticket, seat.account_id, seat.seat, seat.binding_id, at+2))
    assert db.read_now(lambda c: public_benefit.validate_on(
        c, buyer_ticket, shared, buyer_seat.seat, buyer_seat.binding_id, at+2))
    with pytest.raises(Denied):
        open_seat(db, at+3, shared, run)
    assert db.read_now(lambda c: commerce.occupied_on(c, shared, at+3)) == 1
    assert db.read_now(lambda c: commerce.grant_on(c, 'business', buyer['grant_id'])) == buyer
    assert db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) FROM audit_events WHERE action='qa_seat.close'").fetchone()[0]) == 1


@pytest.mark.parametrize('last_seat', ('reserved', 'public'))
def test_paid_and_other_capacity_prevents_borrowing(db, at, shared, last_seat):
    for subject in ('buyer1', 'buyer2'):
        purchase(db, at, subject)
    if last_seat == 'reserved':
        db.write_now(lambda c: commerce.reserve_on(
            c, client_id='business', subject_ref='buyer3', tier='plus', pool_policy='shared_3',
            duration_seconds=86400, request_key='last-seat', at=at))
    else:
        db.write_now(lambda c: c.execute(
            "INSERT INTO pool_leases(site,lease_id,request_id,account_id,seat,created_at,expires_at)"
            " VALUES ('public','lease','request',?,'public-seat',?,?)", (shared, at, at+120)))
    with pytest.raises(SoldOut):
        open_seat(db, at, shared, str(uuid4()))


def test_no_borrow_from_wrong_owner_or_unhealthy_runtime(db, at, shared):
    purchase(db, at, 'existing')
    with pytest.raises(Denied):
        open_seat(db, at, shared, str(uuid4()), 'other')
    db.write_now(lambda c: c.execute("UPDATE account_health SET state='session_dead'"))
    with pytest.raises(Denied):
        open_seat(db, at, shared, str(uuid4()))


def test_expiry_and_concurrent_test_runs(db, at, shared):
    with pytest.raises(Denied, match='qa_account_not_eligible'):
        open_seat(db, at, shared, str(uuid4()))
    purchase(db, at, 'existing')
    def try_open(_):
        run = str(uuid4())
        try:
            return run, open_seat(db, at, shared, run)
        except Denied:
            return None
    with ThreadPoolExecutor(2) as pool:
        accepted = [item for item in pool.map(try_open, range(2)) if item]
    assert len(accepted) == 1
    run, ticket = accepted[0]
    seat = db.write_now(lambda c: public_benefit.consume_on(c, ticket, at))
    assert not db.read_now(lambda c: public_benefit.validate_on(
        c, ticket, seat.account_id, seat.seat, seat.binding_id, at+qa_seat.TTL))
    with pytest.raises(Denied):
        open_seat(db, at+qa_seat.TTL, shared, run)
    assert db.read_now(lambda c: commerce.occupied_on(c, shared, at+qa_seat.TTL)) == 1


def test_managed_qa_lease_is_bound_and_cannot_mint_a_second_ticket(db, at, shared):
    from fastapi import HTTPException
    from mirror_control import management
    buyer = purchase(db, at, 'existing')
    run = str(uuid4())
    args = dict(run_id=run,account_id=shared,instance_id='owner',at=at,actor='admin:first',once=True)
    db.write_now(lambda c: qa_seat.open_on(c, **args))
    with pytest.raises(Denied,match='qa_offer_already_issued'):
        db.write_now(lambda c: qa_seat.open_on(c, **args))
    assert db.read_now(lambda c: qa_seat.status_on(c,run,at,actor='admin:other'))['state']=='not_found'
    assert db.write_now(lambda c: qa_seat.close_on(c,run,at,actor='admin:other'))['state']=='not_found'
    assert db.read_now(lambda c: qa_seat.status_on(c,run,at,actor='admin:first'))['state']=='held'
    gid = db.read_now(lambda c: qa_seat._find_on(c,qa_seat._run_ref(run))['lease_id'])
    with pytest.raises(HTTPException):
        db.read_now(lambda c: management.row_on(c,'access',gid))
    assert db.write_now(lambda c: qa_seat.close_on(c,run,at,actor='admin:first'))['state']=='released'
    assert db.read_now(lambda c: qa_seat.status_on(c,run,at,actor='admin:first'))['state']=='released'
    assert db.read_now(lambda c: commerce.grant_on(c,'business',buyer['grant_id']))==buyer


def test_support_binding_requires_commercial_seat_conversation_and_current_runtime(db, at, shared):
    from tests.test_runtime_owners import HEADERS, app_for

    buyer = purchase(db, at, 'existing')
    lease = db.read_now(lambda c: c.execute(
        'SELECT * FROM pb_leases WHERE lease_id=?', (buyer['grant_id'],)).fetchone())
    seat, binding = f'pb-{lease["owner_id"]}', f'b-{lease["owner_id"]}'
    db.write_now(lambda c: public_benefit.claim_on(c, shared, seat, 'case-chat', binding, at))
    target = {'account_id': shared, 'seat': seat, 'conversation': 'case-chat', 'instance_id': 'owner'}
    endpoint = '/internal/support-download/binding'
    with clock.frozen(at), app_for(db) as client:
        assert client.post(endpoint, json=target).status_code == 403
        for invalid in ({'seat': 'pb-999'}, {'conversation': 'other-chat'}, {'instance_id': 'candidate'}):
            assert client.post(endpoint, headers=HEADERS, json={**target, **invalid}).status_code == 403
        response = client.post(endpoint, headers=HEADERS, json=target)
        assert response.status_code == 200, response.text
        assert response.json() == {'binding_id': binding, 'lease_id': buyer['grant_id'],
                                   'ends_at': lease['expires_at']}
        assert db.read_now(lambda c: c.execute('SELECT COUNT(*) FROM pb_tickets').fetchone()[0]) == 0
        assert db.read_now(lambda c: dict(c.execute('SELECT * FROM pb_leases WHERE lease_id=?',
            (buyer['grant_id'],)).fetchone())) == dict(lease)
        db.write_now(lambda c: access.revoke_on(c, 'business', buyer['grant_id'], at))
        assert client.post(endpoint, headers=HEADERS, json=target).status_code == 403
