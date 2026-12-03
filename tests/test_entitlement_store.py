"""Regressions for immutable source ownership and one-time delivery adoption."""
import sqlite3
import time

import pytest
from test_memory_fixture_support import prepared_memory_off

from utils import entitlement_store as ledger, store

NOW = 1_800_000_000
EMAIL = 'customer@example.test'
SEED = 'customer-seed'
TOKEN = 'synthetic-account'


@pytest.fixture(autouse=True)
def isolated(db, monkeypatch):
    monkeypatch.setattr(time, 'time', lambda: NOW)
    store.create_user_with_trial(EMAIL, password_hash='synthetic', seed=SEED,
                                 status='active', trial_tier='plus', trial_total=3)
    store.upsert_account(TOKEN, plan_type='plus', status='healthy')
    prepared_memory_off(TOKEN, now=NOW)
    store.upsert_user(SEED, current_account=TOKEN, plan_type='plus', status='active')
    paid('main')


def paid(oid, tier='plus', expires=NOW + 86400):
    store.create_order(oid, EMAIL, tier + '-shared-1m', '10')
    assert store.activate_order(oid, expires)


def row(result):
    return result['entitlements'][0]


def write(sql, args=()):
    with store._WRITE_LOCK, store._connect() as conn:
        conn.execute(sql, args)


@pytest.mark.parametrize('mutation,restore', [
    ("UPDATE accounts SET status='disabled'", "UPDATE accounts SET status='healthy'"),
    ("UPDATE accounts SET plan_type='pro'", "UPDATE accounts SET plan_type='plus'"),
    ("UPDATE user_auth SET status='disabled'", "UPDATE user_auth SET status='active'"),
    ("UPDATE users SET status='frozen'", "UPDATE users SET status='active'"),
    ("UPDATE users SET current_account=''", "UPDATE users SET current_account='synthetic-account'"),
])
def test_unsafe_delivery_is_projected_immediately_and_sync_latches_invalidation(mutation, restore):
    first = row(ledger.sync_user_entitlements(EMAIL, NOW))
    assert first['status'] == 'active'
    write(mutation)
    projected = row(ledger.list_user_entitlements(EMAIL, NOW))
    assert projected['status'] != 'active' and projected['account_id'] is None
    ledger.sync_user_entitlements(EMAIL, NOW)
    write(restore)
    for api in (ledger.sync_user_entitlements, ledger.list_user_entitlements):
        current = row(api(EMAIL, NOW))
        assert current['entitlement_id'] == first['entitlement_id']
        assert current['status'] != 'active' and current['account_id'] is None


def test_deleted_then_reimported_token_never_inherits_old_delivery():
    first = row(ledger.sync_user_entitlements(EMAIL, NOW))
    write('DELETE FROM accounts WHERE token=?', (TOKEN,))
    assert row(ledger.list_user_entitlements(EMAIL, NOW))['account_id'] is None
    store.upsert_account(TOKEN, plan_type='plus', status='healthy')
    prepared_memory_off(TOKEN, now=NOW)
    assert store.get_account(TOKEN)['account_id'] != first['account_id']
    assert row(ledger.sync_user_entitlements(EMAIL, NOW))['status'] == 'pending_activation'


def test_refund_does_not_allow_sync_to_readopt_delivery():
    first = row(ledger.sync_user_entitlements(EMAIL, NOW))
    store.update_order_status('main', 'refunded')
    revoked = row(ledger.sync_user_entitlements(EMAIL, NOW))
    assert revoked['status'] == 'revoked' and revoked['account_id'] is None
    paid('renewal')
    current = row(ledger.sync_user_entitlements(EMAIL, NOW))
    assert current['entitlement_id'] == first['entitlement_id']
    assert current['status'] == 'pending_activation' and current['account_id'] is None


