"""Rollback preparation preserves customer state and public-era credentials."""
import pytest
from carpool.db import Db
from carpool.public_environment import initialize
from carpool.public_freeze_cli import snapshot_freeze
from carpool.public_pool_transfer import prepare

from carpool import accounts, clock
from tests.conftest import add_public_account as add_account
from tests.conftest import make_user


def test_return_copy_keeps_commercial_ownership_and_new_credentials(db, at, tmp_path):
    from carpool.public_pool_return import prepare_return
    with clock.frozen(at):
        add_account(db, 'account')
        user = make_user(db)
        db.write_now(lambda c: c.execute('UPDATE accounts SET exclusive_user=?,note=?', (user, 'customer note')))
        frozen = tmp_path / 'frozen'
        snapshot_freeze(db.path, frozen, 'batch', at)
        root = tmp_path / 'public'
        public = Db(initialize(root, 'https://public.test', 'https://mirror.test'))
        public.migrate()
        prepare(frozen, root)
        try:
            public.write_now(lambda c: accounts.put_credentials_on(c, 'account', session_token='synthetic-new'))
            public.write_now(lambda c: c.execute('DELETE FROM account_credentials WHERE version=1'))
            public.write_now(lambda c: c.execute("INSERT INTO pb_visitors VALUES ('synthetic-visitor',?)", (at,)))
            result = prepare_return(frozen, root, tmp_path / 'returned')
            assert result['accounts'] == 1 and result['source_modified'] is False
            assert prepare_return(frozen, root, tmp_path / 'returned') == result
            returned = Db(tmp_path / 'returned' / 'commercial.sqlite3')
            try:
                assert returned.read_now(lambda c: c.execute('SELECT exclusive_user,note FROM accounts').fetchone())[:] == (user, 'customer note')
                assert returned.read_now(lambda c: c.execute('SELECT MAX(version) FROM account_credentials').fetchone()[0]) == 2
                assert returned.read_now(lambda c: c.execute('SELECT COUNT(*) FROM account_credentials').fetchone()[0]) == 1
                assert returned.read_now(lambda c: c.execute('SELECT COUNT(*) FROM pb_visitors').fetchone()[0]) == 0
                assert returned.read_now(lambda c: c.execute('SELECT COUNT(*) FROM users').fetchone()[0]) == 1
            finally:
                returned.close()
            assert db.read_now(lambda c: c.execute('SELECT MAX(version) FROM account_credentials').fetchone()[0]) == 1
            assert public.read_now(lambda c: c.execute('SELECT COUNT(*) FROM pb_visitors').fetchone()[0]) == 1
        finally:
            public.close()


def test_return_refuses_changed_account_inventory(db, at, tmp_path):
    from carpool.public_pool_return import prepare_return
    with clock.frozen(at):
        add_account(db, 'original')
        frozen = tmp_path / 'frozen'
        snapshot_freeze(db.path, frozen, 'batch', at)
        root = tmp_path / 'public'
        public = Db(initialize(root, 'https://public.test', 'https://mirror.test'))
        public.migrate()
        prepare(frozen, root)
        add_account(public, 'unexpected')
        public.close()
        with pytest.raises(ValueError, match='inventory'):
            prepare_return(frozen, root, tmp_path / 'returned')
        assert not (tmp_path / 'returned' / 'commercial.sqlite3').exists()
