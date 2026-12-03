"""Recovery and coordination checks beyond the independently owned contract."""
import importlib.util
from pathlib import Path

import pytest

from utils import credential_maintenance as maintenance, fleet_health, import_qualification as queue, store

_path = Path(__file__).parent / 'acceptance/chatshare/test_tc_003_qualification.py'
_spec = importlib.util.spec_from_file_location('qualification_support', _path)
support = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(support)
env = support.env


async def test_import_rejects_logged_out_website_despite_successful_api(env, make_access_token):
    payload = support.session(env, make_access_token)
    env.records[-1]['_website_override'] = {'authStatus': 'logged_out'}
    prepared, _ = await support.submit(payload)
    await queue.run_pending_imports(now=support.NOW)
    result = support.qualification(await support.report(prepared))
    assert result['state'] != 'qualified'
    assert result['reason'] == 'session_unauthenticated'
    assert support.account(payload)['status'] != 'healthy'


async def test_free_import_qualifies_and_is_not_paid_sale_inventory(env, make_access_token):
    from utils import pool_inventory
    payload = support.session(env, make_access_token)
    payload['account']['planType'] = 'free'
    payload['accessToken'] = make_access_token(email=payload['user']['email'],
        account_id=payload['account']['id'], user_id=payload['user']['id'],
        plan_type='free', exp=support.NOW + 7200)
    env.records[-1].update(payload)
    prepared, _ = await support.submit(payload)
    await queue.run_pending_imports(now=support.NOW)
    assert support.qualification(await support.report(prepared))['state'] == 'qualified'
    account = support.account(payload)
    assert account['status'] == 'healthy' and account['plan_type'] == 'free'
    inventory = pool_inventory.snapshot(now=support.NOW)
    row = inventory['rows'][0]
    assert row['offers'] == [] and row['accepts_new']
    assert row['used'] == row['vacant'] == 0
    assert inventory['free_supply'] == {'accounts': 1, 'ready': 1, 'mounts': 0}
    assert all(supply['accounts'] == 0 for supply in inventory['supply'])


async def test_prolite_import_qualifies_as_a_supported_upstream_plan(env, make_access_token):
    payload = support.session(env, make_access_token)
    payload['account']['planType'] = 'prolite'
    payload['accessToken'] = make_access_token(email=payload['user']['email'],
        account_id=payload['account']['id'], user_id=payload['user']['id'],
        plan_type='prolite', exp=support.NOW + 7200)
    env.records[-1].update(payload)
    prepared, _ = await support.submit(payload)
    await queue.run_pending_imports(now=support.NOW)
    result = support.qualification(await support.report(prepared))
    assert result == {'state': 'qualified', 'reason': 'ok', 'checked_at': support.NOW}
    account = support.account(payload)
    assert account['status'] == 'healthy' and account['plan_type'] == 'prolite'


@pytest.mark.parametrize('value', ['pro lite', 'pro-lite', 'pro_lite'])
def test_prolite_plan_aliases_are_normalized(value):
    assert fleet_health._normalize_plan_type(value) == 'prolite'


@pytest.mark.parametrize('value', [None, '', 'enterprise', 'pro max'])
def test_unknown_plan_types_remain_unverifiable(value):
    assert fleet_health._normalize_plan_type(value) is None


async def test_import_checks_overlap_and_every_item_finishes(env, make_access_token, monkeypatch):
    import asyncio
    payloads = [support.session(env, make_access_token, suffix=str(i)) for i in range(10)]
    prepared, _ = await support.submit(payloads)
    active = peak = 0
    original = fleet_health.qualify_import

    async def probe(*args):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(.01)
            return await original(*args)
        finally:
            active -= 1

    monkeypatch.setattr(fleet_health, 'qualify_import', probe)
    await queue.run_pending_imports(now=support.NOW)
    result = await support.report(prepared)
    assert peak > 1, 'Batch qualification must run concurrently'
    assert result['completed'] == 10 and not result['pending']


async def test_repeated_network_failure_has_terminal_verdict(env, make_access_token, monkeypatch):
    payload = support.session(env, make_access_token)
    prepared, _ = await support.submit(payload)

    async def unavailable(*args):
        return {'state': 'retry_wait', 'reason': 'probe_unavailable'}

    monkeypatch.setattr(fleet_health, 'qualify_import', unavailable)
    for i in range(4):
        await queue.run_pending_imports(now=support.NOW + i * 181)
    result = await support.report(prepared)
    assert not result['pending'] and result['completed'] == 1
    assert result['items'][0]['qualification'] == dict(state='rejected', reason='probe_unavailable', checked_at=support.NOW + 362)


