"""PB13: synthetic ledger freeze is atomic, idempotent, and content preserving."""
import pytest

from carpool import clock, orders
from carpool import public_freeze as freeze
from tests.conftest import add_public_account as add_account
from tests.conftest import make_user


def test_freeze_is_idempotent_with_boundary_and_rollback(db, at):
    with clock.frozen(at):
        add_account(db)
        user = make_user(db)
        order = db.write_now(lambda c: orders.create_on(c, user, 'plus-3-30d', at=at))
        db.write_now(lambda c: orders.pay_on(c, order.order_id, 'fixture-payment', order.amount_minor, at=at))
        before = db.read_now(lambda c: [tuple(r) for r in c.execute('SELECT * FROM orders')])
        t0 = at + 899
        preview = db.read_now(lambda c: freeze.preview_on(c, t0))
        assert preview['count'] == 1
        with pytest.raises(RuntimeError):
            def interrupted(c):
                freeze.freeze_on(c, 'batch', t0)
                raise RuntimeError('injected interruption')
            db.write_now(interrupted)
        assert db.read_now(lambda c: c.execute('SELECT COUNT(*) FROM pb_freeze_batches').fetchone()[0]) == 0
        first = db.write_now(lambda c: freeze.freeze_on(c, 'batch', t0))
        assert first == db.write_now(lambda c: freeze.freeze_on(c, 'batch', t0))
        with pytest.raises(ValueError):
            db.write_now(lambda c: freeze.freeze_on(c, 'batch', t0+1))
        assert before == db.read_now(lambda c: [tuple(r) for r in c.execute('SELECT * FROM orders')])
        assert first['remaining_seconds'] == 30*86400-899
        assert db.read_now(lambda c: freeze.preview_on(c, at + 30*86400))['count'] == 0


def test_synthetic_restore_preserves_frozen_duration_and_rejects_drift(db, at):
    with clock.frozen(at):
        add_account(db)
        user = make_user(db)
        order = db.write_now(lambda c: orders.create_on(c, user, 'plus-3-30d', at=at))
        db.write_now(lambda c: orders.pay_on(c, order.order_id, 'fixture-restore', order.amount_minor, at=at))
        before_orders = db.read_now(lambda c: [tuple(r) for r in c.execute('SELECT * FROM orders')])
        t0 = at + 900
        db.write_now(lambda c: freeze.freeze_on(c, 'batch', t0))
        resumed = at + 60*86400
        with pytest.raises(RuntimeError):
            def interrupted(c):
                freeze.restore_on(c, 'batch', resumed)
                raise RuntimeError('injected interruption')
            db.write_now(interrupted)
        assert db.read_now(lambda c: c.execute('SELECT ends_at FROM entitlements').fetchone()[0]) == at + 30*86400
        with pytest.raises(ValueError):
            def changed_snapshot(c):
                c.execute('UPDATE pb_frozen_entitlements SET original_ends_at=original_ends_at+1')
                c.execute('UPDATE entitlements SET ends_at=ends_at+1')
                freeze.restore_on(c, 'batch', resumed)
            db.write_now(changed_snapshot)
        result = db.write_now(lambda c: freeze.restore_on(c, 'batch', resumed))
        assert result['count'] == 1
        assert db.read_now(lambda c: c.execute('SELECT ends_at FROM entitlements').fetchone()[0]) == resumed + 30*86400 - 900
        assert result == db.write_now(lambda c: freeze.restore_on(c, 'batch', resumed))
        with pytest.raises(ValueError):
            db.write_now(lambda c: freeze.restore_on(c, 'batch', resumed+1))
        assert before_orders == db.read_now(lambda c: [tuple(r) for r in c.execute('SELECT * FROM orders')])
        db.write_now(lambda c: c.execute('UPDATE entitlements SET ends_at=ends_at+1'))
        with pytest.raises(ValueError):
            db.write_now(lambda c: freeze.restore_on(c, 'batch', resumed))
