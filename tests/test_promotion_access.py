"""Chat boundary and paid delivery policy; promotion ledger has separate tests."""
import asyncio
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from test_memory_fixture_support import prepared_memory_off
from utils import chat_sessions, configs, entitlement_store, promotions, promotion_pool, seed_lifecycle, store, usage_details
from gateway import chat_access, generation, saas

NOW = 1_800_000_000
EMAIL = 'promotion-access@example.test'
HOST = 'plus.chatshare.test'
NONCE = 'promotion-browser-nonce-with-at-least-32-bytes'


@pytest.fixture
def identity(db, monkeypatch):
    monkeypatch.setattr(time, 'time', lambda: NOW)
    monkeypatch.setattr(configs, 'chat_hosts', {'plus': HOST, 'pro': 'pro.chatshare.test'})
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    store.create_user_with_trial(EMAIL, password_hash='synthetic', seed='promotion-seed',
                                status='active', trial_tier='plus', trial_total=3)
    store.create_user_session('promotion-device', EMAIL, now=NOW, expires_at=NOW + 3600)
    store.upsert_account('promotion-account', status='healthy', plan_type='plus')
    prepared_memory_off('promotion-account', now=NOW)
    return store.get_user_auth(EMAIL)['user_id'], store.get_account_snapshot(token='promotion-account')['account_id']


@pytest.fixture
def mount(identity, monkeypatch):
    """Stub ledger verdict only; real devices, exchanges, sessions and usage SQL."""
    uid, aid = identity
    value = SimpleNamespace(account_id=aid, generation=1, expires_at=NOW + 120)
    monkeypatch.setattr(promotions, 'live', lambda conn, user_id, eid, now, new_entry=False:
        value if user_id == uid and eid == 'promotion-plus' and now < value.expires_at else None)
    return value


def test_promotion_session_expiry_host_and_generation_are_rechecked(identity, mount):
    code = chat_sessions.issue_exchange('promotion-device', 'promotion-plus', HOST, NONCE, now=NOW)
    assert code
    secret = chat_sessions.consume_exchange(code, HOST, NONCE, now=NOW)
    assert chat_sessions.authorize_session(secret, HOST, now=NOW + 119)['account_id'] == mount.account_id
    assert chat_sessions.authorize_session(secret, HOST, now=NOW + 120) is None
    assert chat_sessions.authorize_session(secret, 'pro.chatshare.test', now=NOW) is None
    mount.generation = 2
    assert chat_sessions.authorize_session(secret, HOST, now=NOW) is None


def test_promotion_usage_checks_owner_and_execution_account(identity, mount):
    uid, aid = identity
    rid = usage_details.start(user_id=uid, entitlement_id='promotion-plus',
        account_id=aid, generation=1, generation_kind='research', now=NOW)
    with store._connect() as conn:
        assert seed_lifecycle._account_has_open_trial(conn, 'promotion-account')
    assert usage_details.finish(rid, outcome='success', now=NOW + 1)
    with store._connect() as conn:
        assert not seed_lifecycle._account_has_open_trial(conn, 'promotion-account')
    for kwargs in ({'user_id': 'foreign'}, {'account_id': 'foreign'}, {'generation': 2}):
        args = dict(user_id=uid, entitlement_id='promotion-plus', account_id=aid, generation=1, now=NOW)
        args.update(kwargs)
        with pytest.raises(ValueError, match='ownership mismatch'):
            usage_details.start(**args)
    with pytest.raises(ValueError, match='ownership mismatch'):
        usage_details.start(user_id=uid, entitlement_id='promotion-plus', account_id=aid,
                            generation=1, now=NOW + 120)


def test_promotion_history_is_separate_and_has_no_formal_retention(identity, mount):
    from utils import retention_cleanup
    uid, aid = identity
    context = chat_access.ChatAccess(uid, 'promotion-plus', 'plus', aid, 1)
    assert context.owner != chat_access.ChatAccess(uid, 'trial', 'plus', aid, 0).owner
    assert context.owner != chat_access.ChatAccess(uid, 'paid-entitlement', 'plus', aid, 1).owner
    with store._connect() as conn:
        retention_cleanup.migrate(conn)
        retention_cleanup.register_conversation(conn, context, 'promo-conversation')
        assert conn.execute('SELECT COUNT(*) FROM retention_resources').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0] == 0