async def test_timeout_finishes_claim_instead_of_leaving_running(env, make_access_token, monkeypatch):
    import asyncio
    payload = support.session(env, make_access_token)
    prepared, _ = await support.submit(payload)

    async def timeout(*args):
        raise asyncio.TimeoutError()

    monkeypatch.setattr(queue, '_run_item', timeout)
    await queue.run_pending_imports(now=support.NOW)
    result = await support.report(prepared)
    assert result['items'][0]['qualification']['state'] != 'running'


async def test_stopped_credential_does_not_retry_forever(env, make_access_token):
    payload = support.session(env, make_access_token)
    prepared, _ = await support.submit(payload)
    lease = maintenance.acquire(payload['sessionToken'], 'st', now=support.NOW)
    maintenance.fail(lease, 'reauth_required', 'invalid_refresh_response', now=support.NOW)
    await queue.run_pending_imports(now=support.NOW)
    result = await support.report(prepared)
    assert not result['pending']
    assert result['items'][0]['qualification']['reason'] == 'credential_reauthentication_required'


async def test_temporary_maintenance_error_is_not_invalid_credential(env, monkeypatch):
    from fastapi import HTTPException
    async def unavailable(token):
        raise HTTPException(503, 'Account credential maintenance unavailable')
    monkeypatch.setattr(fleet_health, 'diagnose_access_token', unavailable)
    _, reason = await fleet_health._diagnose('synthetic')
    assert reason != fleet_health.REASON_AUTH_FAILED


async def test_manual_recheck_completes_failed_import(env, make_access_token, monkeypatch):
    payload = support.session(env, make_access_token)
    prepared, _ = await support.submit(payload)
    with store._connect() as conn:
        conn.execute("UPDATE import_qualification_items SET state='rejected',reason='probe_unavailable'")
        conn.commit()
    result = await support.admin_pool._test_result(payload['sessionToken'])
    assert result['result'] == 'passed'
    assert support.qualification(await support.report(prepared))['state'] == 'qualified'
    assert support.account(payload)['status'] == 'healthy'


async def test_missing_healthy_exit_has_specific_failure(env, make_access_token, monkeypatch):
    from fastapi import HTTPException
    payload = support.session(env, make_access_token)
    prepared, _ = await support.submit(payload)
    def unavailable(token):
        raise HTTPException(503, 'No healthy account exit')
    monkeypatch.setattr(fleet_health, '_resolve_proxy', unavailable)
    for i in range(3):
        await queue.run_pending_imports(now=support.NOW + i * 181)
    assert support.qualification(await support.report(prepared))['reason'] == 'proxy_unavailable'


async def test_crash_after_credential_commit_reprobes_current_generation(env, make_access_token, monkeypatch):
    payload = support.session(env, make_access_token)
    prepared, _ = await support.submit(payload)
    real_finish = queue._finish

    def crash(*args, **kwargs):
        raise SystemExit('synthetic crash after credential commit')

    monkeypatch.setattr(queue, '_finish', crash)
    job = queue._claim(support.NOW, 100)
    with pytest.raises(SystemExit):
        await queue._run_item(job, support.NOW)
    version = support.account(payload)['credential_version']
    assert version > job[3]
    assert support.account(payload)['status'] != 'healthy'
    monkeypatch.setattr(queue, '_finish', real_finish)
    await queue.run_pending_imports(now=support.NOW + 181)
    assert support.qualification(await support.report(prepared))['state'] == 'retry_wait'
    probes_before = len(env.calls)
    monkeypatch.setattr(support.time, 'time', lambda: support.NOW + 242)
    await queue.run_pending_imports(now=support.NOW + 242)
    assert len(env.calls) > probes_before
    assert support.account(payload)['status'] == 'healthy'
    assert store.get_probe_dimensions(payload['sessionToken'])['dimensions']['service']['status'] == 'ok'
    assert not any('/settings/' in c['path'] for c in env.calls)
    assert support.qualification(await support.report(prepared))['state'] == 'qualified'


async def test_maintenance_lease_defers_qualification_without_duplicate_session_exchange(env, make_access_token):
    payload = support.session(env, make_access_token)
    prepared, _ = await support.submit(payload)
    lease = maintenance.acquire(payload['sessionToken'], 'st', now=support.NOW)
    await queue.run_pending_imports(now=support.NOW)
    assert env.calls == []
    assert support.qualification(await support.report(prepared))['state'] == 'retry_wait'
    with store._connect() as conn:
        conn.execute('DELETE FROM credential_leases WHERE account_id=? AND owner=?', (lease.account_id, lease.owner))
    await queue.run_pending_imports(now=support.NOW + 61)
    assert support.account(payload)['status'] == 'healthy'


