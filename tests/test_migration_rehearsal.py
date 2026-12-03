"""Additional offline guardrails: refreshed digests cannot launder new writes."""
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest
from utils import migration_rehearsal as migration, store

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def report(db, tmp_path):
    store.create_user_with_trial('private@example.test', password_hash='secret-original', seed='private-seed',
                                 status='active', trial_tier='plus', trial_total=3)
    return migration.rehearse(store._db_path(), tmp_path/'offline', now=1_800_000_000)


def test_repeat_rehearsal_preserves_candidate_and_digest(report):
    manifest = json.loads((Path(report['candidate_path']).parent/migration.MANIFEST).read_text())
    again = migration.rehearse(manifest['source_path'], Path(report['candidate_path']).parent, now=1_800_000_000)
    assert again['status'] == 'ready'
    assert again['candidate_fingerprint'] == report['candidate_fingerprint']


def test_new_secret_write_cannot_be_approved_by_recomputing_digest(report):
    with closing(sqlite3.connect(report['candidate_path'])) as conn:
        conn.execute("UPDATE user_auth SET password_hash='secret-new'")
        conn.commit()
    fresh = migration.fingerprint(report['candidate_path'])
    assert fresh != report['candidate_fingerprint']
    assert migration.restore_snapshot(report['snapshot_path'], report['candidate_path'],
                                      expected_fingerprint=fresh)['status'] == 'new_writes'
    with pytest.raises(ValueError, match='new writes'):
        migration.migrate_copy(report['candidate_path'])
    assert migration.fingerprint(report['candidate_path']) == fresh


def test_tampered_snapshot_never_changes_candidate(report):
    with closing(sqlite3.connect(report['snapshot_path'])) as conn:
        conn.execute('PRAGMA user_version=99')
    before = migration.fingerprint(report['candidate_path'])
    with pytest.raises(ValueError, match='Snapshot content changed'):
        migration.restore_snapshot(report['snapshot_path'], report['candidate_path'], expected_fingerprint=before)
    assert migration.fingerprint(report['candidate_path']) == before


def test_database_fingerprint_changes_for_blob_schema_and_application_id(tmp_path):
    path = tmp_path/'digest.sqlite'
    with closing(sqlite3.connect(path)) as conn:
        conn.execute('CREATE TABLE values_table(value BLOB)')
        conn.execute('INSERT INTO values_table VALUES (?)', (b'private-one\x00',))
        conn.commit()
        previous = migration.fingerprint(path)
        for sql in ("UPDATE values_table SET value=X'0001'", 'PRAGMA application_id=23', 'CREATE INDEX value_index ON values_table(value)'):
            conn.execute(sql)
            conn.commit()
            current = migration.fingerprint(path)
            assert current != previous
            previous = current


def test_same_bytes_on_replaced_inode_are_not_the_registered_candidate(report):
    path = Path(report['candidate_path'])
    replacement = path.with_name('replacement.sqlite')
    with closing(sqlite3.connect(path)) as old, closing(sqlite3.connect(replacement)) as new:
        old.backup(new)
    os.replace(replacement, path)
    with pytest.raises(ValueError, match='identity changed'):
        migration.restore_snapshot(report['snapshot_path'], path, expected_fingerprint=report['candidate_fingerprint'])


def test_cli_replays_offline_source_from_another_working_directory(db, tmp_path):
    source = store._db_path()
    command = [sys.executable, str(ROOT/'scripts/rehearse_migration.py'), 'rehearse', source,
               str(tmp_path/'cli-offline'), '--now', '1800000000']
    for _ in range(2):
        result = subprocess.run(command, cwd=tmp_path, capture_output=True, text=True, timeout=30,
                                env={**os.environ, 'PYTHON_DOTENV_DISABLED':'1'})
        assert result.returncode == 0, result.stderr
        report = json.loads(result.stdout)
        assert report['status'] == 'ready' and report['idempotent']
        assert result.stderr == ''
    restored = subprocess.run([sys.executable, str(ROOT/'scripts/rehearse_migration.py'), 'restore',
        report['snapshot_path'], report['candidate_path'], '--expected-fingerprint', report['candidate_fingerprint']],
        cwd=tmp_path, capture_output=True, text=True, timeout=10)
    assert restored.returncode == 0 and json.loads(restored.stdout)['status'] == 'restored'
    assert migration.fingerprint(report['candidate_path']) == migration.fingerprint(report['snapshot_path'])


def test_inventory_understands_formal_seats_and_stable_history_owner(db):
    from gateway.chat_access import ChatAccess
    from utils import entitlement_store, seat_store
    now = 1_800_000_000
    email, seed, token = 'modern@example.test', 'modern-seed', 'modern-private-token'
    store.create_user_with_trial(email, password_hash='private', seed=seed, status='active',
                                 trial_tier='plus', trial_total=3)
    store.upsert_account(token, plan_type='plus', status='healthy')
    store.create_order('modern-order', email, 'plus-shared-1m', '39', currency='CNY')
    store.activate_order('modern-order', now+86400)
    eid = entitlement_store.sync_user_entitlements(email, now)['entitlements'][0]['entitlement_id']
    uid = store.get_user_auth(email)['user_id']
    aid = store.get_account(token)['account_id']
    owner = ChatAccess(uid,eid,'plus',aid,1).owner
    with closing(store._connect()) as conn:
        seat_store.bind(conn,eid,aid,'modern-order','shared')
        conn.execute('INSERT INTO conversations(conv_id,seed,account,title) VALUES (?,?,?,?)',
                     ('modern-history',owner,aid,'PRIVATE TITLE'))
    result, conflicts = migration._inventory(store._db_path(), now)
    assert not conflicts
    assert result['capacity']['active'] == result['ownership']['known_conversations'] == 1
    assert all(value not in json.dumps(result) for value in (email,seed,token,owner,'PRIVATE TITLE'))