def test_expired_order_sorting_does_not_hide_current_delivered_window():
    paid('a-expired', expires=NOW - 1)
    result = row(ledger.sync_user_entitlements(EMAIL, NOW))
    assert result['status'] == 'active' and result['source_order_id'] == 'main'
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM entitlement_orders').fetchone()[0] == 2


def test_order_transfer_cannot_give_either_customer_the_wrong_source():
    first = row(ledger.sync_user_entitlements(EMAIL, NOW))
    other = 'other@example.test'
    store.create_user_with_trial(other, password_hash='synthetic', seed='other-seed', status='active', trial_tier='plus', trial_total=3)
    write('UPDATE orders SET email=? WHERE order_id=?', (other, 'main'))
    result = ledger.sync_user_entitlements(other, NOW)
    assert result['entitlements'] == [] and result['conflicts'] == [{'code': 'order_source_changed'}]
    result = ledger.sync_user_entitlements(EMAIL, NOW)
    assert row(result)['status'] == 'revoked'
    write('UPDATE orders SET email=? WHERE order_id=?', (EMAIL, 'main'))
    restored = row(ledger.sync_user_entitlements(EMAIL, NOW))
    assert restored['entitlement_id'] == first['entitlement_id']
    assert restored['status'] == 'revoked'


@pytest.mark.parametrize('changed_plan', ['pro-shared-1m', 'plus-solo-1m', 'invalid'])
def test_changed_source_plan_is_never_relinked_or_readopted(changed_plan):
    ledger.sync_user_entitlements(EMAIL, NOW)
    write('UPDATE orders SET tier_id=?', (changed_plan,))
    result = ledger.sync_user_entitlements(EMAIL, NOW)
    assert len(result['entitlements']) == 1
    assert row(result)['status'] == 'revoked' and result['conflicts']
    write("UPDATE orders SET tier_id='plus-shared-1m'")
    assert row(ledger.sync_user_entitlements(EMAIL, NOW))['status'] == 'revoked'


def test_corrupt_source_expiry_is_an_explicit_conflict():
    ledger.sync_user_entitlements(EMAIL, NOW)
    write("UPDATE orders SET expires_at='invalid'")
    result = ledger.list_user_entitlements(EMAIL, NOW)
    assert row(result)['status'] == 'revoked'
    assert result['conflicts'] == [{'code': 'order_source_invalid'}]


def test_sync_failure_rolls_back_all_new_identities_and_links(monkeypatch):
    paid('pro', tier='pro')
    original = ledger.uuid.uuid4
    count = 0

    def interrupted():
        nonlocal count
        count += 1
        if count == 2:
            raise RuntimeError('synthetic interruption')
        return original()

    monkeypatch.setattr(ledger.uuid, 'uuid4', interrupted)
    with pytest.raises(RuntimeError, match='synthetic interruption'):
        ledger.sync_user_entitlements(EMAIL, NOW)
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM user_entitlements').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM entitlement_orders').fetchone()[0] == 0


def test_list_works_with_query_only_connection_and_never_discovers_orders(monkeypatch):
    ledger.sync_user_entitlements(EMAIL, NOW)
    paid('pro', tier='pro')
    original = store._connect

    def read_only():
        conn = original()
        conn.execute('PRAGMA query_only=ON')
        return conn

    monkeypatch.setattr(store, '_connect', read_only)
    result = ledger.list_user_entitlements(EMAIL, NOW)
    assert [item['tier'] for item in result['entitlements']] == ['plus']


def test_list_does_not_recreate_missing_schema():
    write('DROP TABLE entitlement_orders')
    write('DROP TABLE user_entitlements')
    with pytest.raises(sqlite3.OperationalError, match='no such table'):
        ledger.list_user_entitlements(EMAIL, NOW)
    with store._connect() as conn:
        assert not conn.execute("SELECT 1 FROM sqlite_master WHERE name='user_entitlements'").fetchone()


