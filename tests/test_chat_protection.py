"""Approved Chat protection promises; synthetic accounts, no upstream traffic."""
import asyncio
import json
import time

import pytest

from utils import configs, store
from utils.antiban import circuit, concurrency, cooldown


@pytest.fixture
def accounts(db, monkeypatch):
    monkeypatch.setattr(configs, 'enable_antiban', True)
    monkeypatch.setattr(configs, 'account_max_concurrency', 1)
    for token in ('credential-one', 'credential-two'):
        store.upsert_account(token, real_email='same@example.invalid', plan_type='plus', status='healthy')
    concurrency._account_semaphores.clear()
    concurrency._account_limits.clear()
    circuit._account_circuits.clear()
    cooldown._account_next_available.clear()
    return 'credential-one', 'credential-two'


def test_multiple_credentials_share_actual_capacity(accounts):
    async def run():
        first = await concurrency.acquire_lease(accounts[0], max_wait=.02)
        try:
            second = await concurrency.acquire_lease(accounts[1], max_wait=.02)
            if second:
                concurrency.release_lease(second)
            assert second is not None
        finally:
            concurrency.release_lease(first)
    asyncio.run(run())


def test_cooldown_survives_memory_loss_and_sibling_credentials(accounts):
    cooldown.extend_cooldown(accounts[0], 120, 'rate_limit')
    cooldown._account_next_available.clear()
    assert cooldown.get_next_available(accounts[1]) >= time.time() + 115


def test_zero_success_interval_keeps_same_second_trial_candidate_healthy(accounts, monkeypatch):
    from utils.seed_lifecycle import _account_healthy
    monkeypatch.setattr(configs, 'account_min_interval_seconds', 0)
    monkeypatch.setattr(time, 'time', lambda: 1_800_000_000.8)
    cooldown.record_request(accounts[0])
    # Trial attachment uses integer ledger timestamps. A zero-duration success
    # must not create a fractional-second "future" cooldown for that predicate.
    assert _account_healthy(accounts[1], 'healthy', 1_800_000_000)


def test_zero_success_interval_preserves_real_failure_backoff(accounts, monkeypatch):
    monkeypatch.setattr(configs, 'account_min_interval_seconds', 0)
    cooldown.extend_cooldown(accounts[0], 120, 'rate_limit')
    before = cooldown.get_next_available(accounts[1])
    cooldown.record_request(accounts[0])
    assert cooldown.get_next_available(accounts[1]) == before


def test_open_circuit_survives_memory_loss(accounts):
    circuit._open_account(accounts[0], 'rate_limit', time.time())
    circuit._account_circuits.clear()
    assert circuit.circuit_state(accounts[1]) is circuit.CircuitState.OPEN


def test_generic_429_never_claims_node_failure():
    assert circuit.classify_429({}, {'error': {'code': 'too_many_requests'}}) == 'account'


def test_protocol_pow_is_not_a_human_challenge():
    assert circuit.classify_response_error(200, {'proofofwork': {'required': True}}) == circuit.REASON_UNCLASSIFIED


def test_user_text_cannot_mark_account_dead():
    assert circuit.classify_response_error(403, 'This topic is banned') != circuit.REASON_ACCOUNT_DEAD


def test_research_quota_preserves_chat_and_survives_restart(accounts):
    from utils.antiban import protection
    protection.report(accounts[0], 'research', 429, {'error': {'code': 'research_limit'}}, {'Retry-After': '120'})
    assert protection.remaining(accounts[1], 'research') >= 115
    assert protection.remaining(accounts[1], 'chat') == 0
    assert cooldown.get_next_available(accounts[1]) <= time.time()


def test_cf_header_is_account_scoped_manual_action(accounts):
    from utils.antiban import protection
    protection.report(accounts[0], 'chat', 403, '', {'cf-mitigated': 'challenge'})
    assert protection.snapshot(accounts[1])['manual_reason'] == 'cf_challenge'
    assert protection.remaining(accounts[1], 'chat') > 0


