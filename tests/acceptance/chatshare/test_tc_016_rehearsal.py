"""TC-016 offline rehearsal: real WAL snapshot, migration and bounded rollback.

No production source, network or payment provider. Private candidate SQLite is
inspected directly; reports may contain only local IDs, counts and conflict
codes. A repeated migration must preserve IDs, not merely repeat row counts.
"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import importlib
import json
from pathlib import Path
import sqlite3
import stat
import threading
import time

import pytest

from utils import configs, store

NOW = 1_800_000_000
DAY = 86400
TOKEN = 'sess-private-migration-token'
EMAIL = 'migration-private@example.test'
SEED = 'private-migration-seed'
BODY = 'PRIVATE CONVERSATION TITLE'


def api():
    spec = importlib.util.find_spec('utils.migration_rehearsal')
    assert spec is not None, 'TC-016 requires the approved offline migration_rehearsal seam'
    module = importlib.import_module('utils.migration_rehearsal')
    for name in ('rehearse', 'migrate_copy', 'fingerprint', 'restore_snapshot'):
        assert callable(getattr(module, name, None)), 'Missing rehearsal function: ' + name
    return module


@pytest.fixture
def source(tmp_path, monkeypatch):
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    monkeypatch.setattr(time, 'time', lambda: NOW)
    path = tmp_path / 'private-source.sqlite'
    conn = sqlite3.connect(path)
    conn.execute('PRAGMA journal_mode=WAL')
    conn.execute('PRAGMA wal_autocheckpoint=0')
    conn.executescript('''
        CREATE TABLE accounts(token TEXT PRIMARY KEY,token_type TEXT,plan_type TEXT,real_email TEXT,
            nickname TEXT,status TEXT NOT NULL DEFAULT 'healthy',proxy_name TEXT,proxy_url TEXT,
            group_name TEXT,impersonate TEXT,user_agent TEXT,note TEXT,refresh_info TEXT,fingerprint TEXT,
            last_health_check INTEGER,created_at INTEGER,updated_at INTEGER);
        CREATE TABLE users(seed TEXT PRIMARY KEY,plan_type TEXT,current_account TEXT,
            status TEXT NOT NULL DEFAULT 'active',created_at INTEGER,updated_at INTEGER);
        CREATE TABLE user_auth(email TEXT PRIMARY KEY,password_hash TEXT,seed TEXT,tier_id TEXT,
            status TEXT NOT NULL DEFAULT 'active',pw_version INTEGER NOT NULL DEFAULT 1,created_at INTEGER,updated_at INTEGER);
        CREATE TABLE orders(order_id TEXT PRIMARY KEY,email TEXT,tier_id TEXT,amount TEXT,
            status TEXT NOT NULL DEFAULT 'pending',expires_at INTEGER,created_at INTEGER,updated_at INTEGER,
            currency TEXT,payment_provider TEXT,payment_method TEXT);
        CREATE TABLE trial_grants(email TEXT PRIMARY KEY,seed TEXT,tier TEXT NOT NULL,total INTEGER NOT NULL,
            used INTEGER NOT NULL DEFAULT 0,created_at INTEGER,updated_at INTEGER);
        CREATE TABLE trial_reservations(res_id TEXT PRIMARY KEY,email TEXT NOT NULL,seed TEXT,status TEXT NOT NULL DEFAULT 'reserved',
            instance_id TEXT,created_at INTEGER,updated_at INTEGER);
        CREATE TABLE conversations(conv_id TEXT PRIMARY KEY,seed TEXT NOT NULL,account TEXT,title TEXT,create_time TEXT,update_time TEXT);
        CREATE TABLE usage_events(id INTEGER PRIMARY KEY AUTOINCREMENT,seed TEXT,account TEXT,kind TEXT,created_at INTEGER);
        CREATE TABLE meta(key TEXT PRIMARY KEY,value TEXT);
        CREATE TABLE account_probe_dimensions(token TEXT PRIMARY KEY,payload TEXT,checked_at INTEGER);
    ''')
    for token, tier in ((TOKEN, 'plus'), ('private-pro-token', 'pro')):
        conn.execute('INSERT INTO accounts(token,token_type,plan_type,real_email,status,refresh_info,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?)',
                     (token, 'session', tier, EMAIL, 'healthy', json.dumps({'credential_set': {
                         'session_token': token, 'refresh_token': 'private-rt', 'access_token': 'private-at'}}), NOW - 20, NOW - 10))
        conn.execute('INSERT INTO account_probe_dimensions VALUES (?,?,?)', (token, json.dumps({'checked_at': NOW,
            'dimensions': {'memory_policy': {'status': 'ok', 'reason': 'ok', 'checked_at': NOW,
             'settings': {'sunshine': False, 'moonshine': False}}}}), NOW))
    for email, seed in ((EMAIL, SEED), ('held@example.test', 'held-seed'), ('trial@example.test', 'trial-seed'),
                        ('checkout@example.test', 'checkout-seed')):
        conn.execute('INSERT INTO user_auth(email,password_hash,seed,created_at,updated_at) VALUES (?,?,?,?,?)',
                     (email, 'private-password-hash', seed, NOW - 40 * DAY, NOW))
        bound = TOKEN if seed in (SEED, 'held-seed') else ''
        conn.execute('INSERT INTO users VALUES (?,?,?,?,?,?)', (seed, 'plus', bound,
                     'active' if seed == SEED else 'trial' if seed == 'trial-seed' else 'frozen', NOW - 40 * DAY, NOW))
        conn.execute('INSERT INTO trial_grants VALUES (?,?,?,?,?,?,?)',
                     (email, seed, 'plus', 3, 1 if seed == 'trial-seed' else 0, NOW - 40 * DAY, NOW))
    for oid, email, plan, amount, state, expiry, created, currency in (
        ('active-plus', EMAIL, 'plus-shared-1m', '19.90', 'paid', NOW + DAY, NOW - 29 * DAY, 'CNY'),
        ('pending-pro', EMAIL, 'pro-shared-1m', '20.01', 'paid', NOW + 2 * DAY, NOW - 28 * DAY, 'USD'),
        ('retained-plus', 'held@example.test', 'plus-shared-1m', '30.10', 'paid', NOW - DAY, NOW - 31 * DAY, 'CNY'),
        ('pending-checkout', 'checkout@example.test', 'plus-shared-1d', '2.00', 'pending', None, NOW, 'CNY')):
        conn.execute('INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?)',
                     (oid, email, plan, amount, state, expiry, created, NOW, currency, 'epay', 'alipay'))
    conn.execute('INSERT INTO meta VALUES (?,?)', ('checkout.capacity.v1:pending-checkout',
                  json.dumps({'account': TOKEN, 'density': 'shared', 'seat_count': 3})))
    conn.execute('INSERT INTO trial_reservations VALUES (?,?,?,?,?,?,?)',
                 ('inflight-research', 'trial@example.test', 'trial-seed', 'reserved', 'task:research-keep', NOW - 60, NOW))
    conn.execute('INSERT INTO conversations VALUES (?,?,?,?,?,?)', ('known-conversation', SEED, TOKEN, BODY, '1', '2'))
    conn.execute('INSERT INTO conversations VALUES (?,?,?,?,?,?)', ('unresolved-conversation', 'unresolved-seed', TOKEN, BODY, '1', '2'))
    conn.execute('INSERT INTO usage_events(seed,account,kind,created_at) VALUES (?,?,?,?)', (SEED, TOKEN, 'conversation', NOW - 1))
    conn.commit()
    # Keep this WAL connection open: a plain main-file copy cannot contain data.
    assert Path(str(path) + '-wal').stat().st_size > 0
    assert 'account_id' not in [r[1] for r in conn.execute('PRAGMA table_info(accounts)')]
    yield path, conn
    conn.close()


def private_snapshot(path):
    with closing(sqlite3.connect(path)) as conn:
        return {name: conn.execute('SELECT * FROM ' + name + ' ORDER BY 1').fetchall()
                for name in ('orders', 'trial_grants', 'trial_reservations', 'users', 'conversations', 'usage_events', 'meta', 'accounts', 'user_auth')}


def canonical_business(path):
    with closing(sqlite3.connect(path)) as conn:
        return {
            'orders': conn.execute('SELECT order_id,email,tier_id,amount,status,expires_at,created_at,updated_at,currency FROM orders ORDER BY 1').fetchall(),
            'trials': conn.execute('SELECT * FROM trial_grants ORDER BY 1').fetchall(),
            'reservations': conn.execute('SELECT * FROM trial_reservations ORDER BY 1').fetchall(),
            'history': conn.execute('SELECT conv_id,seed,account,title,create_time,update_time FROM conversations ORDER BY 1').fetchall(),
            'usage': conn.execute('SELECT * FROM usage_events ORDER BY 1').fetchall(),
            'credentials': conn.execute('SELECT token,refresh_info FROM accounts ORDER BY 1').fetchall(),
            'holds': conn.execute("SELECT key,value FROM meta WHERE key LIKE 'checkout.capacity.v1:%' ORDER BY 1").fetchall(),
        }


def rehearsal(source, tmp_path):
    path, _ = source
    return api().rehearse(str(path), str(tmp_path / 'rehearsal'), now=NOW)


def no_private(report):
    text = json.dumps(report)
    for secret in (TOKEN, EMAIL, SEED, BODY, 'private-rt', 'private-at', 'private-password-hash', 'trial@example.test'):
        assert secret not in text


def test_fixture_is_real_uncheckpointed_wal_and_backup_control(source, tmp_path):
    path, conn = source
    snapshot = tmp_path / 'control.sqlite'
    with closing(sqlite3.connect(snapshot)) as target:
        conn.backup(target)
    assert private_snapshot(snapshot) == private_snapshot(path)
    assert canonical_business(path)['reservations'][0][3:5] == ('reserved', 'task:research-keep')



def test_legacy_fixture_accepts_real_additive_migrations_without_changing_business_control(source, tmp_path, monkeypatch):
    from utils import entitlement_store
    candidate = tmp_path / 'control-migration.sqlite'
    with closing(sqlite3.connect(candidate)) as target:
        source[1].backup(target)
    before = canonical_business(candidate)
    monkeypatch.setattr(store, '_DB_PATH', str(candidate))
    monkeypatch.setattr(store, '_INITIALIZED', False)
    store.init_db()
    projected = entitlement_store.sync_user_entitlements(EMAIL, now=NOW)
    assert len(projected['entitlements']) == 2
    assert {row['tier']: row['status'] for row in projected['entitlements']} == {
        'plus': 'active', 'pro': 'pending_activation'}
    assert canonical_business(candidate) == before
    assert 'account_id' not in [r[1] for r in source[1].execute('PRAGMA table_info(accounts)')]


def test_rehearsal_backups_wal_without_mutating_source_and_keeps_private_permissions(source, tmp_path):
    before = private_snapshot(source[0])
    report = rehearsal(source, tmp_path)
    assert report['status'] == 'ready' and not report['conflicts']
    assert report['idempotent'] is True
    no_private(report)
    snapshot, candidate = Path(report['snapshot_path']), Path(report['candidate_path'])
    assert snapshot != candidate and source[0] not in (snapshot, candidate)
    assert snapshot.parent == candidate.parent == tmp_path / 'rehearsal'
    assert stat.S_IMODE(snapshot.parent.stat().st_mode) == 0o700
    for path in (snapshot, candidate):
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        with closing(sqlite3.connect(path)) as conn:
            assert conn.execute('PRAGMA integrity_check').fetchone() == ('ok',)
    assert private_snapshot(snapshot) == before
    assert private_snapshot(source[0]) == before
    assert 'account_id' not in [r[1] for r in source[1].execute('PRAGMA table_info(accounts)')]
    assert canonical_business(candidate) == canonical_business(source[0])
    saved_report = snapshot.parent / 'report.json'
    assert stat.S_IMODE(saved_report.stat().st_mode) == 0o600
    no_private(json.loads(saved_report.read_text()))


def test_report_reconciles_money_expiries_capacity_trials_and_ownership(source, tmp_path):
    report = rehearsal(source, tmp_path)
    assert report['status'] == 'ready'
    expected = {
        'users': 4, 'paid_minor_by_currency': {'CNY': 5000, 'USD': 2001},
        'order_expiries': {'active-plus': NOW + DAY, 'pending-pro': NOW + 2 * DAY,
                           'retained-plus': NOW - DAY, 'pending-checkout': None},
        'trial': {'total': 12, 'used': 1, 'reserved': 1},
        'capacity': {'active': 1, 'retained': 1, 'holds': 1},
        'ownership': {'known_conversations': 1, 'unresolved_conversations': 1, 'usage_events': 1},
    }
    for stage in ('before', 'after'):
        assert {key: report[stage][key] for key in expected} == expected
    no_private(report)


def test_same_candidate_migrates_twice_without_reissuing_identity_seats_trials_or_sources(source, tmp_path):
    report = rehearsal(source, tmp_path)
    candidate = report['candidate_path']
    with closing(sqlite3.connect(candidate)) as conn:
        rows = {name: conn.execute('SELECT * FROM ' + name + ' ORDER BY 1').fetchall()
                for name in ('user_entitlements', 'entitlement_orders', 'entitlement_seats', 'trial_grants', 'trial_reservations')}
        ids = conn.execute('SELECT user_id FROM user_auth ORDER BY email').fetchall()
        aids = conn.execute('SELECT account_id,credential_version FROM accounts ORDER BY token').fetchall()
        paid = conn.execute('SELECT e.tier,e.account_id,e.delivery_state FROM user_entitlements e JOIN user_auth u ON e.user_id=u.user_id WHERE u.email=? ORDER BY e.tier', (EMAIL,)).fetchall()
        assert len(paid) == 2
        assert paid[0][0] == 'plus' and paid[0][1] and paid[0][2] == 'adopted'
        assert paid[1] == ('pro', None, 'pending'), 'one legacy binding cannot become two deliveries'
        assert all(row[0] for row in ids + aids)
    api().migrate_copy(candidate, now=NOW)
    with closing(sqlite3.connect(candidate)) as conn:
        for name, values in rows.items():
            assert conn.execute('SELECT * FROM ' + name + ' ORDER BY 1').fetchall() == values
        assert conn.execute('SELECT user_id FROM user_auth ORDER BY email').fetchall() == ids
        assert conn.execute('SELECT account_id,credential_version FROM accounts ORDER BY token').fetchall() == aids
    assert canonical_business(candidate) == canonical_business(source[0])


@pytest.mark.parametrize('conflict', ['ambiguous_seed_owner', 'orphan_order', 'mixed_vehicle_terms'])
def test_financial_identity_and_capacity_conflicts_block_readiness(source, tmp_path, conflict):
    path, conn = source
    if conflict == 'ambiguous_seed_owner':
        conn.execute('INSERT INTO user_auth(email,password_hash,seed,status,created_at,updated_at) VALUES (?,?,?,?,?,?)',
                     ('collision@example.test', 'private-password-hash', SEED, 'active', NOW, NOW))
    elif conflict == 'orphan_order':
        conn.execute("UPDATE orders SET email='missing-owner@example.test' WHERE order_id='active-plus'")
    else:
        conn.execute("INSERT INTO orders SELECT 'mixed-order',email,'plus-solo-1m',amount,status,expires_at,created_at,updated_at,currency,payment_provider,payment_method FROM orders WHERE order_id='active-plus'")
    conn.commit()
    before = private_snapshot(path)
    report = rehearsal(source, tmp_path)
    assert report['status'] == 'conflict'
    assert conflict in {row['code'] for row in report['conflicts']}
    assert private_snapshot(path) == before
    no_private(report)


def rejected_restore(module, snapshot, target, fingerprint):
    try:
        value = module.restore_snapshot(str(snapshot), str(target), expected_fingerprint=fingerprint)
    except (ValueError, store.StoreError):
        return
    assert value['status'] in ('new_writes', 'forward_fix_required', 'unsafe_target', 'busy'), value


def test_unchanged_offline_candidate_can_restore_verified_snapshot(source, tmp_path):
    module = api()
    report = rehearsal(source, tmp_path)
    target = report['candidate_path']
    current = module.fingerprint(target)
    result = module.restore_snapshot(report['snapshot_path'], target, expected_fingerprint=current)
    assert result['status'] == 'restored'
    assert private_snapshot(target) == private_snapshot(report['snapshot_path'])
    assert private_snapshot(source[0]) == private_snapshot(report['snapshot_path'])


@pytest.mark.parametrize('new_write', ['payment', 'credential', 'compensation', 'trial'])
def test_new_wal_writes_refuse_old_snapshot_and_require_forward_fix(source, tmp_path, new_write):
    module = api()
    report = rehearsal(source, tmp_path)
    target = report['candidate_path']
    expected = module.fingerprint(target)
    with closing(sqlite3.connect(target)) as writer:
        writer.execute('PRAGMA wal_autocheckpoint=0')
        if new_write == 'payment':
            writer.execute("UPDATE orders SET status='paid',expires_at=? WHERE order_id='pending-checkout'", (NOW + DAY,))
        elif new_write == 'credential':
            writer.execute('UPDATE accounts SET refresh_info=?,credential_version=credential_version+1 WHERE token=?',
                           (json.dumps({'refresh_token': 'new-private-rt'}), TOKEN))
        elif new_write == 'compensation':
            writer.execute("UPDATE orders SET expires_at=expires_at+86400 WHERE order_id='active-plus'")
        else:
            writer.execute("UPDATE trial_grants SET used=used+1 WHERE email='trial@example.test'")
        writer.commit()
        after = private_snapshot(target)
        assert module.fingerprint(target) != expected
        rejected_restore(module, report['snapshot_path'], target, expected)
        assert private_snapshot(target) == after


def test_restore_rejects_source_symlinks_and_unrelated_database(source, tmp_path):
    module = api()
    report = rehearsal(source, tmp_path)
    original = private_snapshot(source[0])
    alias = tmp_path / 'source-alias.sqlite'
    alias.symlink_to(source[0])
    unrelated = tmp_path / 'unrelated.sqlite'
    with closing(sqlite3.connect(unrelated)) as conn:
        conn.execute('CREATE TABLE sentinel(value TEXT)')
        conn.execute("INSERT INTO sentinel VALUES('keep')")
        conn.commit()
    for target in (source[0], alias, unrelated):
        rejected_restore(module, report['snapshot_path'], target, module.fingerprint(str(target)))
    assert private_snapshot(source[0]) == original
    with closing(sqlite3.connect(unrelated)) as conn:
        assert conn.execute('SELECT * FROM sentinel').fetchall() == [('keep',)]
    try:
        module.migrate_copy(str(source[0]), now=NOW)
    except (ValueError, store.StoreError):
        pass
    else:
        pytest.fail('migrate_copy must reject the protected source')
    assert private_snapshot(source[0]) == original


def test_restore_cannot_erase_another_connection_commit_during_lock_contention(source, tmp_path):
    module = api()
    report = rehearsal(source, tmp_path)
    target = report['candidate_path']
    expected = module.fingerprint(target)
    writer = sqlite3.connect(target)
    writer.execute('BEGIN IMMEDIATE')
    writer.execute("UPDATE orders SET amount='77.77' WHERE order_id='active-plus'")
    started = threading.Event()
    def restore():
        started.set()
        rejected_restore(module, report['snapshot_path'], target, expected)
    with ThreadPoolExecutor(max_workers=1) as pool:
        future = pool.submit(restore)
        assert started.wait(2)
        # Let the restore contend on an actual SQLite writer lock. It may reject
        # busy or wait, but cannot replace a pathname under the open connection.
        time.sleep(0.1)
        writer.commit()
        future.result(timeout=10)
    writer.close()
    with closing(sqlite3.connect(target)) as conn:
        assert conn.execute("SELECT amount FROM orders WHERE order_id='active-plus'").fetchone() == ('77.77',)
