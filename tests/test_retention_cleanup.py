"""Extra cleanup concurrency, transaction, transport and startup evidence."""
import asyncio
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import sqlite3
import threading

import pytest

from gateway import chat_access
from utils import retention_cleanup as cleanup, store
from test_chat_access import contexts, bound


@pytest.fixture
def pending(contexts):
    context = contexts['plus']
    with bound(context):
        assert chat_access.save_conversation(context.owner, 'conversation', 'Title', 'now')
    with store._connect() as conn:
        conn.execute('INSERT INTO retention_jobs VALUES (?,?,?,?,?,?)',
                     ('job', context.entitlement_id, context.generation, context.owner, context.account_id, 1))
        conn.execute("INSERT INTO retention_results(job_id,resource_id) VALUES ('job','conversation')")
    return context


def test_save_and_generation_registration_rollback_together(contexts, monkeypatch):
    def fail(*args):
        raise sqlite3.OperationalError('synthetic write failure')
    monkeypatch.setattr(cleanup, 'register_conversation', fail)
    with bound(contexts['plus']), pytest.raises(sqlite3.OperationalError):
        chat_access.save_conversation(contexts['plus'].owner, 'rollback', 'Title', 'now')
    with store._connect() as conn:
        assert conn.execute("SELECT 1 FROM conversations WHERE conv_id='rollback'").fetchone() is None


def test_overlapping_workers_claim_once_and_do_not_hold_db_writer(pending, monkeypatch):
    calls = []
    async def scenario():
        opened, finish = asyncio.Event(), asyncio.Event()
        async def delete(*args):
            calls.append(args)
            opened.set()
            await finish.wait()
            return 200
        monkeypatch.setattr(cleanup, 'delete_resource', delete)
        first = asyncio.create_task(cleanup.run_pending(now=100))
        await opened.wait()
        await cleanup.run_pending(now=100)
        # The HTTP wait holds no SQLite writer; another process can write.
        with store._connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            conn.execute("INSERT OR REPLACE INTO meta VALUES ('cleanup-test','write')")
        with bound(pending):
            assert not chat_access.save_conversation(pending.owner, 'conversation', 'Racing adoption', 'later')
        finish.set()
        await first
    asyncio.run(scenario())
    assert len(calls) == 1
    assert cleanup.list_results('job') == [dict(resource_id='conversation', state='deleted', attempts=1, reason='')]
    with bound(pending):
        assert chat_access.history() == []
        assert not chat_access.save_conversation(pending.owner, 'conversation', 'Late answer', 'later')


def test_cancelled_runner_settles_claim_without_exposing_error(pending, monkeypatch):
    async def delete(*args):
        raise asyncio.CancelledError
    monkeypatch.setattr(cleanup, 'delete_resource', delete)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(cleanup.run_pending(now=100))
    assert cleanup.list_results('job')[0]['state'] == 'failed'
    assert cleanup.list_results('job')[0]['attempts'] == 1


def test_abandoned_third_attempt_releases_claim_without_a_fourth_call(pending, monkeypatch):
    with store._connect() as conn:
        conn.execute("UPDATE retention_results SET state='running',attempts=3,lease='dead',lease_until=10")
    async def unexpected(*args):
        raise AssertionError('No fourth submission')
    monkeypatch.setattr(cleanup, 'delete_resource', unexpected)
    asyncio.run(cleanup.run_pending(now=100))
    result = cleanup.list_results('job')[0]
    assert result['state'] == 'failed' and result['attempts'] == 3
    with store._connect() as conn:
        assert cleanup.may_register(conn, 'conversation')