def test_paid_and_trial_requests_never_queue(accounts):
    async def run():
        leases = await asyncio.wait_for(asyncio.gather(*[
            concurrency.acquire_lease(accounts[i % 2], priority=i % 2, max_wait=0)
            for i in range(30)]), timeout=1)
        assert concurrency.in_flight(accounts[0]) == 30
        for lease in leases:
            concurrency.release_lease(lease)
            concurrency.release_lease(lease)
        assert concurrency.in_flight(accounts[0]) == 0
    asyncio.run(run())


def test_restart_keeps_manual_gate_but_fresh_probe_can_recover(accounts):
    from utils.antiban import protection
    protection.report(accounts[0], 'chat', 403, '', {'cf-mitigated': 'challenge'})
    protection._ephemeral.clear()
    assert protection.remaining(accounts[1], 'download') > 0
    protection.recover(accounts[1])
    assert protection.remaining(accounts[0], 'chat') == 0


def test_same_email_different_workspace_has_separate_capacity(db, monkeypatch):
    import base64
    from utils.antiban import state
    for workspace in ('first', 'second'):
        claims = {'https://api.openai.com/auth': {'chatgpt_account_id': workspace, 'chatgpt_user_id': 'member'}}
        at = 'header.' + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip('=') + '.signature'
        store.upsert_account('key-'+workspace, real_email='same@example.invalid',
            refresh_info=json.dumps({'credential_set': {'access_token': at}}))
    assert state.key('key-first') != state.key('key-second')


def test_rotating_credential_does_not_reset_capacity(accounts):
    from utils.antiban import state
    identity = state.key(accounts[0])
    assert store.rename_account(accounts[0], 'rotated-credential')
    assert state.key('rotated-credential') == identity
    assert state.key(accounts[0]) == identity  # In-flight original context.


def test_research_start_is_idempotent_across_process_memory(accounts):
    from utils.antiban import protection
    body = {'messages': [{'id': 'official-message-1'}], 'system_hints': ['research']}
    assert protection.claim_submission(accounts[0], 'user-one', body)
    protection._ephemeral.clear()
    assert not protection.claim_submission(accounts[1], 'user-one', body)
    assert protection.claim_submission(accounts[1], 'user-two', body)


def test_disconnected_paid_research_remains_in_background_capacity(accounts):
    from utils.antiban import protection, concurrency
    from utils import usage_details
    aid = store.get_account_snapshot(token=accounts[0])['account_id']
    with store._connect() as conn:
        usage_details.migrate(conn)
        conn.execute("INSERT INTO usage_details(request_id,user_id,entitlement_id,generation_kind,outcome,occurred_at,account_id,upstream_task_id) VALUES('job','user','entitlement','research','processing',? ,?,'official-task')", (int(time.time()), aid))
    assert protection.background_research(accounts[1]) == 1
    assert protection.background_research(accounts[1], {'job'}) == 0
    async def run():
        lease = await concurrency.acquire_lease(accounts[0], max_wait=.01)
        assert lease is not None
        assert concurrency.in_flight(accounts[1]) == 1
        concurrency.release_lease(lease)
        assert concurrency.in_flight(accounts[1]) == 0
    asyncio.run(run())
    usage_details.finish('job', outcome='success')
    assert protection.background_research(accounts[0]) == 0


def test_structured_quota_error_survives_sse_200():
    from gateway.generation import _Feedback
    f = _Feedback()
    f.status = 200
    f.observe_event(b'data: {"error":{"code":"research_limit"}}\n\n')
    assert f.error_frame and f.marker == 'research_limit'


def test_split_body_and_free_text_do_not_override_machine_code():
    from gateway.generation import _Feedback
    f = _Feedback()
    f.status = 429
    f.observe_body(b'{"error":{"code":"research_')
    f.observe_body(b'limit","message":"account_deactivated too_many_requests"}}')
    assert f.marker == 'research_limit'


