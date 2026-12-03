"""Legacy settings observations must not gate Chat; health/auth boundaries still do."""
import asyncio
import importlib
import json
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

import app
import test_tc_002_memory as memory
from gateway import memory_policy, user
from gateway.memory_policy import MEMORY_PROOF_SECONDS
from utils import chat_sessions, configs, entitlement_store as ledger
from utils import credential_maintenance, fleet_health, seat_store, store

policy_env = memory.policy_env
NOW = 1_800_000_000
EMAIL, SID = 'memory-existing@example.test', 'memory-existing-device'
WEBSITE, CHAT_ORIGIN = 'https://chatshare.test', 'https://plus.chatshare.test'
HOST = 'plus.chatshare.test'
TOKEN = memory.TOKEN


def _enter(client, eid):
    existing = client.cookies.get('__Host-chatshare-session', domain=HOST, path='/')
    live = chat_sessions.authorize_session(existing, HOST) if existing else None
    repeat = live is not None and live['entitlement_id'] == eid
    expected_paths = ('/chat/start', '/') if repeat else ('/chat/start', '/chat/authorize', '/chat/consume', '/')
    url = WEBSITE + '/chat/enter/' + eid
    for expected in expected_paths:
        response = client.get(url)
        assert response.status_code == 303, response.text[:160]
        url = response.headers['location']
        from urllib.parse import urlsplit
        assert urlsplit(url).path == expected
    secret = client.cookies.get('__Host-chatshare-session', domain=HOST, path='/')
    assert secret
    if repeat:
        assert secret == existing, "Valid repeated entry must retain its bound Chat session"
    return secret


def projection(state):
    return next(row for row in ledger.list_user_entitlements(EMAIL, state.clock[0])['entitlements']
                if row['entitlement_id'] == state.eid)


def seat(state):
    with store._connect() as conn:
        return seat_store.get(conn, state.eid)


@pytest.fixture
async def delivered(policy_env, monkeypatch):
    clock = [NOW]
    monkeypatch.setattr(store.time, 'time', lambda: clock[0])
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    monkeypatch.setattr(configs, 'chat_website_origin', WEBSITE)
    monkeypatch.setattr(configs, 'chat_origins', {'plus': CHAT_ORIGIN, 'pro': 'https://pro.chatshare.test'})
    monkeypatch.setattr(configs, 'chat_hosts', {'plus': HOST, 'pro': 'pro.chatshare.test'})
    assert (await fleet_health._maintain_memory_policy(TOKEN))['status'] == 'ok'
    assert store.account_memory_ready(TOKEN, now=NOW)
    store.create_user_with_trial(EMAIL, password_hash='synthetic', seed='memory-existing-seed',
                                 status='active', trial_tier='plus', trial_total=3)
    assert store.create_user_session(SID, EMAIL, now=NOW, expires_at=NOW + 7200)
    store.create_order('memory-paid', EMAIL, 'plus-shared-1m', '39')
    assert store.activate_order('memory-paid', NOW + 3600)
    eid = ledger.sync_user_entitlements(EMAIL, NOW)['entitlements'][0]['entitlement_id']
    assert ledger.activate_entitlement(EMAIL, eid, NOW)['status'] == 'active'
    importlib.import_module('gateway.chat_entry')
    surface = FastAPI()
    surface.router.routes.extend(route for route in app.app.routes
                                 if isinstance(route, APIRoute) and route.path.startswith('/chat/'))
    with TestClient(surface, base_url=WEBSITE, follow_redirects=False) as client:
        client.cookies.set(configs.user_session_cookie, user._issue_session(EMAIL, sid=SID),
                            domain='chatshare.test', path='/')
        secret = _enter(client, eid)
        state = SimpleNamespace(clock=clock, eid=eid, client=client, secret=secret, upstream=policy_env)
        state.original_seat = seat(state)
        assert chat_sessions.authorize_session(secret, HOST, now=NOW)
        yield state


async def pause_maintenance(monkeypatch):
    started, finish = asyncio.Event(), asyncio.Event()
    verify = fleet_health.verify_token
    async def pending(token):
        started.set()
        await finish.wait()
        return await verify(token)
    monkeypatch.setattr(fleet_health, 'verify_token', pending)
    task = asyncio.create_task(fleet_health._maintain_memory_policy(TOKEN))
    await asyncio.wait_for(started.wait(), 2)
    return task, finish


def assert_new_supply_open(state):
    assert not store.account_memory_ready(TOKEN, now=state.clock[0])
    email = 'memory-new@example.test'
    store.create_user_with_trial(email, password_hash='synthetic', seed='memory-new-seed',
                                 status='active', trial_tier='plus', trial_total=3)
    store.create_order('memory-new-paid', email, 'plus-shared-1m', '39')
    assert store.activate_order('memory-new-paid', NOW + 3600)
    eid = ledger.sync_user_entitlements(email, state.clock[0])['entitlements'][0]['entitlement_id']
    result = ledger.activate_entitlement(email, eid, state.clock[0])
    assert result['status'] == 'active' and result['account_id'] == state.original_seat.account_id
    with store._connect() as conn:
        assert seat_store.get(conn, eid).account_id == state.original_seat.account_id


