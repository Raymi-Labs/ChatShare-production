"""PB14 transfers pool identity only, never customer content or queued work."""
import hashlib

import pytest
from carpool.db import Db
from carpool.public_environment import initialize
from carpool.public_freeze_cli import snapshot_freeze

from carpool import clock, orders
from carpool import public_benefit as pb
from tests.conftest import add_public_account as add_account
from tests.conftest import make_user


def test_pool_transfer_isolated_idempotent_and_preserves_new_public_data(db, at, tmp_path):
    from carpool.public_pool_transfer import prepare
    with clock.frozen(at):
        add_account(db, 'plus')
        add_account(db, 'free', tier='free')
        user = make_user(db)
        order = db.write_now(lambda c: orders.create_on(c, user, 'plus-3-30d', at=at))
        db.write_now(lambda c: orders.pay_on(c, order.order_id, 'synthetic', order.amount_minor, at=at))
        db.write_now(lambda c: c.execute('UPDATE accounts SET exclusive_user=?,note=? WHERE account_id=?', (user, 'private customer annotation', 'plus')))
        frozen = tmp_path / 'frozen'
        snapshot_freeze(db.path, frozen, 'batch', at)
        source = frozen / 'snapshot.sqlite3'
        digest = hashlib.sha256(source.read_bytes()).hexdigest()
        root = tmp_path / 'public'
        path = initialize(root, 'https://public.test', 'https://mirror.test')
        target = Db(path)
        target.migrate()
        target.close()
        result = prepare(frozen, root)
        assert result['accounts'] == 2
        assert result == prepare(frozen, root)
        target = Db(path)
        try:
            for table in ('users', 'orders', 'entitlements', 'conversations', 'slot_jobs', 'chrome_imports', 'jobs'):
                assert target.read_now(lambda c: c.execute('SELECT COUNT(*) FROM '+table).fetchone()[0]) == 0
            assert target.read_now(lambda c: c.execute('SELECT exclusive_user,note FROM accounts WHERE account_id="plus"').fetchone())[:] == (None, '')
            for table in ('account_credentials', 'egress', 'slot_snapshots'):
                assert target.read_now(lambda c: [tuple(r) for r in c.execute('SELECT * FROM '+table)]) == db.read_now(lambda c: [tuple(r) for r in c.execute('SELECT * FROM '+table)])
            token = target.write_now(lambda c: pb.create_visitor_on(c, at))
            lease = target.write_now(lambda c: pb.acquire_on(c, token, 'plus', at))
            target.write_now(lambda c: pb.claim_on(c, 'plus', lease.seat, 'new-public-chat', lease.binding_id, at))
            assert prepare(frozen, root) == result
            assert target.read_now(lambda c: c.execute('SELECT COUNT(*) FROM pb_content').fetchone()[0]) == 1
            assert hashlib.sha256(source.read_bytes()).hexdigest() == digest
            assert not target.read_now(lambda c: c.execute('PRAGMA foreign_key_check').fetchall())
        finally:
            target.close()
        assert path.stat().st_mode & 0o777 == 0o600


def test_pool_transfer_refuses_unmarked_or_nonempty_target(db, at, tmp_path):
    from carpool.public_pool_transfer import prepare
    frozen = tmp_path / 'frozen'
    snapshot_freeze(db.path, frozen, 'batch', at)
    with pytest.raises(ValueError):
        prepare(frozen, tmp_path)
    root = tmp_path / 'public'
    path = initialize(root, 'https://public.test', 'https://mirror.test')
    target = Db(path)
    target.migrate()
    with clock.frozen(at):
        add_account(target, 'existing')
    target.close()
    with pytest.raises(ValueError):
        prepare(frozen, root)


def test_pool_transfer_rolls_back_mid_copy_and_retries(db, at, tmp_path):
    import sqlite3

    from carpool.public_pool_transfer import prepare
    with clock.frozen(at):
        add_account(db, 'source')
    frozen = tmp_path / 'frozen'
    snapshot_freeze(db.path, frozen, 'batch', at)
    root = tmp_path / 'public'
    target = Db(initialize(root, 'https://public.test', 'https://mirror.test'))
    target.migrate()
    try:
        target.write_now(lambda c: c.execute("CREATE TRIGGER synthetic_failure BEFORE INSERT ON accounts BEGIN SELECT RAISE(ABORT,'synthetic'); END"))
        with pytest.raises(sqlite3.IntegrityError):
            prepare(frozen, root)
        for table in ('accounts', 'egress', 'slot_snapshots'):
            assert target.read_now(lambda c: c.execute('SELECT COUNT(*) FROM '+table).fetchone()[0]) == 0
        target.write_now(lambda c: c.execute('DROP TRIGGER synthetic_failure'))
        assert prepare(frozen, root)['accounts'] == 1
    finally:
        target.close()


def test_pool_transfer_refuses_pending_source_jobs(db, at, tmp_path):
    from carpool.public_pool_transfer import prepare
    db.write_now(lambda c: c.execute("INSERT INTO jobs(job_id,kind,created_at) VALUES ('pending','slot.sync',?)", (at,)))
    frozen = tmp_path / 'frozen'
    snapshot_freeze(db.path, frozen, 'batch', at)
    root = tmp_path / 'public'
    target = Db(initialize(root, 'https://public.test', 'https://mirror.test'))
    target.migrate()
    target.close()
    with pytest.raises(ValueError, match='unfinished pool work'):
        prepare(frozen, root)