@pytest.mark.parametrize('status', [200, 404])
def test_real_patch_adapter_uses_current_stable_credential_and_single_resource(db, monkeypatch, status):
    from chatgpt import fp
    from gateway import frontend_sync
    from utils import configs
    seen = []
    class Handler(BaseHTTPRequestHandler):
        def do_PATCH(self):
            body = json.loads(self.rfile.read(int(self.headers['content-length'])))
            seen.append((self.path, body, self.headers.get('authorization'), self.headers.get('cookie')))
            self.send_response(status)
            self.end_headers()
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    store.upsert_account('old-synthetic-credential', status='healthy', plan_type='plus',
        refresh_info=json.dumps({'credential_set': {'access_token': 'synthetic-access'}}))
    account_id = store.get_account('old-synthetic-credential')['account_id']
    assert store.rename_account('old-synthetic-credential', 'new-synthetic-credential')
    def cookies(token, access):
        assert token == 'new-synthetic-credential'
        assert access == 'synthetic-access'
        return {'synthetic':'cookie'}
    monkeypatch.setattr(fp, 'get_fp', lambda token: {'proxy_url':None, 'impersonate':'safari15_3'})
    monkeypatch.setattr(frontend_sync, 'get_session_cookie', cookies)
    monkeypatch.setattr(configs, 'pick_chatgpt_base_url', lambda: f'http://127.0.0.1:{server.server_port}')
    try:
        assert asyncio.run(cleanup.delete_resource(account_id, 'conversation', 'a/b?c')) == status
        assert seen == [('/backend-api/conversation/a%2Fb%3Fc', {'is_visible':False},
                         'Bearer synthetic-access', 'synthetic=cookie')]
        with pytest.raises(ValueError):
            asyncio.run(cleanup.delete_resource(account_id, 'file', 'unknown-file'))
        assert len(seen) == 1
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_real_startup_registers_executable_cleanup_job(db, monkeypatch):
    from api import chat2api
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from utils import configs
    scheduler = AsyncIOScheduler()
    monkeypatch.setattr(chat2api, 'scheduler', scheduler)
    monkeypatch.setattr(chat2api, 'initialize_from_env', lambda: None)
    monkeypatch.setattr(chat2api, 'scheduled_refresh', False)
    monkeypatch.setattr(chat2api, 'enable_session_sticky', False)
    monkeypatch.setattr(configs, 'enable_antiban', False)
    async def no_antiban():
        pass
    monkeypatch.setattr(chat2api.antiban, 'init', no_antiban)
    async def scenario():
        try:
            await chat2api.app_start()
            job = scheduler.get_job('retention_cleanup')
            assert job.func is cleanup.run_pending
            assert job.max_instances == 1 and job.coalesce
            assert job.trigger.interval.total_seconds() == 60
            await job.func(now=100)  # Actually execute it against the empty synthetic DB.
        finally:
            if scheduler.running:
                scheduler.shutdown(wait=False)
    asyncio.run(scenario())


def test_scheduled_cleanup_releases_idle_formal_seat_without_a_dashboard_visit(db, monkeypatch):
    from utils import configs, entitlement_store, seat_store
    from test_memory_fixture_support import prepared_memory_off
    now = 1_800_000_000
    monkeypatch.setattr(store.time, 'time', lambda: now)
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    store.upsert_account('synthetic-idle-token', plan_type='plus', status='healthy')
    prepared_memory_off('synthetic-idle-token', now=now)
    email = 'idle@example.test'
    store.create_user_with_trial(email, password_hash='synthetic', seed='idle', status='active',
                                 trial_tier='plus', trial_total=3)
    store.create_order('idle-order', email, 'plus-shared-1m', '39')
    assert store.activate_order('idle-order', now + 30 * 86400)
    eid = entitlement_store.sync_user_entitlements(email, now)['entitlements'][0]['entitlement_id']
    assert entitlement_store.activate_entitlement(email, eid, now)['status'] == 'active'
    with store._connect() as conn:
        seat = seat_store.get(conn, eid)
    context = chat_access.ChatAccess(store.get_user_auth(email)['user_id'], eid, 'plus', seat.account_id, seat.generation)
    with bound(context):
        assert chat_access.save_conversation(context.owner, 'idle-conversation', 'Title', 'now')
    calls = []
    async def delete(*args):
        calls.append(args)
        with store._connect() as conn:
            assert seat_store.get(conn, eid).released
        return 200
    monkeypatch.setattr(cleanup, 'delete_resource', delete)
    # No sync_user_entitlements/release helper is called after time advances.
    asyncio.run(cleanup.run_pending(now=now + 34 * 86400))
    assert calls == [(seat.account_id, 'conversation', 'idle-conversation')]
    job = cleanup.get_job(eid, seat.generation)
    assert cleanup.list_results(job['job_id'])[0]['state'] == 'deleted'


@pytest.mark.parametrize('bundle', [{}, {'access_token':'synthetic-expired', 'expires_at':1}])
def test_missing_or_expired_at_never_refreshes_or_changes_supply(db, monkeypatch, bundle):
    from utils import credential_maintenance
    store.upsert_account('sess-synthetic-cleanup', status='healthy', plan_type='plus',
                         refresh_info=json.dumps({'credential_set':bundle}))
    before = store.get_account('sess-synthetic-cleanup')
    async def forbidden_refresh(*args, **kwargs):
        raise AssertionError('Cleanup must not initiate credential refresh')
    monkeypatch.setattr(credential_maintenance, 'renew', forbidden_refresh)
    with pytest.raises(ValueError, match='Cleanup credential unavailable'):
        asyncio.run(cleanup.delete_resource(before['account_id'], 'conversation', 'synthetic-only'))
    assert store.get_account('sess-synthetic-cleanup') == before


def test_late_stream_registration_joins_already_queued_generation(pending, monkeypatch):
    with bound(pending):
        assert chat_access.save_conversation(pending.owner, 'late-conversation', 'Late', 'later')
    calls = []
    async def delete(account, kind, resource):
        calls.append(resource)
        return 200
    monkeypatch.setattr(cleanup, 'delete_resource', delete)
    asyncio.run(cleanup.run_pending(now=100))
    assert set(calls) == {'conversation', 'late-conversation'}
    assert all(result['state'] == 'deleted' for result in cleanup.list_results('job'))