async def test_generic_health_cannot_bypass_pending_import_qualification(env, make_access_token):
    payload = support.session(env, make_access_token)
    await support.submit(payload)
    status, reason = await fleet_health.check_account_detail(payload['sessionToken'], now=support.NOW)
    assert status == 'unhealthy' and reason == 'import_qualification_pending'
    assert env.calls == []


async def test_report_history_and_durable_csv_survive_preview_cache(env, make_access_token):
    payload = support.session(env, make_access_token)
    payload.pop('sessionToken')
    prepared, _ = await support.submit(payload)
    await queue.run_pending_imports(now=support.NOW)
    support.admin_pool._previews.clear()
    assert queue.recent_batches()[0]['batch_id'] == prepared['preview_id']
    response = await support.admin_pool.import_report(support.request(), preview_id=prepared['preview_id'])
    assert 'web_session_missing' in response.body.decode()
    assert payload['refresh_token'] not in response.body.decode()


@pytest.mark.parametrize('body,expected_state,expected_reason', [
    ({'accounts': {'workspace': {'account': {'account_id': 'workspace', 'plan_type': 'free'}}}}, 'rejected', 'subscription_mismatch'),
    ({'accounts': {'other': {'account': {'account_id': 'other', 'plan_type': 'plus'}}}}, 'retry_wait', 'subscription_unverified'),
    ({'accounts': {'workspace': {'account': {'account_id': 'wrong', 'plan_type': 'plus'}}}}, 'rejected', 'session_identity_mismatch'),
    ({'accounts': {'workspace': {'account': {'account_id': 'workspace', 'plan_type': 'plus', 'is_deactivated': True}}}}, 'rejected', 'subscription_unverified'),
])
async def test_subscription_requires_same_live_workspace(env, make_access_token, body, expected_state, expected_reason):
    payload = support.session(env, make_access_token)
    aid = payload['account']['id']
    # Align fixture workspace names with the generated imported identity.
    import json
    body = json.loads(json.dumps(body).replace('workspace', aid))
    env.records[-1]['_subscription_response'] = body
    prepared, _ = await support.submit(payload)
    await queue.run_pending_imports(now=support.NOW)
    q = support.qualification(await support.report(prepared))
    assert q['state'] == expected_state
    assert q['reason'] == expected_reason
    assert support.account(payload)['status'] != 'healthy'


async def test_subscription_network_failure_is_retryable(env, make_access_token):
    payload = support.session(env, make_access_token)
    env.records[-1]['_subscription_status'] = 503
    prepared, _ = await support.submit(payload)
    await queue.run_pending_imports(now=support.NOW)
    q = support.qualification(await support.report(prepared))
    assert q['state'] == 'retry_wait'
    assert support.account(payload)['status'] != 'healthy'


async def test_import_slow_exit_falls_through_to_healthy_exit_without_settings(env, make_access_token, monkeypatch):
    import asyncio
    payload = support.session(env, make_access_token)
    prepared, _ = await support.submit(payload)
    monkeypatch.setattr(fleet_health, '_proxy_candidates', lambda _: ['slow', 'good'])
    monkeypatch.setattr(fleet_health, 'PROXY_ATTEMPT_TIMEOUT', .02)
    original = fleet_health._qualify_import_once
    attempts = []
    async def once(lease, expected, transport, base):
        attempts.append(transport._proxy_url)
        if transport._proxy_url == 'slow':
            await asyncio.sleep(1)
        return await original(lease, expected, transport, base)
    async def persist(*args): pass
    monkeypatch.setattr(fleet_health, '_qualify_import_once', once)
    monkeypatch.setattr(fleet_health, '_persist_successful_proxy', persist)
    await queue.run_pending_imports(now=support.NOW)
    assert support.qualification(await support.report(prepared))['state'] == 'qualified'
    assert attempts == ['slow', 'good']
    assert not any('/settings/' in c['path'] for c in env.calls)


async def test_import_identity_rejection_does_not_try_other_exits(env, make_access_token, monkeypatch):
    payload = support.session(env, make_access_token)
    env.records[-1]['_me_user'] = 'wrong-user'
    prepared, _ = await support.submit(payload)
    monkeypatch.setattr(fleet_health, '_proxy_candidates', lambda _: ['first', 'second'])
    original = fleet_health._qualify_import_once
    attempts = []
    async def once(lease, expected, transport, base):
        attempts.append(transport._proxy_url)
        return await original(lease, expected, transport, base)
    monkeypatch.setattr(fleet_health, '_qualify_import_once', once)
    await queue.run_pending_imports(now=support.NOW)
    assert support.qualification(await support.report(prepared))['state'] == 'rejected'
    assert attempts == ['first']
