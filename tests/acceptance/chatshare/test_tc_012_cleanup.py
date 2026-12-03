"""TC012: release before bounded, generation-aware cleanup of confirmed ownership.

Leader-approved minimum seam: utils.retention_cleanup.get_job(eid,generation),
list_results(job_id), async run_pending(now=None), and its internal async
 delete_resource(account_id,kind,resource_id) -> HTTP status. Results expose
resource_id/state/attempts (deleted, absent, failed, skipped). No table names or
queue framework are prescribed. Real ChatAccess.save_conversation must register
its generation; tests never manually register a cleanup resource. Unknown files
and legacy ownership remain untouched. All deletion traffic is local HTTP.
"""
import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib
import json
import threading
from types import SimpleNamespace
from urllib.parse import quote, unquote
import urllib.error
import urllib.request

import pytest

from gateway import chat_access, resource_proxy
from utils import audit, chat_sessions, configs, entitlement_store as ledger
from utils import experience_tasks, seat_store, seed_lifecycle, store, trials
from test_memory_fixture_support import prepared_memory_off

NOW = 1_800_000_000
DAY = 86400
HOST = 'plus.chatshare.test'
NONCE = 'synthetic-cleanup-browser-nonce-000001'
SECRET_MARKER = 'synthetic-private-transport-cookie'


def cleanup_api():
    try:
        module = importlib.import_module('utils.retention_cleanup')
    except ModuleNotFoundError as exc:
        assert exc.name != 'utils.retention_cleanup', 'Missing retention cleanup of released formal binding generations'
        raise
    for name in ('get_job', 'list_results', 'run_pending', 'delete_resource'):
        assert callable(getattr(module, name, None)), 'Missing retention cleanup seam: ' + name
    return module


@contextmanager
def bound(context):
    handle = chat_access._current.set(context)
    try:
        yield
    finally:
        chat_access._current.reset(handle)


def save(context, conv):
    with bound(context):
        assert chat_access.save_conversation(context.owner, conv, 'Synthetic title', '2027-01-15T00:00:00Z')


def customer(name):
    email = name + '@example.test'
    store.create_user_with_trial(email, password_hash='synthetic', seed=name,
                                 status='active', trial_tier='plus', trial_total=3)
    return email


def purchase(email, oid, now, *, days=30):
    store.create_order(oid, email, 'plus-shared-1m', '39')
    with store._connect() as conn:
        conn.execute('UPDATE orders SET created_at=? WHERE order_id=?', (now, oid))
    assert store.activate_order(oid, now + days * DAY)
    entitlement = ledger.sync_user_entitlements(email, now)['entitlements'][0]
    result = ledger.activate_entitlement(email, entitlement['entitlement_id'], now)
    assert result['status'] == 'active'
    with store._connect() as conn:
        seat = seat_store.get(conn, entitlement['entitlement_id'])
    return chat_access.ChatAccess(store.get_user_auth(email)['user_id'], seat.entitlement_id,
                                  'plus', seat.account_id, seat.generation)


@pytest.fixture
def fleet(db, monkeypatch, tmp_path):
    clock = [NOW]
    monkeypatch.setattr(store.time, 'time', lambda: clock[0])
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    monkeypatch.setattr(configs, 'chat_hosts', {'plus': HOST})
    monkeypatch.setattr(configs, 'audit_db_path', str(tmp_path / 'audit.db'), raising=False)
    monkeypatch.setattr(resource_proxy, '_handles', {})
    seed_lifecycle._fleet_health()
    store.upsert_account('synthetic-pool-credential', plan_type='plus', status='healthy')
    prepared_memory_off('synthetic-pool-credential', now=NOW)
    email, peer_email = customer('cleanup-owner'), customer('cleanup-peer')
    owner = purchase(email, 'owner-order', NOW)
    peer = purchase(peer_email, 'peer-order', NOW, days=90)
    assert owner.account_id == peer.account_id
    save(owner, 'target-conversation')
    save(peer, 'peer-conversation')
    store.upsert_conversation('unknown-legacy-conversation', 'unknown-owner', owner.account_id, 'Unknown', 'old', 'old')
    with store._connect() as conn:
        conn.execute('UPDATE trial_grants SET used=2 WHERE email=?', (email,))
    assert audit.record('tc012.fixture', subject=audit.subject_id(email))
    store.create_user_session('cleanup-device', email, now=NOW, expires_at=NOW + 100 * DAY)
    code = chat_sessions.issue_exchange('cleanup-device', owner.entitlement_id, HOST, NONCE, now=NOW)
    secret = chat_sessions.consume_exchange(code, HOST, NONCE, now=NOW)
    assert secret and chat_sessions.authorize_session(secret, HOST, now=NOW)
    return SimpleNamespace(clock=clock, owner=owner, peer=peer, email=email, secret=secret,
                           release_at=NOW + 34 * DAY)


