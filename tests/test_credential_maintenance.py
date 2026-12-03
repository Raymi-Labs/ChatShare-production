"""Crash recovery and compatibility around the real durable credential boundary."""
import asyncio
import copy
import json
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from chatgpt import refreshToken
from utils import credential_maintenance as maintenance, globals, store

NOW = 1_800_000_000
ST, RT = 'sess-synthetic-own-maintenance', 'rt-synthetic-own-maintenance'


@pytest.fixture
def inventory(db, monkeypatch, make_access_token):
    clock = [NOW]
    monkeypatch.setattr(refreshToken.time, 'time', lambda: clock[0])
    monkeypatch.setattr(globals, 'refresh_map', {})
    monkeypatch.setattr(globals, 'token_list', [])
    monkeypatch.setattr(globals, 'seed_map', {})
    monkeypatch.setattr(globals, 'error_token_list', [])
    monkeypatch.setattr(globals, 'fp_map', {})
    monkeypatch.setattr(globals, 'antiban_dead_tokens', {})
    monkeypatch.setattr(globals, 'antiban_bucket', {})
    monkeypatch.setattr(globals, 'routing_config', {})
    original = make_access_token(exp=NOW + 10)
    renewed = make_access_token(exp=NOW + 7200, iat=NOW)
    def create(token=ST, **extra):
        bundle = {'access_token': original, 'refresh_token': RT, 'client_id': 'synthetic-client', **extra}
        if token.startswith('sess-'):
            bundle['session_token'] = token
        store.upsert_account(token, plan_type='plus', status='healthy',
                             refresh_info=json.dumps({'credential_set': bundle, 'token': original}))
        return store.get_account_snapshot(token=token)
    return SimpleNamespace(clock=clock, create=create, original=original, renewed=renewed)


def test_crash_after_rt_submission_becomes_durable_uncertain_without_replay(inventory, monkeypatch):
    row = inventory.create(RT)
    lease = maintenance.acquire(RT, 'rt')
    maintenance.submitted(lease)
    inventory.clock[0] += maintenance.LEASE_SECONDS + 1
    class NeverClient:
        def __init__(self, **kwargs):
            pytest.fail('Consumed RT must not be resubmitted after a process died')
    monkeypatch.setattr(refreshToken, 'Client', NeverClient)
    with pytest.raises(HTTPException):
        asyncio.run(refreshToken.rt2ac(RT, force_refresh=True))
    current = store.get_account_snapshot(account_id=row['account_id'])
    assert current['status'] == 'unhealthy'
    assert maintenance.metadata(current)['maintenance']['state'] == 'refresh_uncertain'
    inventory.clock[0] += 86400
    with pytest.raises(HTTPException):
        asyncio.run(refreshToken.rt2ac(RT, force_refresh=True))


def test_expired_st_lease_reclaims_but_old_worker_cannot_commit(inventory):
    row = inventory.create()
    old = maintenance.acquire(ST, 'st')
    maintenance.submitted(old)
    inventory.clock[0] += maintenance.LEASE_SECONDS + 1
    current = maintenance.acquire(ST, 'st')
    with pytest.raises(maintenance.MaintenanceUnavailable):
        maintenance.succeed(old, {'access_token': inventory.renewed})
    saved = maintenance.succeed(current, {'access_token': inventory.renewed})
    assert saved['credential_version'] == row['credential_version'] + 1


def test_reimport_same_key_preserves_legacy_version_but_rejects_stale_bundle(inventory):
    row = inventory.create()
    lease = maintenance.acquire(ST, 'st')
    meta = maintenance.metadata(row)
    meta['credential_set']['id_token'] = 'synthetic-new-import'
    store.upsert_account(ST, refresh_info=json.dumps(meta))
    assert store.get_account_snapshot(token=ST)['credential_version'] == row['credential_version']
    with pytest.raises(maintenance.MaintenanceUnavailable):
        maintenance.succeed(lease, {'access_token': inventory.renewed})
    maintenance.fail(lease, 'retry_wait', 'reimported')
    assert maintenance.acquire(ST, 'st').bundle['id_token'] == 'synthetic-new-import'


def test_new_import_unlocks_stopped_channel_but_does_not_assert_chat_health(inventory):
    row = inventory.create(RT)
    lease = maintenance.acquire(RT, 'rt')
    maintenance.fail(lease, 'reauth_required', 'credential_rejected')
    current = store.get_account_snapshot(token=RT)
    meta = maintenance.metadata(current)
    meta['credential_set']['refresh_token'] = 'rt-synthetic-replacement'
    store.upsert_account(RT, refresh_info=json.dumps(meta))
    new = maintenance.acquire(RT, 'rt')
    saved = maintenance.succeed(new, {'access_token': inventory.renewed})
    assert saved['account_id'] == row['account_id'] and saved['status'] == 'unhealthy'
    assert not store.account_memory_ready(RT)


