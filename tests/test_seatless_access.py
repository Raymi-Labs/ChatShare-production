"""Explicit owner testing must never create commercial capacity claims."""
import pytest
from test_memory_fixture_support import prepared_memory_off
from utils import chat_sessions, configs, store, usage_details

NOW = 1_800_000_000
NONCE = 'synthetic-test-browser-nonce-at-least-32-bytes'


@pytest.fixture
def access(db, monkeypatch):
    from utils import test_access
    monkeypatch.setattr(store.time, 'time', lambda: NOW)
    monkeypatch.setattr(configs, 'chat_hosts', {t: t + '.chatshare.test' for t in ('plus', 'pro')})
    for email, seed, sid in [('owner@example.test', 'owner-seed', 'device'), ('other@example.test', 'other-seed', 'other-device')]:
        store.create_user_with_trial(email, password_hash='synthetic', seed=seed,
                                    status='active', trial_tier='plus', trial_total=3)
        store.create_user_session(sid, email, now=NOW, expires_at=NOW + 3600)
    for tier in ('plus', 'pro'):
        store.upsert_account(tier + '-token', status='healthy', plan_type=tier)
        prepared_memory_off(tier + '-token', now=NOW)
        test_access.grant('owner@example.test', tier)
    return test_access


def session(tier, sid='device', mode='shared'):
    host = tier + '.chatshare.test'
    code = chat_sessions.issue_exchange(sid, 'test:' + tier + (':solo' if mode == 'solo' else ''), host, NONCE, now=NOW)
    return chat_sessions.consume_exchange(code, host, NONCE, now=NOW) if code else None


def test_both_tiers_do_not_claim_seats_orders_or_trial_credits(access):
    from gateway.chat_access import ChatAccess
    contexts = []
    for tier in ('plus', 'pro'):
        secret = session(tier)
        c = chat_sessions.authorize_session(secret, tier + '.chatshare.test', now=NOW)
        assert c['tier'] == tier
        contexts.append(ChatAccess(**c))
        request = usage_details.start(user_id=c['user_id'], entitlement_id=c['entitlement_id'],
            account_id=c['account_id'], generation=c['generation'], now=NOW)
        assert usage_details.finish(request, outcome='success', now=NOW)
    assert contexts[0].owner != contexts[1].owner
    assert all(c.is_test and not c.is_trial for c in contexts)
    with store._connect() as conn:
        for table in ('orders', 'entitlement_seats', 'user_entitlements', 'trial_reservations'):
            assert conn.execute('SELECT count(*) FROM ' + table).fetchone()[0] == 0
        assert conn.execute("SELECT used FROM trial_grants WHERE email='owner@example.test'").fetchone()[0] == 0


def test_test_links_and_host_do_not_authorize_another_user(access):
    assert session('plus', 'other-device') is None
    assert chat_sessions.issue_exchange('device', 'test:pro', 'plus.chatshare.test', NONCE, now=NOW) is None
    assert chat_sessions.authorize_session(session('plus'), 'pro.chatshare.test', now=NOW) is None


def test_revocation_regrant_and_device_revocation_invalidate_old_sessions(access):
    old = session('plus')
    access.revoke('owner@example.test', 'plus')
    assert chat_sessions.authorize_session(old, 'plus.chatshare.test', now=NOW) is None
    access.grant('owner@example.test', 'plus')
    assert chat_sessions.authorize_session(old, 'plus.chatshare.test', now=NOW) is None
    new = session('plus')
    assert chat_sessions.authorize_session(new, 'plus.chatshare.test', now=NOW)
    with store._connect() as conn:
        conn.execute("UPDATE user_sessions SET revoked_at=? WHERE sid='device'", (NOW,))
    assert chat_sessions.authorize_session(new, 'plus.chatshare.test', now=NOW) is None


def test_usage_cannot_claim_foreign_or_revoked_test_permission(access):
    c = chat_sessions.authorize_session(session('plus'), 'plus.chatshare.test', now=NOW)
    other = store.get_user_auth('other@example.test')['user_id']
    with pytest.raises(ValueError):
        usage_details.start(user_id=other, entitlement_id=c['entitlement_id'], account_id=c['account_id'], generation=c['generation'])
    access.revoke('owner@example.test', 'plus')
    with pytest.raises(ValueError):
        usage_details.start(user_id=c['user_id'], entitlement_id=c['entitlement_id'], account_id=c['account_id'], generation=c['generation'])


def test_unhealthy_or_exclusive_account_cannot_serve_testing(access, monkeypatch):
    from utils import seed_lifecycle
    old = session('plus')
    monkeypatch.setattr(seed_lifecycle, '_account_occupancy', lambda *a: (1, True))
    assert session('plus') is None
    assert chat_sessions.authorize_session(old, 'plus.chatshare.test', now=NOW) is None
    with pytest.raises(ValueError):
        access.grant('other@example.test', 'plus')
    monkeypatch.setattr(seed_lifecycle, '_account_occupancy', lambda *a: (0, False))
    store.upsert_account('plus-token', status='dead')
    assert chat_sessions.authorize_session(old, 'plus.chatshare.test', now=NOW) is None


def test_test_dashboard_entries_are_owner_only(access):
    assert {x['tier'] for x in access.entries('owner@example.test')} == {'plus', 'pro'}
    assert access.entries('other@example.test') == []