def release(fleet):
    fleet.clock[0] = fleet.release_at
    ledger.sync_user_entitlements(fleet.email, fleet.release_at)
    with store._connect() as conn:
        seat = seat_store.get(conn, fleet.owner.entitlement_id)
    assert seat.released and seat.generation > fleet.owner.generation
    return seat


def job_for(api, fleet):
    job = api.get_job(fleet.owner.entitlement_id, fleet.owner.generation)
    assert job, 'Seat release must durably capture its ended ownership generation'
    assert job['owner'] == fleet.owner.owner
    assert job['account_id'] == fleet.owner.account_id
    assert job['generation'] == fleet.owner.generation
    return job


def protected_facts(fleet):
    with store._connect() as conn:
        orders = conn.execute('SELECT order_id,amount,status,expires_at FROM orders ORDER BY order_id').fetchall()
        used = conn.execute('SELECT email,used FROM trial_grants ORDER BY email').fetchall()
    return orders, used, audit.recent(), store.list_notifications(fleet.email, strict=True)


@pytest.fixture
def upstream():
    state = SimpleNamespace(calls=[], statuses={}, on_delete=None)
    class Handler(BaseHTTPRequestHandler):
        def do_DELETE(self):
            kind, resource_id = self.path.lstrip('/').split('/', 1)
            state.calls.append((kind, unquote(resource_id)))
            if state.on_delete:
                state.on_delete()
            code = state.statuses.get(unquote(resource_id), 200)
            if code == 'disconnect':
                self.connection.close()
                self.close_connection = True
                return
            self.send_response(code)
            self.end_headers()
        def log_message(self, *args):
            pass
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    async def delete_resource(account_id, kind, resource_id):
        request = urllib.request.Request(
            f'http://127.0.0.1:{server.server_port}/{quote(kind)}/{quote(resource_id)}', method='DELETE')
        try:
            with urllib.request.urlopen(request, timeout=2) as response:
                return response.status
        except urllib.error.HTTPError as exc:
            return exc.code
        except OSError as exc:
            raise OSError(SECRET_MARKER) from exc
        except Exception as exc:
            raise RuntimeError(SECRET_MARKER) from exc
    state.delete_resource = delete_resource
    try:
        yield state
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def run(api, fleet, upstream, monkeypatch, *, rounds=1):
    monkeypatch.setattr(api, 'delete_resource', upstream.delete_resource)
    for index in range(rounds):
        asyncio.run(api.run_pending(now=fleet.release_at + index * DAY))


def test_tc_012_expiry_revokes_chat_but_keeps_website_session_control(fleet):
    assert chat_sessions.authorize_session(fleet.secret, HOST, now=NOW + 30 * DAY) is None
    assert any(row['sid'] == 'cleanup-device' and not row.get('revoked_at')
               for row in store.list_user_sessions(fleet.email))
    with store._connect() as conn:
        seat = seat_store.get(conn, fleet.owner.entitlement_id)
        assert seat_store.retained(conn, seat, fleet.email, 'plus', NOW + 31 * DAY)