def test_cache_publisher_cannot_erase_maintenance_or_new_access_credential(inventory):
    inventory.create()
    stale = copy.deepcopy(maintenance.metadata(store.get_account_snapshot(token=ST)))
    lease = maintenance.acquire(ST, 'st')
    current = maintenance.succeed(lease, {'access_token': inventory.renewed})
    version = current['credential_version']
    globals.refresh_map[ST] = {**stale, 'timestamp': NOW + 100, 'last_error': 'stale'}
    globals.persist_refresh_map()
    saved = store.get_account_snapshot(token=ST)
    assert saved['credential_version'] == version
    assert maintenance.metadata(saved) == maintenance.metadata(current)


def test_rt_success_retains_independent_st_failure(inventory):
    inventory.create()
    maintenance.fail(maintenance.acquire(ST, 'st'), 'reauth_required', 'credential_rejected')
    row = maintenance.succeed(maintenance.acquire(ST, 'rt'), {'access_token': inventory.renewed})
    state = maintenance._channel(maintenance.metadata(row), 'st', row['credential_version'])
    assert state['state'] == 'reauth_required'
    assert row['status'] == 'unhealthy'
    with pytest.raises(maintenance.MaintenanceUnavailable):
        maintenance.acquire(ST, 'st')


def test_rate_limit_wait_survives_cache_loss_and_respects_retry_after(inventory):
    inventory.create()
    maintenance.fail(maintenance.acquire(ST, 'st'), 'retry_wait', 'rate_limited', retry_after=1200)
    globals.refresh_map.clear()
    inventory.clock[0] += 601
    with pytest.raises(maintenance.MaintenanceUnavailable):
        maintenance.acquire(ST, 'st')
    inventory.clock[0] += 600
    assert maintenance.acquire(ST, 'st')


def test_at_only_expiry_stops_inventory_without_fabricating_renewal(inventory):
    token = inventory.original
    store.upsert_account(token, plan_type='plus', status='healthy')
    inventory.clock[0] += 11
    asyncio.run(maintenance.run_due_maintenance())
    row = store.get_account_snapshot(token=token)
    assert row['status'] == 'unhealthy'
    assert 'refresh_token' not in maintenance.metadata(row).get('credential_set', {})


def test_usage_by_current_token_includes_stable_account_events_once(inventory):
    row = inventory.create()
    store.add_usage_events([('synthetic-user', row['account_id'], 'chat', NOW),
                            ('synthetic-user', ST, 'chat', NOW),
                            ('other', 'another-account', 'chat', NOW)])
    assert store.query_usage_count(account=ST) == 2
    assert store.query_usage_count(account=row['account_id']) == 1
    assert store.query_usage_count(seed='synthetic-user') == 2


def test_transport_late_response_cannot_overwrite_real_upsert_reimport(inventory, monkeypatch):
    row = inventory.create()
    imported = {'access_token': inventory.renewed, 'session_token': ST,
                'refresh_token': 'synthetic-new-rt', 'id_token': 'synthetic-new-id', 'client_id': 'synthetic-client'}
    class Client:
        def __init__(self, **kwargs): pass
        async def get(self, url, **kwargs):
            store.upsert_account(ST, refresh_info=json.dumps({'credential_set': imported, 'token': inventory.renewed}))
            return SimpleNamespace(status_code=200, text=json.dumps({'accessToken': inventory.original}),
                                   headers={}, cookies={})
        async def close(self): pass
    monkeypatch.setattr(refreshToken, 'Client', Client)
    with pytest.raises(HTTPException):
        asyncio.run(refreshToken.sess2ac(ST, force_refresh=True))
    saved = store.get_account_snapshot(account_id=row['account_id'])
    assert maintenance.metadata(saved)['credential_set'] == imported
    assert saved['credential_version'] == row['credential_version']


def test_full_bundle_cas_is_checked_before_transport_submission(inventory):
    row = inventory.create()
    lease = maintenance.acquire(ST, 'st')
    meta = maintenance.metadata(row)
    meta['credential_set']['id_token'] = 'synthetic-new-id'
    store.upsert_account(ST, refresh_info=json.dumps(meta))
    with pytest.raises(maintenance.MaintenanceUnavailable):
        maintenance.submitted(lease)
    with store._connect() as conn:
        assert conn.execute('SELECT submitted FROM credential_leases').fetchone()[0] == 0


def test_explicit_imported_rt_kind_does_not_require_a_legacy_token_length(inventory, monkeypatch):
    from chatgpt import authorization
    inventory.create(RT)
    class Client:
        def __init__(self, **kwargs): pass
        async def post(self, url, **kwargs):
            return SimpleNamespace(status_code=200, text=json.dumps({'access_token': inventory.renewed}),
                                   headers={}, cookies={})
        async def close(self): pass
    monkeypatch.setattr(refreshToken, 'Client', Client)
    assert asyncio.run(authorization.verify_token(RT)) == inventory.renewed


