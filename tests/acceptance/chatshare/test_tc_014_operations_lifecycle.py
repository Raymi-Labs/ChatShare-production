"""Operational lifecycle wiring for new usage and communication data.

Scope follows REQ028 + INTERFACE_DESIGN §3.6's existing deletion contract:
private usage/read state is erased, financial/public/audit records survive.
No new retention policy. The existing Dashboard no-write regression remains in
 test_user_page_projection.py::test_repeated_get_does_not_sync_or_invalidate_a_stale_memory_proof;
this file adds first-read coverage for the new stores instead of duplicating it.
All data is synthetic. Faults are real SQLite authorizer/trigger failures; no
production query, authentication or deletion function is mocked.
"""
import asyncio
from pathlib import Path
import sqlite3
import time

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

import app
from gateway import communications as communications_routes, usage_details as usage_routes, user
from utils import audit, communications, configs, entitlement_store, store, usage_details

NOW = 1_800_000_000
EMAIL = 'lifecycle-owner@example.test'
OTHER = 'lifecycle-peer@example.test'


@pytest.fixture
def lifecycle(db, monkeypatch, tmp_path):
    monkeypatch.setattr(time, 'time', lambda: NOW)
    monkeypatch.setattr(configs, 'audit_db_path', str(tmp_path / 'audit.db'))
    monkeypatch.setattr(app.templates.env.loader, 'searchpath', [str(Path(__file__).resolve().parents[3] / 'templates')])
    app.templates.env.cache.clear()
    from utils import globals, usage
    monkeypatch.setattr(globals, '_deleted_user_seeds', set())
    monkeypatch.setattr(globals, 'seed_map', {})
    monkeypatch.setattr(globals, 'conversation_map', {})
    monkeypatch.setattr(usage, '_deleted_seeds', set())
    monkeypatch.setattr(usage, '_pending', [])
    for index, email in enumerate((EMAIL, OTHER)):
        store.create_user_with_trial(email, password_hash='synthetic', seed=f'lifecycle-seed-{index}',
                                     status='active', trial_tier='plus', trial_total=3)
        assert store.create_user_session('lifecycle-device-' + str(index), email,
                                         now=NOW, expires_at=NOW + 86400)
    surface = FastAPI()
    surface.include_router(usage_routes.router)
    surface.include_router(communications_routes.router)
    return TestClient(surface, raise_server_exceptions=False)


def headers(email=EMAIL, sid='lifecycle-device-0'):
    return {'cookie': configs.user_session_cookie + '=' + user._issue_session(email, pw_version=1, sid=sid)}


def snapshot():
    with store._connect() as conn:
        return list(conn.iterdump())


def initialize_app(monkeypatch):
    """Run the real startup wiring without external bootstrap or recurring jobs."""
    from api import chat2api
    scheduler = AsyncIOScheduler()
    monkeypatch.setattr(chat2api, 'scheduler', scheduler)
    monkeypatch.setattr(chat2api, 'initialize_from_env', lambda: None)
    monkeypatch.setattr(chat2api, 'scheduled_refresh', False)
    monkeypatch.setattr(chat2api, 'enable_session_sticky', False)
    monkeypatch.setattr(configs, 'enable_antiban', False)
    async def no_external_antiban():
        pass
    monkeypatch.setattr(chat2api.antiban, 'init', no_external_antiban)
    async def startup():
        try:
            await chat2api.app_start()
        finally:
            if scheduler.running:
                scheduler.shutdown(wait=False)
    asyncio.run(startup())


@pytest.mark.parametrize('path,status', [('/api/usage',200),('/announcements/unknown',404)])
def test_tc_014_first_projection_after_startup_does_not_create_schema_or_change_rows(lifecycle,monkeypatch,path,status):
    initialize_app(monkeypatch)
    before = snapshot()
    response = lifecycle.get(path,headers=headers())
    assert response.status_code == status
    assert snapshot() == before, 'A first GET after app initialization must not lazy-create usage/communications schema or alter business facts'
    response = lifecycle.get(path,headers=headers())
    assert response.status_code == status and snapshot() == before


