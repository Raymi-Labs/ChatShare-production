import pytest
from carpool.errors import Denied, NotFound, SoldOut

from carpool import (
    accounts,
    admin,
    clock,
    config,
    entitlements,
    entry,
    orders,
    seats,
    sessions,
)
from tests.conftest import add_account, make_user


def buy(db, user, at, offer='plus-5-30d', txn='initial'):
    order = db.write_now(lambda c: orders.create_on(c, user, offer, at))
    db.write_now(lambda c: orders.pay_on(c, order.order_id, txn, order.amount_minor, at))
    return db.read_now(lambda c: orders.get_on(c, order.order_id))


def upgrade(db, user, ent, at):
    order = db.write_now(lambda c: orders.create_upgrade_on(c, user, ent, at))
    db.write_now(lambda c: orders.pay_on(c, order.order_id, 'upgrade', order.amount_minor, at))
    return order


def test_old_cheap_renewal_fulfils_original_product(db, at):
    add_account(db, 'a'); add_account(db, 'b')
    user = make_user(db)
    initial = buy(db, user, at)
    pending = db.write_now(lambda c: orders.create_on(c, user, 'plus-5-30d', at+1))
    upgrade(db, user, initial.entitlement_id, at+2)
    before = db.read_now(lambda c: entitlements.get_on(c, initial.entitlement_id))
    db.write_now(lambda c: orders.pay_on(c, pending.order_id, 'cheap', pending.amount_minor, at+3))
    after = db.read_now(lambda c: entitlements.get_on(c, initial.entitlement_id))
    fulfilled = db.read_now(lambda c: orders.get_on(c, pending.order_id))
    assert after.seats == 1 and after.ends_at == before.ends_at
    assert fulfilled.entitlement_id != initial.entitlement_id
    assert db.read_now(lambda c: entitlements.get_on(c, fulfilled.entitlement_id)).seats == 5


@pytest.mark.parametrize('days', [7, 30, 90])
def test_upgrade_preserves_retention_and_refund_restores_plan(db, at, days):
    add_account(db, 'a')
    user = make_user(db)
    initial = buy(db, user, at, f'plus-5-{days}d')
    before = db.read_now(lambda c: entitlements.get_on(c, initial.entitlement_id))
    upgraded = upgrade(db, user, initial.entitlement_id, at+1)
    after = db.read_now(lambda c: entitlements.get_on(c, initial.entitlement_id))
    assert after.retained_until == before.retained_until
    db.write_now(lambda c: orders.refund_on(c, upgraded.order_id, at+2))
    db.write_now(lambda c: orders.refund_on(c, upgraded.order_id, at+3))
    after = db.read_now(lambda c: entitlements.get_on(c, initial.entitlement_id))
    assert after.seats == 5
    assert db.read_now(lambda c: accounts.get_on(c, 'a'))['exclusive_user'] is None


def test_upgrade_refund_with_later_payment_requires_settlement(db, at):
    add_account(db, 'a')
    user = make_user(db)
    initial = buy(db, user, at)
    upgraded = upgrade(db, user, initial.entitlement_id, at+1)
    buy(db, user, at+2, 'plus-1-30d', 'renew')
    with pytest.raises(Denied):
        db.write_now(lambda c: orders.refund_on(c, upgraded.order_id, at+3))
    assert not db.read_now(lambda c: orders.get_on(c, upgraded.order_id)).refunded_at


def test_exclusive_release_returns_inventory_and_records_outbox(db, at):
    add_account(db, 'a')
    user = make_user(db)
    order = buy(db, user, at, 'plus-1-30d')
    binding = db.write_now(lambda c: seats.release_on(c, order.entitlement_id, at+1))
    assert db.read_now(lambda c: accounts.get_on(c, 'a'))['exclusive_user'] is None
    event = db.read_now(lambda c: c.execute('SELECT * FROM mirror_outbox').fetchone())
    assert event['binding_id'] == binding.binding_id


def test_exclusive_inventory_returns_after_last_hold_expires(db, at):
    add_account(db, 'a'); add_account(db, 'b')
    user = make_user(db)
    order = buy(db, user, at, 'plus-1-30d')
    other = make_user(db, 'other@example.test')
    pending = db.write_now(lambda c: orders.create_on(c, other, 'plus-5-30d', at))
    # A retained reservation must fence inventory until it is closed.
    db.write_now(lambda c: c.execute("UPDATE orders SET hold_account_id='a',hold_seat='seat-2' WHERE order_id=?", (pending.order_id,)))
    db.write_now(lambda c: seats.release_on(c, order.entitlement_id, at+1))
    assert db.read_now(lambda c: accounts.get_on(c, 'a'))['exclusive_user'] == user
    db.write_now(lambda c: orders.close_expired_on(c, at+orders.PENDING_SECONDS+1))
    assert db.read_now(lambda c: accounts.get_on(c, 'a'))['exclusive_user'] is None