def test_only_running_test_execution_temporarily_blocks_exclusive_sale(access):
    from utils.seed_lifecycle import _account_has_open_trial
    c = chat_sessions.authorize_session(session('plus'), 'plus.chatshare.test', now=NOW)
    with store._connect() as conn:
        assert not _account_has_open_trial(conn, 'plus-token')
    request = usage_details.start(user_id=c['user_id'], entitlement_id=c['entitlement_id'],
        account_id=c['account_id'], generation=c['generation'], generation_kind='research', now=NOW)
    with store._connect() as conn:
        assert _account_has_open_trial(conn, 'plus-token')
        assert conn.execute('SELECT count(*) FROM entitlement_seats').fetchone()[0] == 0
    usage_details.finish(request, outcome='success', now=NOW)
    with store._connect() as conn:
        assert not _account_has_open_trial(conn, 'plus-token')


@pytest.mark.parametrize('tier', ['plus', 'pro'])
@pytest.mark.parametrize('mode', ['shared', 'solo'])
def test_four_modes_use_real_surface_policy_without_commercial_claims(access, tier, mode):
    from gateway import chat_access, account_surface
    access.grant('owner@example.test', tier, mode=mode)
    context = chat_access.ChatAccess(**chat_sessions.authorize_session(
        session(tier, mode=mode), tier + '.chatshare.test', now=NOW))
    handle = chat_access._current.set(context)
    try:
        assert account_surface.is_exclusive() == (mode == 'solo')
        for path in ('/projects', '/health', '/library', '/settings',
                     '/backend-api/projects', '/backend-api/connectors', '/backend-api/user_system_messages'):
            response = account_surface.account_surface_response(path, 'GET')
            assert (response is None) == (mode == 'solo'), path
        for path in ('/upgrade', '/backend-api/accounts/mfa_info'):
            assert account_surface.account_surface_response(path, 'GET').status_code == 403
        request = usage_details.start(user_id=context.user_id, entitlement_id=context.entitlement_id,
            account_id=context.account_id, generation=context.generation, now=NOW)
        from utils.seed_lifecycle import _account_has_open_trial
        with store._connect() as conn:
            assert _account_has_open_trial(conn, tier + '-token')
        usage_details.finish(request, outcome='success', now=NOW)
    finally:
        chat_access._current.reset(handle)
    with store._connect() as conn:
        assert conn.execute('SELECT count(*) FROM entitlement_seats').fetchone()[0] == 0
        assert conn.execute('SELECT count(*) FROM orders').fetchone()[0] == 0
        assert conn.execute("SELECT used FROM trial_grants WHERE email='owner@example.test'").fetchone()[0] == 0


def test_modes_have_separate_grants_histories_and_revocation(access):
    from gateway.chat_access import ChatAccess
    contexts = []
    for tier in ('plus', 'pro'):
        for mode in ('shared', 'solo'):
            access.grant('owner@example.test', tier, mode=mode)
            contexts.append(ChatAccess(**chat_sessions.authorize_session(
                session(tier, mode=mode), tier + '.chatshare.test', now=NOW)))
    assert len({c.owner for c in contexts}) == 4
    assert {(e['tier'], e['mode']) for e in access.entries('owner@example.test')} == {
        (t, m) for t in ('plus', 'pro') for m in ('shared', 'solo')}
    old = session('plus', mode='solo')
    access.revoke('owner@example.test', 'plus', mode='solo')
    assert chat_sessions.authorize_session(old, 'plus.chatshare.test', now=NOW) is None
    assert session('plus')
    assert session('pro', mode='solo')
    access.grant('owner@example.test', 'plus', mode='solo')
    assert chat_sessions.authorize_session(old, 'plus.chatshare.test', now=NOW) is None
    assert session('plus', 'other-device', mode='solo') is None


def test_solo_testing_stops_when_account_has_paid_shared_occupants(access, monkeypatch):
    from utils import seed_lifecycle
    access.grant('owner@example.test', 'plus', mode='solo')
    old = session('plus', mode='solo')
    monkeypatch.setattr(seed_lifecycle, '_account_occupancy', lambda *a: (1, False))
    assert session('plus', mode='solo') is None
    assert chat_sessions.authorize_session(old, 'plus.chatshare.test', now=NOW) is None
    assert session('plus')
    with pytest.raises(ValueError):
        access.grant('other@example.test', 'plus', mode='solo')


@pytest.mark.parametrize('mode', ['shared', 'solo'])
def test_existing_test_grant_reenters_during_bounded_memory_recheck(access, mode):
    access.grant('owner@example.test', 'plus', mode=mode)
    store.set_memory_policy('plus-token', {'status': 'refresh_pending'}, NOW)
    assert not store.account_memory_ready('plus-token', now=NOW)
    assert store.account_memory_ready('plus-token', now=NOW, existing=True)
    # A previously granted entry is not new supply; no seat is allocated here.
    assert session('plus', mode=mode)
    access.grant('other@example.test', 'plus', mode=mode)
    store.set_memory_policy('plus-token', {'status': 'failed'}, NOW)
    assert session('plus', mode=mode)


def test_test_reentry_ignores_expired_memory_proof(access):
    from gateway.memory_policy import MEMORY_PROOF_SECONDS
    store.set_memory_policy('plus-token', {'status': 'ok', 'settings': {
        'sunshine': False, 'moonshine': False}}, NOW - MEMORY_PROOF_SECONDS - 1)
    store.set_memory_policy('plus-token', {'status': 'refresh_pending'}, NOW)
    assert session('plus')