def test_tc_012_renewal_inside_retention_restores_same_generation_control(fleet):
    renewed_at = NOW + 31 * DAY
    fleet.clock[0] = renewed_at
    prepared_memory_off('synthetic-pool-credential', now=renewed_at)
    renewed = purchase(fleet.email, 'renewal-order', renewed_at)
    assert renewed.account_id == fleet.owner.account_id and renewed.generation == fleet.owner.generation
    assert chat_sessions.authorize_session(fleet.secret, HOST, now=renewed_at)


def test_tc_012_release_and_cleanup_job_are_one_transaction(fleet):
    api = cleanup_api()
    with store._connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        ledger.sync_on_conn(conn, fleet.email, fleet.release_at)
        assert seat_store.get(conn, fleet.owner.entitlement_id).released
        conn.rollback()
    assert api.get_job(fleet.owner.entitlement_id, fleet.owner.generation) is None
    with store._connect() as conn:
        assert not seat_store.get(conn, fleet.owner.entitlement_id).released
    release(fleet)
    first = job_for(api, fleet)
    ledger.sync_user_entitlements(fleet.email, fleet.release_at + 1)
    assert job_for(api, fleet)['job_id'] == first['job_id']


@pytest.mark.parametrize('status,state', [(200, 'deleted'), (404, 'absent')])
def test_tc_012_only_confirmed_ended_owner_is_deleted_after_release(fleet, upstream, monkeypatch, status, state):
    api = cleanup_api()
    release(fleet)
    job = job_for(api, fleet)
    before = protected_facts(fleet)
    upstream.statuses['target-conversation'] = status
    def released_before_network():
        with store._connect() as conn:
            assert seat_store.get(conn, fleet.owner.entitlement_id).released
    upstream.on_delete = released_before_network
    run(api, fleet, upstream, monkeypatch, rounds=2)
    assert upstream.calls == [('conversation', 'target-conversation')]
    result = next(row for row in api.list_results(job['job_id']) if row['resource_id'] == 'target-conversation')
    assert result['state'] == state and result['attempts'] == 1
    assert protected_facts(fleet) == before
    assert store.list_seed_conversations(fleet.peer.owner)[0]['conv_id'] == 'peer-conversation'
    assert store.list_seed_conversations('unknown-owner')[0]['conv_id'] == 'unknown-legacy-conversation'


def test_tc_012_same_account_new_generation_is_not_old_cleanup_authority(fleet, upstream, monkeypatch):
    api = cleanup_api()
    release(fleet)
    old_job = job_for(api, fleet)
    prepared_memory_off('synthetic-pool-credential', now=fleet.release_at)
    rebound = purchase(fleet.email, 'new-generation-order', fleet.release_at)
    assert rebound.account_id == fleet.owner.account_id and rebound.generation > fleet.owner.generation
    save(rebound, 'target-conversation')
    save(rebound, 'new-generation-conversation')
    run(api, fleet, upstream, monkeypatch)
    assert upstream.calls == [], 'An ended generation cannot delete an actively referenced newer generation'
    with bound(rebound):
        assert {'target-conversation', 'new-generation-conversation'} <= {row['id'] for row in chat_access.history()}
    assert api.get_job(fleet.owner.entitlement_id, fleet.owner.generation)['job_id'] == old_job['job_id']


def test_tc_012_delete_rechecks_current_ownership_instead_of_job_snapshot(fleet, upstream, monkeypatch):
    api = cleanup_api()
    release(fleet)
    job_for(api, fleet)
    # A real ownership reconciliation after enqueue invalidates the old deletion claim.
    with store._connect() as conn:
        conn.execute('UPDATE conversations SET seed=? WHERE conv_id=?', (fleet.peer.owner, 'target-conversation'))
    run(api, fleet, upstream, monkeypatch)
    assert upstream.calls == []
    assert 'target-conversation' in {row['conv_id'] for row in store.list_seed_conversations(fleet.peer.owner)}