def test_ssr_preserves_renewed_credential_when_following_html_get_fails(inventory, monkeypatch):
    from gateway import frontend_sync
    inventory.create()
    frontend_sync.invalidate_frontend_cache()
    class Jar(dict):
        def set(self, name, value, **kwargs): self[name] = value
    class Session:
        def __init__(self, **kwargs): self.cookies = Jar()
        def get(self, url, **kwargs):
            if url.endswith('/api/auth/session'):
                self.cookies[refreshToken.NEXTAUTH_COOKIE_NAME] = 'synthetic-ssr-new-cookie'
                auth = {'accessToken': inventory.renewed, 'account': {'id': 'acc-123'}, 'user': {'id': 'u-123'}}
                return SimpleNamespace(status_code=200, headers={}, text=json.dumps(auth), json=lambda: auth)
            raise TimeoutError('synthetic root document timeout')
        def close(self): pass
    monkeypatch.setattr(frontend_sync.cffi_requests, 'Session', Session)
    with pytest.raises(frontend_sync.FrontendSessionError):
        asyncio.run(frontend_sync.get_frontend_template(ST, inventory.original, {}, refresh=True))
    row = store.get_account_snapshot(token='sess-synthetic-ssr-new-cookie')
    assert row is not None and maintenance.metadata(row)['token'] == inventory.renewed
    assert frontend_sync.get_cached_frontend(ST, inventory.original) is None
    frontend_sync.invalidate_frontend_cache()


def test_uncertain_rt_is_not_unlocked_by_unrelated_bundle_reimport(inventory):
    row = inventory.create(RT)
    lease = maintenance.acquire(RT, 'rt')
    maintenance.submitted(lease)
    maintenance.fail(lease, 'refresh_uncertain', 'transport_unknown')
    meta = maintenance.metadata(store.get_account_snapshot(token=RT))
    meta['credential_set']['id_token'] = 'synthetic-unrelated-id'
    store.upsert_account(RT, refresh_info=json.dumps(meta))
    with pytest.raises(maintenance.MaintenanceUnavailable):
        maintenance.acquire(RT, 'rt')
    # A different source credential is a real recovery channel.
    meta['credential_set']['refresh_token'] = 'rt-synthetic-new-source'
    store.upsert_account(RT, refresh_info=json.dumps(meta))
    assert maintenance.acquire(RT, 'rt').account_id == row['account_id']


def test_scheduler_batch_limit_and_persistent_cursor_prevent_head_starvation(inventory, monkeypatch):
    calls = []
    for index in range(13):
        inventory.create('sess-synthetic-batch-' + str(index))
    class Client:
        def __init__(self, **kwargs): pass
        async def get(self, url, **kwargs):
            assert kwargs['timeout'] == 15
            calls.append(kwargs['headers']['Cookie'])
            raise TimeoutError('synthetic transient failure')
        async def close(self): pass
    monkeypatch.setattr(refreshToken, 'Client', Client)
    first = asyncio.run(maintenance.run_due_maintenance())
    assert first['checked'] == maintenance.MAX_ACCOUNTS_PER_TICK == 10
    assert len(calls) == 10
    assert store.get_meta(maintenance.CURSOR_KEY)
    # All first-pass failures are due again, and the runtime cache is cold.
    # The durable cursor must nevertheless start with the three unseen rows.
    inventory.clock[0] += 601
    globals.refresh_map.clear()
    asyncio.run(maintenance.run_due_maintenance())
    assert len(calls) == 20
    assert len(set(calls[:13])) == 13


def test_credential_rotation_preserves_runtime_circuit_denial(inventory):
    from chatgpt import authorization
    inventory.create()
    globals.antiban_dead_tokens[ST] = {'reason': 'synthetic circuit denial'}
    row = maintenance.succeed(maintenance.acquire(ST, 'st'),
                              {'access_token': inventory.renewed, 'session_token': 'sess-synthetic-next'})
    assert ST not in globals.antiban_dead_tokens
    assert row['token'] in globals.antiban_dead_tokens
    assert not authorization._account_is_usable(row['token'])


def test_upstream_401_schedules_refresh_before_jwt_expiry_once(inventory, monkeypatch):
    row = inventory.create()
    calls = []
    monkeypatch.setattr(maintenance, 'expiry', lambda bundle: NOW + 7200)
    async def renew(token, kind, *, force=False):
        calls.append((token, kind, force))
        with store._connect() as conn:
            conn.execute('UPDATE accounts SET credential_version=credential_version+1 WHERE account_id=?', (row['account_id'],))
    monkeypatch.setattr(maintenance, 'renew', renew)
    maintenance.request_access_repair(ST)
    maintenance.request_access_repair(ST)
    asyncio.run(maintenance.run_due_maintenance())
    asyncio.run(maintenance.run_due_maintenance())
    assert calls == [(ST, 'st', True)]