def test_real_start_control_replays_result_without_resubmitting(accounts):
    from types import SimpleNamespace
    from fastapi import HTTPException
    from utils.antiban import protection
    task = SimpleNamespace(account_id='account', conversation_id='conversation',
                           tool_message_id='tool', upstream_task_id='research-task')
    body = {'method': 'tools/call', 'params': {'name': 'skip_sleep', 'arguments': {'session_id': 'research-task'}}}
    key, prior = protection.claim_control(task, body)
    assert prior is None
    with pytest.raises(HTTPException) as exc:
        protection.claim_control(task, body)
    assert exc.value.status_code == 409
    protection.complete_control(key, 200, '{"isError":false,"content":[]}')
    _, prior = protection.claim_control(task, body)
    assert prior['status'] == 200 and json.loads(prior['content'])['isError'] is False
    assert protection.claim_control(task, {'method': 'tools/call', 'params': {'name': 'subscribe'}}) == (None, None)


def test_disconnected_browser_never_gets_queued_admission(accounts):
    from types import SimpleNamespace
    from fastapi import HTTPException
    from gateway.generation import _connected_admission
    from utils.antiban import guard
    async def run():
        first = await concurrency.acquire_lease(accounts[0])
        async def disconnected(): return True
        try:
            with pytest.raises(HTTPException) as error:
                await _connected_admission(SimpleNamespace(is_disconnected=disconnected), accounts[1])
            assert error.value.status_code == 499
        finally:
            concurrency.release_lease(first)
        assert concurrency.in_flight(accounts[0]) == 0
    asyncio.run(run())


def test_expired_feature_cooldown_allows_one_recovery_probe(accounts, monkeypatch):
    from utils.antiban import protection
    now = time.time()
    monkeypatch.setattr(protection.time, 'time', lambda: now)
    protection.report(accounts[0], 'research', 429, {'code': 'research_limit'})
    now += 31
    wait, owner = protection.claim_probe(accounts[0], 'research')
    assert wait == 0 and owner is not None
    assert protection.claim_probe(accounts[1], 'research')[0] > 0
    protection.success(accounts[0], 'research', owner)
    assert protection.claim_probe(accounts[1], 'research') == (0, None)


def test_migrated_exit_rejects_prepared_request_and_releases_slot(monkeypatch):
    from fastapi import HTTPException, Request
    from gateway.generation import admitted_proxy, generation_lifetime
    from utils.antiban import guard
    released = []
    monkeypatch.setattr(guard, 'release_context', released.append)
    ctx = guard.AntibanContext(token='synthetic', enabled=True, bucket_id='new-exit', proxy_url='http://new.invalid')
    @generation_lifetime
    async def handler(request):
        request.state.generation_admission = ctx
        return admitted_proxy(request, 'http://prepared.invalid')
    async def run():
        request = Request({'type': 'http', 'headers': []})
        with pytest.raises(HTTPException) as error:
            await handler(request)
        assert error.value.status_code == 503
        assert error.value.detail['code'] == 'account_route_changed'
        assert released == [ctx]
    asyncio.run(run())


def test_split_credentials_converge_and_migrate_together(accounts, monkeypatch):
    from utils import globals
    from utils.antiban import bucket
    monkeypatch.setattr(globals, 'antiban_bucket', {'buckets': {
        'old': {'accounts': [accounts[0]], 'proxy_url': 'http://old.invalid'},
        'new': {'accounts': [accounts[1]], 'proxy_url': 'http://new.invalid'},
        'next': {'accounts': [], 'proxy_url': 'http://next.invalid'}},
        'account_index': dict(zip(accounts, ('old', 'new'))),
        'account_since': dict(zip(accounts, (1, 2)))})
    bindings = []
    monkeypatch.setattr(bucket, '_persist', lambda: None)
    monkeypatch.setattr(bucket, 'update_single_binding', lambda token, **kw: bindings.append((token, kw['proxy_url'])))
    monkeypatch.setattr(bucket, '_bind_node_account', lambda *_: None)
    monkeypatch.setattr(bucket, '_unbind_node_account', lambda *_: None)
    assert bucket.assign_account(accounts[0]) == 'new'
    assert bucket.get_bucket_proxy(accounts[0]) == bucket.get_bucket_proxy(accounts[1]) == 'http://new.invalid'
    bucket._move_account(accounts[1], 'next', now=time.time(), reason=bucket.REASON_NODE_UNUSABLE)
    assert bucket.get_bucket_proxy(accounts[0]) == bucket.get_bucket_proxy(accounts[1]) == 'http://next.invalid'
    assert bindings == [(accounts[0], 'http://new.invalid'), (accounts[0], 'http://next.invalid'), (accounts[1], 'http://next.invalid')]