@pytest.mark.parametrize('capacity', [True, False])
def test_compensation_reallocates_or_rolls_back(db, at, capacity):
    add_account(db, 'a')
    user = make_user(db)
    order = buy(db, user, at)
    later = at+40*clock.DAY
    db.write_now(lambda c: entitlements.settle_expiries_on(c, later))
    if not capacity:
        db.write_now(lambda c: admin.set_account_state_on(c, 'a', 'off', 'operator', later))
    if capacity:
        db.write_now(lambda c: admin.compensate_on(c, order.entitlement_id, 20*clock.DAY, 'outage', 'operator', later))
        assert db.read_now(lambda c: seats.seat_on(c, order.entitlement_id))
    else:
        with pytest.raises(SoldOut):
            db.write_now(lambda c: admin.compensate_on(c, order.entitlement_id, 20*clock.DAY, 'outage', 'operator', later))
        assert db.read_now(lambda c: c.execute('SELECT COUNT(*) FROM compensations').fetchone()[0]) == 0


def test_revoke_disables_unredeemed_and_active_grants(db, at):
    add_account(db, 'a')
    user = make_user(db)
    buy(db, user, at)
    first = db.write_now(lambda c: entry.issue_on(c, user, at+1))
    grant = db.write_now(lambda c: entry.consume_on(c, first, at+2))
    unused = db.write_now(lambda c: entry.issue_on(c, user, at+3))
    assert db.read_now(lambda c: entry.validate_on(c, first, grant.account_id, grant.seat, grant.binding_id, at+4))
    db.write_now(lambda c: sessions.revoke_all_on(c, user, at+5, 'banned'))
    with pytest.raises(NotFound):
        db.write_now(lambda c: entry.consume_on(c, unused, at+6))
    assert not db.read_now(lambda c: entry.validate_on(c, first, grant.account_id, grant.seat, grant.binding_id, at+6))


def test_manual_payment_keys_are_per_order_and_idempotent(db, at):
    add_account(db, 'a')
    users = [make_user(db, f'u{i}@example.com') for i in range(2)]
    for user in users:
        order = db.write_now(lambda c: orders.create_on(c, user, 'plus-5-30d', at))
        db.write_now(lambda c: admin.mark_paid_on(c, order.order_id, 'operator', at))
        db.write_now(lambda c: admin.mark_paid_on(c, order.order_id, 'operator', at+1))
    assert db.read_now(lambda c: c.execute("SELECT COUNT(*) FROM orders WHERE status='paid'").fetchone()[0]) == 2


def test_mock_requires_explicit_local_mode(monkeypatch):
    for name in ['CARPOOL_EPAY_GATEWAY', 'CARPOOL_EPAY_KEY', 'CARPOOL_ALLOW_MOCK_PAY', 'CARPOOL_ENV']:
        monkeypatch.delenv(name, raising=False)
    assert not config.load().allow_mock_pay
    monkeypatch.setenv('CARPOOL_ALLOW_MOCK_PAY', '1')
    assert not config.load().allow_mock_pay
    monkeypatch.setenv('CARPOOL_ENV', 'local')
    assert config.load().allow_mock_pay


def test_credentials_require_identity_and_enabled_egress(db):
    add_account(db, 'a')
    db.write_now(lambda c: accounts.put_credentials_on(c, 'a', session_token='synthetic'))
    assert db.read_now(lambda c: accounts.credentials_for_on(c, 'a'))
    db.write_now(lambda c: c.execute("UPDATE accounts SET client_profile='' WHERE account_id='a'"))
    assert db.read_now(lambda c: accounts.credentials_for_on(c, 'a')) is None


def test_egress_off_revokes_grant_and_advances_serving_revision(db, at):
    add_account(db, 'a')
    user = make_user(db)
    buy(db, user, at)
    db.write_now(lambda c: accounts.put_credentials_on(c, 'a', session_token='synthetic'))
    egress = db.write_now(lambda c: admin.add_egress_on(c, 'socks5h://127.0.0.1:1080', 'test', 1, 'operator', at))
    db.write_now(lambda c: c.execute('UPDATE accounts SET egress_id=? WHERE account_id=?', (egress, 'a')))
    ticket = db.write_now(lambda c: entry.issue_on(c, user, at+1))
    grant = db.write_now(lambda c: entry.consume_on(c, ticket, at+2))
    before = db.read_now(lambda c: accounts.get_on(c, 'a'))['serving_revision']
    def valid(c):
        return entry.validate_on(c, ticket, grant.account_id, grant.seat, grant.binding_id, at+3)
    assert db.read_now(valid)
    db.write_now(lambda c: admin.set_egress_state_on(c, egress, 'off', 'operator', at+3))
    assert db.read_now(lambda c: accounts.get_on(c, 'a'))['serving_revision'] > before
    assert db.read_now(lambda c: accounts.credentials_for_on(c, 'a')) is None
    assert not db.read_now(valid)
    db.write_now(lambda c: admin.set_egress_state_on(c, egress, 'active', 'operator', at+4))
    assert db.read_now(valid)
