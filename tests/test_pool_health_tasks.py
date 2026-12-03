"""Health-only admission and durable single-account checks (2026-09-24)."""
import asyncio
import json
import threading
import time
import pytest

from gateway import admin_pool
from utils import fleet_health, pool_inventory, seed_lifecycle, store
from test_admin_pool_ops import (authorized, csrf_passes, clean_pool_ops_state,
    seed_account, make_request, payload_of, call, wait_task)


@pytest.mark.parametrize('website,expected', [('failed', 'unhealthy'), ('unknown', 'degraded')])
async def test_website_failure_retires_stale_healthy_status(db, monkeypatch, website, expected):
    token = seed_account('sess-web-admission')
    async def probe(*args, **kwargs):
        fleet_health._last_dimensions[token] = {'checked_at': int(time.time()),
            'dimensions': {'service': {'status': website, 'reason': 'service_path_failed', 'website': website}}}
        return 'inconclusive', 'upstream_error'
    monkeypatch.setattr(admin_pool, '_probe_account', probe)
    result = await admin_pool._test_result(token)
    assert result['result'] != 'passed'
    assert store.get_account(token)['status'] == expected
    assert not pool_inventory.snapshot()['rows'][0]['accepts_new']


def test_late_health_evidence_cannot_overwrite_new_credentials(db):
    token = seed_account('sess-web-generation')
    row = store.get_account_snapshot(token=token)
    assert not store.apply_health_probe(token, 'healthy', 'unhealthy', int(time.time()),
                                        expected_version=row['credential_version'] - 1)
    assert store.get_account(token)['status'] == 'healthy'


def test_missing_shared_settings_does_not_block_healthy_supply(db):
    token = seed_account('sess-health-without-settings')
    with store._connect() as conn:
        conn.execute('DELETE FROM account_probe_dimensions WHERE token=?', (token,))
        conn.commit()
    row = pool_inventory.snapshot()['rows'][0]
    assert row['health'] == 'healthy'
    assert row['accepts_new']
    assert seed_lifecycle.capacity_check('plus', 'shared', seat_count=3)['ok']


def test_old_failed_shared_settings_are_not_health_faults(db):
    token = seed_account('sess-health-old-settings')
    store.set_memory_policy(token, {'status': 'unknown', 'reason': 'settings_unavailable'}, int(time.time()))
    row = pool_inventory.snapshot()['rows'][0]
    assert row['health'] == 'healthy' and row['accepts_new']
    assert 'memory_policy' not in row['dimensions']
    assert not row['health_reasons']


def test_single_check_returns_task_and_persists_result(db, monkeypatch):
    token = seed_account('sess-health-task')
    started, release = threading.Event(), threading.Event()
    async def probe(_):
        started.set()
        while not release.is_set():
            await asyncio.sleep(.01)
        return {'result': 'passed', 'reason': 'ok', 'recovered': True}
    monkeypatch.setattr(admin_pool, '_test_result', probe)
    try:
        response = call(admin_pool.start_test_task(make_request('POST'), anon_id=store.get_account_snapshot(token=token)['account_id'], csrf_token='t'))
        task = payload_of(response)
        assert task['task_id'] and started.wait(2)
        assert admin_pool._task(task['task_id'])['status'] == 'running'
    finally:
        release.set()
    result = wait_task(task['task_id'])
    assert result['results'][0]['result'] == 'passed'
    admin_pool._tasks.clear()
    assert admin_pool._task(task['task_id'])['results'] == result['results']


def test_unexpected_probe_error_becomes_safe_terminal_result(db, monkeypatch):
    token = seed_account('sess-health-crash')
    async def crash(_):
        raise RuntimeError('secret token must not leak')
    monkeypatch.setattr(admin_pool, '_test_result_claimed', crash)
    result = call(admin_pool._test_result(token))
    assert result == {'result': 'inconclusive', 'reason': 'internal_error', 'recovered': False}
    assert 'secret' not in json.dumps(result)


def test_probe_queue_has_bounded_wait(db, monkeypatch):
    monkeypatch.setattr(admin_pool, '_probe_slots', threading.BoundedSemaphore(0))
    monkeypatch.setattr(admin_pool, '_PROBE_TOTAL_TIMEOUT', .02)
    result = call(admin_pool._test_result('test'))
    assert result['reason'] == 'timeout'


async def test_slow_first_exit_does_not_consume_entire_manual_check(db, monkeypatch):
    monkeypatch.setattr(fleet_health, 'PROXY_ATTEMPT_TIMEOUT', .02)
    monkeypatch.setattr(fleet_health, '_identity_of', lambda _: (None, {}))
    monkeypatch.setattr(fleet_health, '_proxy_candidates', lambda _: ['slow', 'good'])
    async def diagnose(_): return 'access', None
    monkeypatch.setattr(fleet_health, '_diagnose', diagnose)
    tried, released = [], []
    class Transport:
        def __init__(self, proxy): self.proxy = proxy
        async def release(self): released.append(self.proxy)
    monkeypatch.setattr(fleet_health, '_ProbeTransport', Transport)
    async def probe(token, access, identity, transport, *args):
        tried.append(transport.proxy)
        if transport.proxy == 'slow': await asyncio.sleep(1)
        return 'healthy', 'ok'
    monkeypatch.setattr(fleet_health, '_probe_dimensions', probe)
    monkeypatch.setattr(fleet_health, 'get_last_dimensions', lambda _: {'dimensions': {'credential': {'status':'ok'}, 'service': {'status':'ok'}}})
    async def persist(*args): pass
    monkeypatch.setattr(fleet_health, '_persist_successful_proxy', persist)
    assert await admin_pool._probe_account('token') == ('passed', 'ok')
    assert tried == released == ['slow', 'good']


def test_single_task_requires_auth_and_csrf(db, monkeypatch):
    import pytest
    from fastapi import HTTPException
    from gateway import admin
    from utils import user_csrf
    from test_admin_pool_ops import REAL_REQUIRE_ADMIN_AUTH, REAL_CSRF_VERIFY
    token = seed_account('sess-task-security')
    aid = store.get_account_snapshot(token=token)['account_id']
    monkeypatch.setattr(admin, 'require_admin_auth', REAL_REQUIRE_ADMIN_AUTH)
    with pytest.raises(HTTPException) as error:
        call(admin_pool.start_test_task(make_request('POST'), anon_id=aid, csrf_token='t'))
    assert error.value.status_code in (401, 403)
    monkeypatch.setattr(admin, 'require_admin_auth', lambda _: None)
    monkeypatch.setattr(user_csrf, 'verify', REAL_CSRF_VERIFY)
    with pytest.raises(HTTPException) as error:
        call(admin_pool.start_test_task(make_request('POST'), anon_id=aid, csrf_token=''))
    assert error.value.status_code == 403
    assert not admin_pool._tasks


def test_diagnostic_can_run_when_current_proxy_binding_is_unavailable(db, monkeypatch):
    from fastapi import HTTPException
    token = seed_account('sess-task-binding')
    def unavailable(_): raise HTTPException(503, 'No healthy account exit')
    monkeypatch.setattr(fleet_health, '_resolve_proxy', unavailable)
    async def probe(*args, **kwargs): return 'inconclusive', 'network_error'
    monkeypatch.setattr(admin_pool, '_probe_account', probe)
    result = call(admin_pool._test_result(token))
    assert result['reason'] == 'network_error'
