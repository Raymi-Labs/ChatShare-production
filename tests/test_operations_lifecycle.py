"""Schema reads stay read-only and paid research linkage follows account purge."""
from contextlib import closing
import sqlite3

import pytest
from gateway import user
from utils import communications, entitlement_store, store, usage_details


def test_startup_creates_empty_operations_schema_and_is_idempotent(db):
    names = ('communications_announcements','communications_reads','communications_support',
             'experience_tasks','usage_details')
    with closing(store._connect()) as conn:
        before = list(conn.iterdump())
        for name in names:
            assert conn.execute('SELECT COUNT(*) FROM '+name).fetchone() == (0,)
    store._INITIALIZED = False
    store.init_db()
    assert store._INITIALIZED
    with closing(store._connect()) as conn:
        assert list(conn.iterdump()) == before


def test_projections_issue_no_ddl_or_writes_after_initialization(db, monkeypatch):
    connect = store._connect
    mutations = []
    denied = {sqlite3.SQLITE_CREATE_TABLE,sqlite3.SQLITE_CREATE_INDEX,sqlite3.SQLITE_ALTER_TABLE,
              sqlite3.SQLITE_INSERT,sqlite3.SQLITE_UPDATE,sqlite3.SQLITE_DELETE}
    def read_only():
        conn = connect()
        def authorize(action,*rest):
            if action in denied:
                mutations.append(action)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        conn.set_authorizer(authorize)
        return conn
    monkeypatch.setattr(store, '_connect', read_only)
    assert communications.list_announcements() == []
    assert communications.support() == {}
    assert communications.get('absent') is None
    assert usage_details.query(email='nobody@example.test')['records'] == []
    assert not mutations


def test_schema_migration_error_leaves_startup_uninitialized(db, monkeypatch):
    connect = store._connect
    def failing():
        conn = connect()
        conn.set_authorizer(lambda action,name,*rest:
            sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_READ and name == 'usage_details' else sqlite3.SQLITE_OK)
        return conn
    monkeypatch.setattr(store, '_connect', failing)
    # Explicitly remove the new table in this synthetic DB, so initialization
    # attempts to install its indexes and columns under the failing authorizer.
    with closing(connect()) as conn:
        conn.execute('DROP TABLE usage_details')
    store._INITIALIZED = False
    store.init_db()
    assert not store._INITIALIZED


def test_deletion_erases_paid_research_execution_fields_without_erasing_peer(db):
    now = 1_800_000_000
    for name in ('owner','peer'):
        email = name+'@example.test'
        store.create_user_with_trial(email,password_hash='synthetic',seed=name+'-seed',
                                     status='active',trial_tier='plus',trial_total=3)
        store.create_order(name+'-order',email,'plus-shared-1m','39')
        store.activate_order(name+'-order',now+86400)
        eid = entitlement_store.sync_user_entitlements(email,now)['entitlements'][0]['entitlement_id']
        uid = store.get_user_auth(email)['user_id']
        usage_details.start(user_id=uid,entitlement_id=eid,generation_kind='research',
                            request_id=name+'-research',account_id='account-private',generation=1,now=now)
        with closing(store._connect()) as conn:
            conn.execute('UPDATE usage_details SET conversation_id=?,tool_message_id=?,upstream_task_id=? WHERE request_id=?',
                         ('private-parent-'+name,'private-tool-'+name,'private-task-'+name,name+'-research'))
    store.request_account_deletion('owner@example.test',due_at=now,now=now-1)
    assert user.purge_deleted_accounts(now=now) == 1
    with closing(store._connect()) as conn:
        rows=conn.execute('SELECT request_id,conversation_id,tool_message_id,upstream_task_id FROM usage_details').fetchall()
        assert rows == [('peer-research','private-parent-peer','private-tool-peer','private-task-peer')]
