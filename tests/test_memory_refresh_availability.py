"""Account-bound Memory proof, maintenance cancellation and bounded CAS recovery.

All account/lease/version writes use real SQLite. Only official settings
transport and the access-token resolver are deterministic local adapters.
"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from gateway import memory_policy
from utils import configs, credential_maintenance as maintenance, fleet_health, store

NOW = 1_800_000_000
TOKEN = 'sess-synthetic-memory-availability'
OFF = {'sunshine': False, 'moonshine': False}


@pytest.fixture
def environment(db, monkeypatch, make_access_token):
    clock = [NOW]
    monkeypatch.setattr(store.time, 'time', lambda: clock[0])
    monkeypatch.setattr(configs, 'chatgpt_base_url_list', ['https://memory.invalid'])
    monkeypatch.setattr(fleet_health, '_resolve_proxy', lambda _: None)
    access = make_access_token(exp=NOW + 7200)
    store.upsert_account(TOKEN, plan_type='plus', status='healthy', refresh_info=json.dumps({
        'credential_set': {'session_token': TOKEN, 'access_token': access}}))
    state = SimpleNamespace(clock=clock, settings=OFF.copy(), patch_status=200, reads=0, released=0)

    class Response:
        headers = {'Content-Type': 'application/json'}
        def __init__(self, status=200):
            self.status_code = status
        def json(self):
            return {'settings': state.settings.copy()}

    class Transport:
        def __init__(self, *_): pass
        async def get(self, impersonate, url, **kwargs):
            assert url.endswith('/backend-api/settings/user')
            state.reads += 1
            return Response()
        async def patch(self, impersonate, url, **kwargs):
            assert '/backend-api/settings/account_user_setting?' in url
            if state.patch_status == 200:
                state.settings[url.split('feature=')[1].split('&')[0]] = False
            return Response(state.patch_status)
        async def release(self):
            state.released += 1

    async def verify(token):
        return maintenance.bundle_for(store.get_account_snapshot(token=token))['access_token']
    monkeypatch.setattr(fleet_health, '_ProbeTransport', Transport)
    monkeypatch.setattr(fleet_health, 'verify_token', verify)
    state.access = lambda serial: make_access_token(exp=NOW + 7200 + serial, iat=NOW + serial)
    return state


def proof(token=TOKEN):
    return store.get_probe_dimensions(token)['dimensions']['memory_policy']


async def paused(environment, monkeypatch):
    assert (await fleet_health._maintain_memory_policy(TOKEN))['status'] == 'ok'
    environment.clock[0] += 600
    start, finish = asyncio.Event(), asyncio.Event()
    original = fleet_health.verify_token
    async def verify(token):
        start.set()
        await finish.wait()
        return await original(token)
    monkeypatch.setattr(fleet_health, 'verify_token', verify)
    task = asyncio.create_task(fleet_health._maintain_memory_policy(TOKEN))
    await asyncio.wait_for(start.wait(), 2)
    return task, finish


async def test_pending_recheck_keeps_original_proof_for_existing_only(environment, monkeypatch):
    task, finish = await paused(environment, monkeypatch)
    try:
        current = proof()
        assert current['status'] == 'refresh_pending'
        assert current['last_verified_off']['checked_at'] == NOW
        assert current['checked_at'] == NOW + 600
        assert not store.account_memory_ready(TOKEN)
        assert store.account_memory_ready(TOKEN, existing=True)
        # Repeating pending markers cannot slide or extend the old proof's TTL.
        store.set_memory_policy(TOKEN, {'status': 'refresh_pending'}, NOW + 700)
        assert proof()['last_verified_off']['checked_at'] == NOW
        assert store.account_memory_ready(TOKEN, existing=True, now=NOW + memory_policy.MEMORY_PROOF_SECONDS)
        assert not store.account_memory_ready(TOKEN, existing=True, now=NOW + memory_policy.MEMORY_PROOF_SECONDS + 1)
    finally:
        finish.set()
        assert (await asyncio.wait_for(task, 2))['status'] == 'ok'


@pytest.mark.parametrize('terminal', ['failed', 'unknown'])
async def test_terminal_verdict_cannot_borrow_previous_proof(environment, monkeypatch, terminal):
    task, finish = await paused(environment, monkeypatch)
    try:
        store.set_memory_policy(TOKEN, {'status': terminal, 'reason': 'settings_unavailable'}, NOW + 600)
        assert 'last_verified_off' not in proof()
        assert not store.account_memory_ready(TOKEN, existing=True)
    finally:
        finish.set()
        await asyncio.wait_for(task, 2)


async def test_observed_memory_on_failure_closes_existing_access(environment):
    await fleet_health._maintain_memory_policy(TOKEN)
    environment.settings['sunshine'] = True
    environment.patch_status = 403
    assert (await fleet_health._maintain_memory_policy(TOKEN))['status'] == 'failed'
    assert not store.account_memory_ready(TOKEN, existing=True)
    assert 'last_verified_off' not in proof()


async def test_cancelled_check_persists_terminal_unknown(environment, monkeypatch):
    task, _ = await paused(environment, monkeypatch)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert proof()['status'] == 'unknown'
    assert proof()['reason'] == 'verification_cancelled'
    assert not store.account_memory_ready(TOKEN, existing=True)


async def test_access_resolution_failure_closes_pending_proof(environment, monkeypatch):
    await fleet_health._maintain_memory_policy(TOKEN)
    async def broken(_):
        raise TimeoutError('synthetic credential resolver failure')
    monkeypatch.setattr(fleet_health, 'verify_token', broken)
    assert (await fleet_health._maintain_memory_policy(TOKEN))['status'] == 'unknown'
    assert proof()['status'] == 'unknown'
    assert not store.account_memory_ready(TOKEN, existing=True)


@pytest.mark.parametrize('pending', [False, True])
async def test_normal_st_rotation_preserves_committed_account_fact_without_extending_ttl(environment, pending):
    assert (await fleet_health._maintain_memory_policy(TOKEN))['status'] == 'ok'
    original = proof()
    if pending:
        store.set_memory_policy(TOKEN, {'status': 'refresh_pending'}, NOW + 45)
    # Real shared lease and generation bump, as used by frontend prewarming.
    lease = maintenance.acquire(TOKEN, 'st')
    rotated = maintenance.succeed(lease, {'access_token': environment.access(1),
                                       'session_token': 'sess-synthetic-memory-rotated'})
    assert rotated['credential_version'] > original['credential_version']
    assert rotated['account_id'] == original['account_id']
    assert store.account_memory_ready(rotated['token'], existing=True, now=NOW + 60)
    assert store.account_memory_ready(rotated['token'], now=NOW + 60) is (not pending)
    stored = proof(rotated['token'])
    assert (stored['last_verified_off'] if pending else stored)['checked_at'] == NOW
    assert not store.account_memory_ready(rotated['token'], existing=True, now=NOW + 1801)


async def test_deleted_reimported_account_cannot_inherit_committed_proof(environment):
    await fleet_health._maintain_memory_policy(TOKEN)
    prior = proof()
    store.delete_account(TOKEN)
    store.upsert_account(TOKEN, status='healthy', plan_type='plus')
    assert store.get_account(TOKEN)['account_id'] != prior['account_id']
    assert not store.account_memory_ready(TOKEN, existing=True)
    # Even a stale row accidentally restored under the same token is rejected.
    store.set_probe_dimensions(TOKEN, json.dumps({'dimensions': {'memory_policy': prior}}), NOW)
    assert not store.account_memory_ready(TOKEN, existing=True)


async def test_readback_generation_race_retries_once_against_current_credentials(environment, monkeypatch):
    prepare = memory_policy.prepare_memory_policy
    calls = []
    async def raced(*args, **kwargs):
        result = await prepare(*args, **kwargs)
        calls.append(result)
        if len(calls) == 1:
            maintenance.succeed(maintenance.acquire(TOKEN, 'st'), {'access_token': environment.access(1)})
        return result
    monkeypatch.setattr(memory_policy, 'prepare_memory_policy', raced)
    assert (await fleet_health._maintain_memory_policy(TOKEN))['status'] == 'ok'
    assert len(calls) == 2 and environment.reads == 4
    assert proof()['credential_version'] == store.get_account(TOKEN)['credential_version']
    assert store.account_memory_ready(TOKEN)


async def test_continuous_rotation_has_bounded_retry_without_accepting_stale_readback(environment, monkeypatch):
    prepare = memory_policy.prepare_memory_policy
    calls = []
    async def raced(*args, **kwargs):
        result = await prepare(*args, **kwargs)
        calls.append(result)
        maintenance.succeed(maintenance.acquire(TOKEN, 'st'), {'access_token': environment.access(len(calls))})
        return result
    monkeypatch.setattr(memory_policy, 'prepare_memory_policy', raced)
    assert (await fleet_health._maintain_memory_policy(TOKEN))['status'] == 'unknown'
    assert len(calls) == 2 and environment.released == 2
    assert not store.account_memory_ready(TOKEN)


async def test_newer_generation_failure_is_not_retried_over(environment, monkeypatch):
    prepare = memory_policy.prepare_memory_policy
    calls = []
    async def raced(*args, **kwargs):
        result = await prepare(*args, **kwargs)
        calls.append(result)
        maintenance.succeed(maintenance.acquire(TOKEN, 'st'), {'access_token': environment.access(1)})
        store.set_memory_policy(TOKEN, {'status': 'failed', 'reason': 'newer_verified_failure'}, NOW)
        return result
    monkeypatch.setattr(memory_policy, 'prepare_memory_policy', raced)
    assert (await fleet_health._maintain_memory_policy(TOKEN))['status'] == 'unknown'
    assert len(calls) == 1
    assert proof()['reason'] == 'newer_verified_failure'
    assert not store.account_memory_ready(TOKEN, existing=True)