def test_tc_012_inflight_dependency_prevents_resource_deletion_without_holding_seat(fleet, upstream, monkeypatch):
    email = customer('research-user')
    reservation = trials.reserve('research-user', trial_host=True)
    task = experience_tasks.attach_attempt('inflight-task', email=email, seed='research-user',
        account_id=fleet.owner.account_id, reservation_id=reservation, kind='research', now=NOW,
        chat_user_id=store.get_user_auth(email)['user_id'])
    lease = experience_tasks.acquire_lease(task.attempt_id, owner='test-runner', now=NOW)
    assert experience_tasks.record_submission(task.attempt_id, lease, now=NOW)
    assert experience_tasks.observe(task.attempt_id, lease, status='running', now=NOW,
                                    conversation_id='target-conversation', upstream_task_id='synthetic-task')
    api = cleanup_api()
    release(fleet)
    run(api, fleet, upstream, monkeypatch)
    assert upstream.calls == []
    assert experience_tasks.get_task(task.attempt_id).depends_on_account
    with store._connect() as conn:
        assert seat_store.get(conn, fleet.owner.entitlement_id).released


def test_tc_012_unknown_shared_files_are_not_guessed_from_upload_handles(fleet, upstream, monkeypatch):
    api = cleanup_api()
    url = 'https://files.oaiusercontent.com/shared-file/raw?sig=synthetic-only'
    handles = [resource_proxy.register_upload_url(url, owner.owner, 'synthetic-pool-credential')
               for owner in (fleet.owner, fleet.peer)]
    assert all(handles)
    release(fleet)
    run(api, fleet, upstream, monkeypatch)
    assert upstream.calls == [('conversation', 'target-conversation')]
    assert set(handles) <= resource_proxy._handles.keys()


def test_tc_012_network_failure_is_bounded_sanitized_and_does_not_reduce_supply(fleet, upstream, monkeypatch, caplog):
    api = cleanup_api()
    release(fleet)
    job = job_for(api, fleet)
    upstream.statuses['target-conversation'] = 'disconnect'
    before = protected_facts(fleet)
    run(api, fleet, upstream, monkeypatch, rounds=8)
    counts = Counter(upstream.calls)
    assert 1 <= counts[('conversation', 'target-conversation')] <= 3
    results = api.list_results(job['job_id'])
    result = next(row for row in results if row['resource_id'] == 'target-conversation')
    assert result['state'] in ('failed', 'skipped')
    assert result['attempts'] == counts[('conversation', 'target-conversation')]
    assert SECRET_MARKER not in json.dumps(results) + caplog.text
    assert protected_facts(fleet) == before
    prepared_memory_off('synthetic-pool-credential', now=fleet.release_at)
    new = purchase(customer('new-customer'), 'new-customer-order', fleet.release_at)
    assert new.account_id == fleet.owner.account_id



def test_tc_012_concurrent_paid_renewal_is_rechecked_before_release(fleet, monkeypatch):
    # A payment writer wins first; expiry reconciliation must read its committed
    # renewal, not a pre-lock candidate scan. No eligibility decision is mocked.
    renewed_at = NOW + 31 * DAY
    fleet.clock[0] = renewed_at
    store.create_order('racing-renewal', fleet.email, 'plus-shared-1m', '39')
    opened = threading.Event()
    real_connect = store._connect
    def observed_connect():
        conn = real_connect()
        if threading.current_thread().name.startswith('expiry-worker'):
            opened.set()
        return conn
    monkeypatch.setattr(store, '_connect', observed_connect)
    with real_connect() as conn, ThreadPoolExecutor(max_workers=1, thread_name_prefix='expiry-worker') as pool:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute("UPDATE orders SET status='paid',created_at=?,updated_at=?,expires_at=? WHERE order_id=?",
                     (renewed_at, renewed_at, renewed_at + 30 * DAY, 'racing-renewal'))
        pending = pool.submit(ledger.sync_user_entitlements, fleet.email, fleet.release_at)
        try:
            assert opened.wait(2), 'Reconciliation did not reach its real connection'
        finally:
            conn.commit()
        assert pending.result(timeout=5)['entitlements'][0]['expires_at'] == renewed_at + 30 * DAY
    with real_connect() as conn:
        seat = seat_store.get(conn, fleet.owner.entitlement_id)
        assert not seat.released and seat.generation == fleet.owner.generation
    api = cleanup_api()
    assert api.get_job(fleet.owner.entitlement_id, fleet.owner.generation) is None