def test_cold_process_list_does_not_load_runtime_or_mutate_database():
    import os
    from pathlib import Path
    import subprocess
    import sys

    ledger.sync_user_entitlements(EMAIL, NOW)
    with store._connect() as conn:
        before = list(conn.iterdump())
    code = '''
import sys
from utils.entitlement_store import list_user_entitlements
result = list_user_entitlements(sys.argv[1], now=int(sys.argv[2]))
assert result['entitlements'][0]['status'] == 'active'
assert 'utils.globals' not in sys.modules
assert 'utils.fleet_health' not in sys.modules
'''
    env = {**os.environ, 'FLEET_DB_PATH': store._db_path(),
           'PYTHONPATH': str(Path(__file__).resolve().parents[1]), 'PYTHON_DOTENV_DISABLED': '1'}
    completed = subprocess.run([sys.executable, '-c', code, EMAIL, str(NOW)],
                               env=env, capture_output=True, text=True, timeout=20)
    assert completed.returncode == 0, completed.stderr
    with store._connect() as conn:
        assert list(conn.iterdump()) == before


@pytest.mark.parametrize('failure', ['unhealthy', 'memory_expired'])
def test_temporary_failure_retains_identity_but_not_service_until_same_account_recovers(failure):
    from gateway.memory_policy import MEMORY_PROOF_SECONDS
    first = row(ledger.sync_user_entitlements(EMAIL, NOW))
    checked_at = NOW
    if failure == 'unhealthy':
        write("UPDATE accounts SET status='unhealthy'")
    else:
        checked_at = NOW + MEMORY_PROOF_SECONDS + 1
    for _ in range(2):
        blocked = row(ledger.sync_user_entitlements(EMAIL, checked_at))
        if failure == 'unhealthy':
            assert blocked['status'] == 'pending_activation' and blocked['account_id'] is None
        else:
            assert blocked['status'] == 'active' and blocked['account_id'] == first['account_id']
    with store._connect() as conn:
        persisted = conn.execute('SELECT account_id,delivery_state FROM user_entitlements').fetchone()
    assert persisted == (first['account_id'], 'adopted')
    write("UPDATE accounts SET status='healthy'")
    prepared_memory_off(TOKEN, now=checked_at + 1)
    # Read-only projection must see recovery without depending on another sync.
    for api in (ledger.list_user_entitlements, ledger.sync_user_entitlements):
        restored = row(api(EMAIL, checked_at + 1))
        assert restored['status'] == 'active' and restored['account_id'] == first['account_id']
        assert restored['entitlement_id'] == first['entitlement_id']


def test_temporary_failure_does_not_authorize_a_new_account_binding():
    first = row(ledger.sync_user_entitlements(EMAIL, NOW))
    write("UPDATE accounts SET status='unhealthy'")
    ledger.sync_user_entitlements(EMAIL, NOW)
    store.upsert_account('replacement', plan_type='plus', status='healthy')
    prepared_memory_off('replacement', now=NOW)
    store.upsert_user(SEED, current_account='replacement')
    blocked = row(ledger.sync_user_entitlements(EMAIL, NOW))
    assert blocked['status'] == 'pending_activation' and blocked['account_id'] is None
    store.upsert_user(SEED, current_account=TOKEN)
    write("UPDATE accounts SET status='healthy'")
    assert row(ledger.sync_user_entitlements(EMAIL, NOW))['status'] == 'pending_activation'
    with store._connect() as conn:
        assert conn.execute('SELECT account_id FROM user_entitlements').fetchone()[0] == first['account_id']


def test_never_adopted_unhealthy_account_requires_explicit_activation():
    write("UPDATE accounts SET status='unhealthy'")
    assert row(ledger.sync_user_entitlements(EMAIL, NOW))['account_id'] is None
    write("UPDATE accounts SET status='healthy'")
    assert row(ledger.sync_user_entitlements(EMAIL, NOW))['status'] == 'pending_activation'
