"""PB13 isolated snapshot tool never changes its source database."""
from carpool import clock, orders
from tests.conftest import add_public_account as add_account
from tests.conftest import make_user


def test_snapshot_freeze_is_repeatable_and_source_unchanged(db, at, tmp_path):
    from carpool.public_freeze_cli import snapshot_freeze
    with clock.frozen(at):
        add_account(db)
        user = make_user(db)
        order = db.write_now(lambda c: orders.create_on(c, user, 'plus-3-30d', at=at))
        db.write_now(lambda c: orders.pay_on(c, order.order_id, 'synthetic-pay', order.amount_minor, at=at))
        before = db.read_now(lambda c: [tuple(r) for r in c.execute('SELECT * FROM entitlements')])
        destination = tmp_path / 'freeze'
        result = snapshot_freeze(db.path, destination, 'synthetic-batch', at + 10)
        assert result['count'] == 1
        assert result['remaining_seconds'] == 30 * 86400 - 10
        assert result == snapshot_freeze(db.path, destination, 'synthetic-batch', at + 10)
        assert before == db.read_now(lambda c: [tuple(r) for r in c.execute('SELECT * FROM entitlements')])
        assert db.read_now(lambda c: c.execute('SELECT COUNT(*) FROM pb_freeze_batches').fetchone()[0]) == 0
        assert (destination / 'snapshot.sqlite3').stat().st_mode & 0o777 == 0o600
        import pytest
        with pytest.raises(ValueError):
            snapshot_freeze(db.path, destination, 'synthetic-batch', at + 11)


def test_restore_rehearsal_never_changes_frozen_snapshot(db, at, tmp_path):
    import hashlib

    from carpool.public_freeze_cli import rehearse_restore, snapshot_freeze
    destination = tmp_path / 'frozen'
    snapshot_freeze(db.path, destination, 'empty-synthetic', at)
    source = destination / 'snapshot.sqlite3'
    before = hashlib.sha256(source.read_bytes()).hexdigest()
    answer = rehearse_restore(destination, at+86400)
    assert answer['rehearsal'] and not answer['source_modified'] and answer['count'] == 0
    assert answer == rehearse_restore(destination, at+86400)
    assert before == hashlib.sha256(source.read_bytes()).hexdigest()
