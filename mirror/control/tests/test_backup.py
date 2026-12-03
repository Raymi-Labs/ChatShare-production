import sqlite3

from mirror_control import backup, clock

from tests.conftest import add_account
from tests.seed import grant_lease


def test_independent_snapshot_restore_and_corruption(db,at,tmp_path):
    with clock.frozen(at):
        add_account(db)
        grant_lease(db,at)
    target=backup.backup_to(db.path,tmp_path/'backups')
    assert backup.drill(db.path,tmp_path/'backups')[0]
    with sqlite3.connect(target) as c:
        c.execute('DELETE FROM access_grants')
    assert not backup.drill(db.path,tmp_path/'backups')[0]


def test_retention_removes_matching_manifest_only(db, tmp_path, monkeypatch):
    directory = tmp_path / 'backups'
    for day in (1, 2, 3):
        monkeypatch.setattr(backup, '_stamp', lambda day=day: f'202610{day:02}-000000')
        backup.backup_to(db.path, directory, keep=2)
    assert sorted(p.name for p in directory.glob('*.db')) == [
        'mirror-20261002-000000.db', 'mirror-20261003-000000.db']
    assert sorted(p.name for p in directory.glob('*.manifest.json')) == [
        'mirror-20261002-000000.manifest.json', 'mirror-20261003-000000.manifest.json']
    assert backup.drill(db.path, directory)[0]
