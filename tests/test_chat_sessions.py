"""Chat session storage failures and configuration changes fail closed."""
import sqlite3

import pytest
from test_memory_fixture_support import prepared_memory_off

from utils import chat_sessions, configs, entitlement_store, store

NOW = 1_800_000_000
HOST = 'plus.chatshare.test'
NONCE = 'synthetic-browser-flow-nonce-of-32-bytes'


@pytest.fixture
def grant(db, monkeypatch):
    monkeypatch.setattr(store.time, 'time', lambda: NOW)
    monkeypatch.setattr(configs, 'chat_hosts', {'plus': HOST}, raising=False)
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    store.create_user_with_trial('local@example.test', password_hash='synthetic', seed='local-seed',
                                 status='active', trial_tier='plus', trial_total=3)
    store.create_user_session('device', 'local@example.test', now=NOW, expires_at=NOW + 3600)
    store.upsert_account('synthetic-upstream', status='healthy', plan_type='plus')
    prepared_memory_off('synthetic-upstream', now=NOW)
    store.create_order('order', 'local@example.test', 'plus-shared-1d', '2')
    assert store.activate_order('order', NOW + 1800)
    eid = entitlement_store.sync_user_entitlements('local@example.test', NOW)['entitlements'][0]['entitlement_id']
    assert entitlement_store.activate_entitlement('local@example.test', eid, NOW)['status'] == 'active'
    return eid


def issue(eid):
    return chat_sessions.issue_exchange('device', eid, HOST, NONCE, now=NOW)


def test_failed_session_insert_does_not_burn_exchange_code(grant):
    code = issue(grant)
    with store._connect() as conn:
        conn.execute("CREATE TRIGGER fail_chat_insert BEFORE INSERT ON chat_sessions "
                     "BEGIN SELECT RAISE(ABORT, 'private-storage-message'); END")
    with pytest.raises(store.StoreError, match='Chat authorization storage unavailable'):
        chat_sessions.consume_exchange(code, HOST, NONCE, now=NOW)
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM chat_sessions').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM chat_exchanges').fetchone()[0] == 1
        conn.execute('DROP TRIGGER fail_chat_insert')
    secret = chat_sessions.consume_exchange(code, HOST, NONCE, now=NOW)
    assert chat_sessions.authorize_session(secret, HOST, now=NOW)['entitlement_id'] == grant


def test_wrong_browser_does_not_consume_legitimate_browser_code(grant):
    code = issue(grant)
    assert chat_sessions.consume_exchange(code, HOST, 'different-browser-' * 3, now=NOW) is None
    assert chat_sessions.consume_exchange(code, HOST, NONCE, now=NOW)
    with sqlite3.connect(store._db_path()) as conn:
        assert NONCE not in '\n'.join(conn.iterdump())


def test_configuration_removal_or_ambiguous_host_revokes_session(grant, monkeypatch):
    secret = chat_sessions.consume_exchange(issue(grant), HOST, NONCE, now=NOW)
    assert chat_sessions.authorize_session(secret, HOST, now=NOW)
    monkeypatch.setattr(configs, 'chat_hosts', {})
    assert chat_sessions.authorize_session(secret, HOST, now=NOW) is None
    monkeypatch.setattr(configs, 'chat_hosts', {'plus': HOST, 'pro': HOST})
    assert chat_sessions.authorize_session(secret, HOST, now=NOW) is None
    assert issue(grant) is None


def test_storage_read_failure_never_becomes_anonymous_access(grant, monkeypatch):
    secret = chat_sessions.consume_exchange(issue(grant), HOST, NONCE, now=NOW)

    def unavailable():
        raise sqlite3.OperationalError('private-database-error')

    monkeypatch.setattr(store, '_connect', unavailable)
    with pytest.raises(store.StoreError, match='Chat authorization storage unavailable'):
        chat_sessions.authorize_session(secret, HOST, now=NOW)
