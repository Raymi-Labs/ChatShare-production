"""Real order, entitlement and reservation paths for Review 3."""
import pytest
from carpool.errors import SoldOut

from carpool import admin, allocate, clock, entitlements, offers, orders, seats
from tests.conftest import add_account, make_user

D = clock.DAY


def setup(db):
    db.write_now(offers.sync_on)
    add_account(db,'a')
    return make_user(db)


def buy(db,user,at,txn):
    order=db.write_now(lambda c:orders.create_on(c,user,'plus-5-7d',at))
    return db.write_now(lambda c:orders.pay_on(c,order.order_id,txn,order.amount_minor,at))


@pytest.mark.parametrize('renew_day,delta,expected', [(2,1,15),(10,1,17),(10,-1,17),(2,-1,13)])
def test_compensation_is_consumed_in_its_original_period(db,at,renew_day,delta,expected):
    user=setup(db)
    first=buy(db,user,at,'initial')
    db.write_now(lambda c:admin.compensate_on(c,first.entitlement_id,delta*D,'outage','operator',at+D))
    renewed=buy(db,user,at+renew_day*D,'renewal')
    ent=db.read_now(lambda c:entitlements.get_on(c,renewed.entitlement_id))
    assert ent.ends_at==at+expected*D


def test_same_second_event_sequence_survives_refund_replay(db,at):
    user=setup(db); first=buy(db,user,at,'initial')
    # Negative adjustment belongs to the old cycle even when renewal shares its second.
    db.write_now(lambda c:admin.compensate_on(c,first.entitlement_id,-D,'adjustment','operator',at+10*D))
    renewed=buy(db,user,at+10*D,'renewal')
    assert db.read_now(lambda c:entitlements.replay_on(c,first.entitlement_id))[0]==at+17*D
    db.write_now(lambda c:orders.refund_on(c,renewed.order_id,at+10*D+1))
    assert db.read_now(lambda c:entitlements.replay_on(c,first.entitlement_id))[0]==at+6*D
    db.write_now(lambda c:orders.refund_on(c,first.order_id,at+10*D+2))
    assert db.read_now(lambda c:entitlements.replay_on(c,first.entitlement_id))==(0,0)


@pytest.mark.parametrize('other_paid',[False,True])
def test_in_place_quote_protects_capacity_from_other_orders(db,at,other_paid):
    user=setup(db); first=buy(db,user,at,'initial')
    quote=db.write_now(lambda c:orders.create_upgrade_on(c,user,first.entitlement_id,at+1))
    other=make_user(db,'other@example.test')
    assert db.read_now(lambda c:allocate.seats_left_on(c,'plus',5))==0
    with pytest.raises(SoldOut):
        candidate=db.write_now(lambda c:orders.create_on(c,other,'plus-5-7d',at+2))
        if other_paid:
            db.write_now(lambda c:orders.pay_on(c,candidate.order_id,'other',candidate.amount_minor,at+2))
    paid=db.write_now(lambda c:orders.pay_on(c,quote.order_id,'upgrade',quote.amount_minor,at+3))
    assert paid.status=='paid'
    assert db.read_now(lambda c:entitlements.get_on(c,first.entitlement_id)).seats==1


def test_pending_passenger_before_upgrade_requires_backing_capacity(db,at):
    user=setup(db); first=buy(db,user,at,'initial')
    other=make_user(db,'other@example.test')
    db.write_now(lambda c:orders.create_on(c,other,'plus-5-7d',at+1))
    with pytest.raises(SoldOut):
        db.write_now(lambda c:orders.create_upgrade_on(c,user,first.entitlement_id,at+2))


def test_expired_upgrade_capacity_race_becomes_durable_settlement(db,at):
    user=setup(db); first=buy(db,user,at,'initial')
    quote=db.write_now(lambda c:orders.create_upgrade_on(c,user,first.entitlement_id,at+1))
    db.write_now(lambda c:orders.close_expired_on(c,at+1000))
    other=make_user(db,'other@example.test'); buy(db,other,at+1001,'other')
    result=db.write_now(lambda c:orders.pay_on(c,quote.order_id,'late-upgrade',quote.amount_minor,at+1002))
    assert result.status=='closed' and result.refund_claimed_at
    assert db.read_now(lambda c:entitlements.get_on(c,first.entitlement_id)).seats==5
    assert db.read_now(lambda c:c.execute('SELECT COUNT(*) FROM payment_settlements').fetchone()[0])==1


def test_settlement_refund_is_audited_idempotent_and_does_not_replay_rights(db,at):
    user=setup(db); first=buy(db,user,at,'initial')
    quote=db.write_now(lambda c:orders.create_upgrade_on(c,user,first.entitlement_id,at+1))
    db.write_now(lambda c:admin.compensate_on(c,first.entitlement_id,D,'outage','operator',at+2))
    before=db.read_now(lambda c:entitlements.get_on(c,first.entitlement_id))
    for _ in range(2):
        db.write_now(lambda c:orders.pay_on(c,quote.order_id,'stale-payment',quote.amount_minor,at+3))
    for _ in range(2):
        result=db.write_now(lambda c:orders.complete_settlement_on(c,quote.order_id,quote.amount_minor,'operator',at+4))
    assert result.refunded_at==at+4 and result.refund_state=='refunded'
    assert db.read_now(lambda c:entitlements.get_on(c,first.entitlement_id))==before
    row=db.read_now(lambda c:c.execute('SELECT * FROM payment_settlements').fetchone())
    assert row['state']=='refunded' and row['completed_by']=='operator' and row['refunded_minor']==quote.amount_minor
    assert not db.read_now(lambda c:c.execute("SELECT 1 FROM ops_queue WHERE state='open' AND kind='payment_refund_required'").fetchone())
    assert db.read_now(lambda c:c.execute("SELECT COUNT(*) FROM audit_events WHERE action='payment.settlement_refunded'").fetchone()[0])==1
    assert db.write_now(lambda c:orders.pay_on(c,quote.order_id,'stale-payment',quote.amount_minor,at+5)).refunded_at==at+4


def test_expired_renewal_fulfils_its_exact_reservation(db,at):
    user=setup(db); first=buy(db,user,at,'initial')
    db.write_now(lambda c:entitlements.settle_expiries_on(c,at+10*D))
    quote=db.write_now(lambda c:orders.create_on(c,user,'plus-5-7d',at+10*D))
    db.write_now(lambda c:admin.set_account_state_on(c,'a','off','operator',at+10*D))
    add_account(db,'b'); other=make_user(db,'other@example.test'); buy(db,other,at+10*D,'other')
    db.write_now(lambda c:admin.set_account_state_on(c,'a','active','operator',at+10*D))
    db.write_now(lambda c:orders.pay_on(c,quote.order_id,'renewal',quote.amount_minor,at+10*D+1))
    actual=db.read_now(lambda c:seats.seat_on(c,first.entitlement_id))
    assert (actual.account_id,actual.seat)==(quote.hold_account_id,quote.hold_seat)