@pytest.mark.parametrize('path', ['/api/usage','/usage'])
def test_tc_014_session_table_read_failure_is_service_unavailable_not_revocation(lifecycle,monkeypatch,path):
    real_connect = store._connect
    reads = []
    def connect():
        conn = real_connect()
        def deny_session_read(action, table, column, *rest):
            if action == sqlite3.SQLITE_READ and table == 'user_sessions':
                reads.append(column)
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK
        conn.set_authorizer(deny_session_read)
        return conn
    monkeypatch.setattr(store, '_connect', connect)
    response = lifecycle.get(path,headers=headers(),follow_redirects=False)
    assert reads, 'Fault must reach the real user_sessions query, not fail user_auth first'
    assert response.status_code == 503, 'Storage outage must not masquerade as revoked login or a sign-in redirect'
    assert 'location' not in response.headers
    assert user.SESSION_REVOKED_DETAIL not in response.text


@pytest.mark.parametrize('state', ['missing','revoked'])
def test_tc_014_missing_or_revoked_session_still_rejects_authorization(lifecycle,state):
    with store._connect() as conn:
        if state == 'missing':
            conn.execute("DELETE FROM user_sessions WHERE sid='lifecycle-device-0'")
        else:
            conn.execute("UPDATE user_sessions SET revoked_at=? WHERE sid='lifecycle-device-0'", (NOW,))
    response = lifecycle.get('/api/usage',headers=headers(),follow_redirects=False)
    assert response.status_code == 401
    assert response.json()['detail'] == user.SESSION_REVOKED_DETAIL


def populate_private_rows():
    ids = {}
    for index, email in enumerate((EMAIL, OTHER)):
        oid = 'lifecycle-order-' + str(index)
        store.create_order(oid,email,'plus-shared-1m','39')
        assert store.activate_order(oid,NOW + 30 * 86400)
        eid = entitlement_store.sync_user_entitlements(email,NOW)['entitlements'][0]['entitlement_id']
        uid = store.get_user_auth(email)['user_id']
        ids[email] = uid
        usage_details.start(user_id=uid,entitlement_id=eid,generation_kind='chat',
                            request_id='lifecycle-request-' + str(index),now=NOW)
        usage_details.finish('lifecycle-request-' + str(index),outcome='success',now=NOW)
    publication = communications.save('Public notice','Synthetic public content')
    communications.set_published(publication,True)
    for email in (EMAIL,OTHER):
        communications.mark_read(publication,email)
    assert audit.record('lifecycle.fixture',subject=audit.subject_id(EMAIL),detail={'count':2})
    with store._connect() as conn:
        financial = conn.execute('SELECT order_id,email,amount,status,expires_at FROM orders ORDER BY order_id').fetchall()
    store.request_account_deletion(EMAIL,due_at=NOW,now=NOW-86400)
    return ids,publication,financial,audit.recent()


@pytest.mark.parametrize('table,key', [('usage_details','user_id'),('communications_reads','email')])
def test_tc_014_final_deletion_erases_new_private_rows_without_erasing_others(lifecycle,table,key):
    ids,publication,financial,audit_before = populate_private_rows()
    assert user.purge_deleted_accounts(now=NOW) == 1
    assert store.get_user_auth(EMAIL) is None
    owner = ids[EMAIL] if key == 'user_id' else EMAIL
    peer = ids[OTHER] if key == 'user_id' else OTHER
    with store._connect() as conn:
        # Raw physical rows, deliberately no JOIN to the already-deleted user.
        assert conn.execute(f'SELECT count(*) FROM {table} WHERE {key}=?',(owner,)).fetchone()[0] == 0, 'Private rows must actually be erased, not merely hidden by a join'
        assert conn.execute(f'SELECT count(*) FROM {table} WHERE {key}=?',(peer,)).fetchone()[0] == 1
        assert conn.execute('SELECT order_id,email,amount,status,expires_at FROM orders ORDER BY order_id').fetchall() == financial
        assert conn.execute('SELECT status FROM communications_announcements WHERE announcement_id=?',(publication,)).fetchone() == ('published',)
    assert store.get_user_auth(OTHER) is not None
    assert audit.recent() == audit_before
    assert user.purge_deleted_accounts(now=NOW) == 0


@pytest.mark.parametrize('table', ['usage_details','communications_reads'])
def test_tc_014_new_private_cleanup_failure_rolls_back_the_existing_purge(lifecycle,table):
    populate_private_rows()
    with store._connect() as conn:
        conn.execute(f"CREATE TRIGGER reject_private_delete BEFORE DELETE ON {table} BEGIN SELECT RAISE(ABORT,'synthetic cleanup failure'); END")
    before = snapshot()
    with pytest.raises(store.StoreError):
        user.purge_deleted_accounts(now=NOW)
    assert snapshot() == before, 'New-table cleanup must share the original purge transaction'
    assert store.get_user_auth(EMAIL)['status'] == 'pending_deletion'