def test_promotion_generation_has_trial_priority_without_trial_deduction(identity, mount, monkeypatch):
    uid, aid = identity
    monkeypatch.setattr(configs, 'enable_antiban', True)
    priorities = []
    async def admission(request, account, **kwargs):
        priorities.append(kwargs['priority'])
        return object()
    monkeypatch.setattr(generation, '_connected_admission', admission)
    monkeypatch.setattr(generation.guard, 'admission_error', lambda context: None)
    monkeypatch.setattr(generation.trials, 'reserve', lambda *a, **k: pytest.fail('promotion charged trial'))
    async def run():
        async def receive():
            return {'type': 'http.request', 'body': b'{}', 'more_body': False}
        request = Request({'type': 'http', 'method': 'POST', 'path': '/', 'headers': []}, receive)
        marker = chat_access._current.set(chat_access.ChatAccess(uid, 'promotion-plus', 'plus', aid, 1))
        try:
            await generation.admit_generation(request, 'promotion-account')
        finally:
            chat_access._current.reset(marker)
        assert request.state.generation_usage
    asyncio.run(run())
    assert priorities == [1]
    with store._connect() as conn:
        assert conn.execute('SELECT used FROM trial_grants WHERE email=?', (EMAIL,)).fetchone()[0] == 0


def test_welfare_supply_never_delivers_paid_but_payment_remains_pending(identity, monkeypatch):
    monkeypatch.setattr(promotion_pool, 'purpose', lambda conn, aid: 'benefits')
    assert not seed_lifecycle.capacity_check('plus', 'shared', now=NOW, seat_count=3)['ok']
    assert seed_lifecycle.snapshot_seat_occupancy(now=NOW)['capacity'] == 0
    store.create_order('waiting', EMAIL, 'plus-shared-1m', '39', reserve_capacity=True)
    assert store.get_order('waiting')['status'] == 'pending'
    with store._connect() as conn:
        assert conn.execute('SELECT value FROM meta WHERE key=?',
            (seed_lifecycle._RESERVATION_PREFIX + 'waiting',)).fetchone() is None
    assert store.activate_order('waiting', NOW + 30 * 86400)
    eid = entitlement_store.sync_user_entitlements(EMAIL, NOW)['entitlements'][0]['entitlement_id']
    result = entitlement_store.activate_entitlement(EMAIL, eid, NOW)
    assert result['status'] == 'pending_activation'
    assert result['account_id'] is None
    # Replenishment permits the existing delivery retry path without a second payment.
    monkeypatch.setattr(promotion_pool, 'purpose', lambda conn, aid: 'paid')
    assert entitlement_store.activate_entitlement(EMAIL, eid, NOW)['status'] == 'active'


def test_allocation_prefers_least_total_paid_occupancy(identity, monkeypatch):
    store.upsert_account('less-loaded', status='healthy', plan_type='plus')
    prepared_memory_off('less-loaded', now=NOW)
    monkeypatch.setattr(promotion_pool, 'purpose', lambda conn, aid: 'paid')
    monkeypatch.setattr(seed_lifecycle, '_account_occupancy',
                        lambda conn, token, seed, now: (2 if token == 'promotion-account' else 1, False))
    with store._connect() as conn:
        candidates = seed_lifecycle.allocation_candidates(conn, 'plus', 'shared', 3, 'buyer', NOW)
    assert candidates[0][0] == 'less-loaded'


def test_checkout_preview_keeps_payment_enabled_without_inventory(identity, monkeypatch):
    monkeypatch.setattr(saas, '_page_auth', lambda request: (EMAIL, None))
    monkeypatch.setattr(saas, '_plan_capacity', lambda *args: {'ok': False, 'reason': 'sold_out'})
    monkeypatch.setattr(saas.payment, 'get_provider', lambda: SimpleNamespace(is_mock=True))
    monkeypatch.setattr(saas.payment, 'payment_methods', lambda: [])
    captured = {}
    def render(request, template, context, status_code=200):
        from fastapi.responses import JSONResponse
        captured.update(context)
        return JSONResponse({'payable': context['payable']}, status_code=status_code)
    monkeypatch.setattr(saas, '_render_with_csrf', render)
    app = FastAPI()
    app.add_api_route('/checkout', saas.checkout_page)
    with TestClient(app) as client:
        response = client.get('/checkout?plan=plus-shared-1m')
    assert response.status_code == 200
    assert response.json()['payable'] is True
    assert captured['capacity']['ok'] is False
