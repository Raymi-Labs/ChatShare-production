import pytest
from carpool.errors import SoldOut

from carpool import accounts, admin, allocate, entitlements, orders, serviceability
from tests.conftest import add_account, make_user
from tests.test_review_business import buy


@pytest.mark.parametrize('change',['renew','compensate'])
@pytest.mark.parametrize('same_second',[True,False])
def test_old_upgrade_quote_cannot_cover_extended_rights(db,at,change,same_second):
    add_account(db,'a'); user=make_user(db); first=buy(db,user,at)
    upgrade=db.write_now(lambda c:orders.create_upgrade_on(c,user,first.entitlement_id,at+1))
    when=at+1 if same_second else at+2
    if change=='renew': buy(db,user,when,'plus-5-90d','renew')
    else: db.write_now(lambda c:admin.compensate_on(c,first.entitlement_id,86400,'test','outage',when))
    before=db.read_now(lambda c:entitlements.get_on(c,first.entitlement_id))
    for _ in range(2):
        paid=db.write_now(lambda c:orders.pay_on(c,upgrade.order_id,'late-upgrade',upgrade.amount_minor,when))
        assert paid.status=='closed' and paid.refund_claimed_at
    after=db.read_now(lambda c:entitlements.get_on(c,first.entitlement_id))
    assert after==before and after.seats==5
    assert db.read_now(lambda c:c.execute('SELECT count(*) FROM payment_settlements').fetchone()[0])==1
    assert db.read_now(lambda c:c.execute("SELECT count(*) FROM ops_queue WHERE kind='payment_refund_required'").fetchone()[0])==1


@pytest.mark.parametrize('missing',['egress','profile','credentials'])
def test_unserviceable_account_never_sold(db,at,missing):
    add_account(db,'a',profile=missing!='profile',credentials=missing!='credentials')
    if missing=='egress':
        db.write_now(lambda c:c.execute("INSERT INTO egress(egress_id,state,created_at) VALUES('off','off',?)",(at,)))
        db.write_now(lambda c:c.execute("UPDATE accounts SET egress_id='off' WHERE account_id='a'"))
    assert db.read_now(lambda c:accounts.credentials_for_on(c,'a')) is None
    assert db.read_now(lambda c:allocate.seats_left_on(c,'plus',5))==0
    with pytest.raises(SoldOut): db.read_now(lambda c:allocate.pick_on(c,'plus',5))


def test_paid_reservation_that_loses_serviceability_enters_settlement(db,at):
    add_account(db,'a'); user=make_user(db)
    pending=db.write_now(lambda c:orders.create_on(c,user,'plus-5-30d',at))
    db.write_now(lambda c:c.execute("UPDATE accounts SET client_profile='' WHERE account_id='a'"))
    paid=db.write_now(lambda c:orders.pay_on(c,pending.order_id,'arrived',pending.amount_minor,at+1))
    assert paid.status=='closed' and not paid.hold_seat and not paid.hold_account_id
    assert db.read_now(lambda c:c.execute('SELECT count(*) FROM seat_bindings').fetchone()[0])==0
    assert db.read_now(lambda c:c.execute('SELECT state FROM payment_settlements').fetchone()[0])=='refund_required'


def test_400_account_inventory_has_constant_query_count(db):
    from carpool.identity import virtual_profile

    from carpool import clock
    from carpool import slot_observability as snapshots
    def seed(c):
        c.execute("INSERT INTO egress(egress_id,url,state,created_at,exit_ip,timezone) VALUES ('g-slot','socks5h://proxy.test:1080','active',0,'192.0.2.1','UTC')")
        for n in range(400):
            name='a'+str(n)
            accounts.add_on(c,name)
            c.execute("UPDATE accounts SET client_profile=?,slot_id='fixture-vm',egress_id='g-slot',"
                      "client_egress_id='g-slot',slot_state='ready' WHERE account_id=?",
                      (virtual_profile(name,'UTC').as_json(),name))
            accounts.put_credentials_on(c,name,session_token='synthetic')
        # A mapping alone is not sellable inventory: the shared slot needs a
        # fresh observation whose approved and observed egress agree.
        snapshots.save_on(c, snapshots.normalize(
            {'id':'fixture-vm','status':'running','schedulable':True,'timezone':'UTC'},
            proxy={'exit_ip':'192.0.2.1','timezone':'UTC'}),
            clock.now(), egress_id='g-slot', tiers=['plus'], chrome_ready=True)
    db.write_now(seed)
    def count(c):
        queries=[]; c.set_trace_callback(queries.append)
        snapshot=serviceability.inventory_on(c)
        values=[allocate.seats_left_on(c,tier,seats,snapshot=snapshot) for tier in ('plus','pro') for seats in (1,3,5)]
        c.set_trace_callback(None)
        assert values==[400,1200,2000,0,0,0]
        assert len(queries)==1
    db.read_now(count)