@pytest.mark.parametrize('surface', ['session', 'dashboard', 'reentry'])
async def test_tc_002_current_off_proof_keeps_delivered_chat_during_pending_refresh(delivered, monkeypatch, surface):
    state = delivered
    state.clock[0] += 600
    task, finish = await pause_maintenance(monkeypatch)
    try:
        assert_new_supply_open(state)
        assert seat(state) == state.original_seat
        if surface == 'session':
            live = chat_sessions.authorize_session(state.secret, HOST, now=state.clock[0])
            assert live and live['account_id'] == state.original_seat.account_id
        elif surface == 'dashboard':
            assert projection(state)['status'] == 'active', 'Pending recheck erased still-valid off evidence'
        else:
            fresh = _enter(state.client, state.eid)
            assert chat_sessions.authorize_session(fresh, HOST, now=state.clock[0])
    finally:
        finish.set()
        result = await asyncio.wait_for(task, 2)
    assert result['status'] == 'ok'
    assert state.upstream.memory_calls(), 'Maintenance must still execute its real settings adapter'
    assert store.account_memory_ready(TOKEN, now=state.clock[0])
    assert seat(state) == state.original_seat


@pytest.mark.parametrize('failure', ['observed_on', 'unknown_response'])
async def test_tc_002_terminal_shared_policy_failure_does_not_refuse_existing_chat(delivered, failure):
    state = delivered
    if failure == 'observed_on':
        state.upstream.settings = memory.ON.copy()
        state.upstream.patch_status = 403
    else:
        state.upstream.read_response = memory.Response({'settings': {'unknown_switch': False}})
    result = await fleet_health._maintain_memory_policy(TOKEN)
    assert result['status'] in ('unknown', 'failed')
    assert chat_sessions.authorize_session(state.secret, HOST, now=NOW)
    assert projection(state)['status'] == 'active'
    assert seat(state) == state.original_seat
    assert_new_supply_open(state)


async def test_tc_002_expired_shared_proof_does_not_interrupt_chat(delivered, monkeypatch):
    state = delivered
    state.clock[0] += MEMORY_PROOF_SECONDS + 1
    task, finish = await pause_maintenance(monkeypatch)
    try:
        assert chat_sessions.authorize_session(state.secret, HOST, now=state.clock[0])
        assert projection(state)['status'] == 'active'
        assert seat(state) == state.original_seat
    finally:
        finish.set()
        await asyncio.wait_for(task, 2)


@pytest.mark.parametrize('failure', ['unhealthy', 'expired', 'revoked'])
async def test_tc_002_pending_memory_proof_never_bypasses_other_access_boundaries(delivered, monkeypatch, failure):
    state = delivered
    state.clock[0] += 600
    task, finish = await pause_maintenance(monkeypatch)
    try:
        if failure == 'unhealthy':
            store.upsert_account(TOKEN, status='unhealthy')
        elif failure == 'expired':
            with store._connect() as conn:
                conn.execute('UPDATE orders SET expires_at=? WHERE order_id=?', (state.clock[0], 'memory-paid'))
        else:
            assert store.revoke_user_session(SID, email=EMAIL, now=state.clock[0])
        assert chat_sessions.authorize_session(state.secret, HOST, now=state.clock[0]) is None
        assert seat(state).account_id == state.original_seat.account_id
    finally:
        finish.set()
        await asyncio.wait_for(task, 2)


async def test_tc_002_credential_refresh_race_recovers_on_next_maintenance(delivered, monkeypatch, make_access_token):
    state = delivered
    original = store.get_account(TOKEN)
    access = make_access_token(account_id=memory.ACCOUNT_ID, user_id=memory.USER_ID)
    store.upsert_account(TOKEN, refresh_info=json.dumps({'credential_set': {
        'session_token': 'sess-synthetic-memory-renewal', 'access_token': access}}))
    prepare = memory_policy.prepare_memory_policy
    write = store.set_memory_policy
    rotated = []
    stale_writes = []

    def observe_write(token, policy, checked_at, **kwargs):
        accepted = write(token, policy, checked_at, **kwargs)
        if rotated and policy.get('status') == 'ok' and kwargs.get('expected_credential_version') == original['credential_version']:
            stale_writes.append(accepted)
        return accepted

    async def rotate_after_readback(*args, **kwargs):
        result = await prepare(*args, **kwargs)
        if not rotated:
            assert result['status'] == 'ok'
            lease = credential_maintenance.acquire(TOKEN, 'st', now=NOW)
            rotated.append(credential_maintenance.succeed(lease, {'access_token': access}, now=NOW))
        return result

    monkeypatch.setattr(store, 'set_memory_policy', observe_write)
    monkeypatch.setattr(memory_policy, 'prepare_memory_policy', rotate_after_readback)
    first = await fleet_health._maintain_memory_policy(TOKEN)
    current = store.get_account_snapshot(account_id=original['account_id'])
    assert rotated and current['credential_version'] > original['credential_version']
    assert not any(stale_writes), 'Old generation proof must not be accepted after credential renewal'
    if first['status'] != 'ok':
        assert not store.account_memory_ready(current['token'], now=NOW)
    # A bounded internal retry is allowed; either way the next normal tick must
    # prepare the current credential without changing the delivered Seat.
    assert (await fleet_health._maintain_memory_policy(current['token']))['status'] == 'ok'
    assert store.account_memory_ready(current['token'], now=NOW)
    assert seat(state) == state.original_seat
    assert chat_sessions.authorize_session(state.secret, HOST, now=NOW)