@pytest.mark.parametrize('cached_proxy,ttl', [('http://old.invalid', 300), ('http://prepared.invalid', 0)])
def test_generation_does_not_reuse_sentinel_from_other_exit_or_disabled_cache(monkeypatch, cached_proxy, ttl):
    from gateway import f_conversation_gateway as fc
    from test_relay_diagnostics import _request, BODY, _FakeClient, _FakeUpstreamResponse
    from utils.antiban import guard
    clients = []
    sentinel_proxies = []
    fake = _FakeClient(_FakeUpstreamResponse([b'data: [DONE]\n\n']))
    async def context(*_):
        return {}, {'proxy_url': 'http://prepared.invalid', 'impersonate': 'chrome'}, {}, 'access'
    async def resolve(*_):
        return 'account'
    async def noop(*_, **__):
        return None
    async def sentinel(request, access, token, headers, fp, cookies):
        sentinel_proxies.append(fp['proxy_url'])
        return 'fresh', '', '', fake, fake, '', ''
    def client(**kwargs):
        clients.append(kwargs['proxy'])
        return fake
    monkeypatch.setattr(fc, 'resolve_seed_token', lambda _: 's' * 45)
    monkeypatch.setattr(fc, 'enforce_tier', lambda *_: None)
    monkeypatch.setattr(fc, 'enforce_work_policy', noop)
    monkeypatch.setattr(fc, 'get_real_req_token_wrapper', resolve)
    monkeypatch.setattr(fc, '_upstream_context', context)
    monkeypatch.setattr(fc, 'admit_generation', noop)
    monkeypatch.setattr(fc, 'get_fp', lambda _: {'proxy_url': 'http://migrated.invalid'})
    monkeypatch.setattr(fc, '_server_sentinel', sentinel)
    monkeypatch.setattr(fc, 'Client', client)
    monkeypatch.setattr(fc, 'pick_chatgpt_base_url', lambda: 'https://upstream.test')
    monkeypatch.setattr(fc, '_sentinel_cache', {'account': {'chat_token': 'stale', 'cached_at': time.time(), 'proxy_url': cached_proxy}})
    monkeypatch.setattr(fc, 'sentinel_cache_ttl', ttl)
    monkeypatch.setattr(fc, 'sentinel_proxy_url_list', [])
    async def run():
        response = await fc.f_conversation(_request(BODY))
        async def send(_): pass
        async def receive(): await asyncio.Future()
        await response({'type': 'http'}, receive, send)
    asyncio.run(run())
    assert clients == ['http://prepared.invalid']
    assert sentinel_proxies == ['http://prepared.invalid']


def test_proxy_session_placeholder_follows_identity_across_credentials(accounts):
    from utils.routing import expand_bound_proxy
    proxy = 'http://session-{}@proxy.invalid:8080'
    first = expand_bound_proxy(accounts[0], proxy)
    assert '{}' not in first
    assert expand_bound_proxy(accounts[1], proxy) == first
    assert store.rename_account(accounts[0], 'new-key')
    assert expand_bound_proxy('new-key', proxy) == first


def test_research_history_limit_does_not_disable_export_or_stop(accounts):
    from utils.antiban import protection
    history = protection.request_family('backend-api/conversations/parent', 'GET', research=True)
    assert history == 'history'
    protection.report(accounts[0], history, 429)
    for name, expected in [('export', 'download'), ('get_state', 'research_poll'), ('stop', 'research_control')]:
        feature = protection.request_family('backend-api/ecosystem/call_mcp', 'POST', {'params': {'name': name}}, research=True)
        assert feature == expected
        assert protection.remaining(accounts[0], feature) == 0
