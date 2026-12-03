"""Configured Dashboard entry projections stay independent and read-only."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import time
import re

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import app
from gateway import saas
from utils import configs, entitlement_store, store
from utils.payment import VerifiedPaymentReceipt

NOW = 1800000000
EMAIL = 'formal-dashboard@example.test'
SEED = 'synthetic-permanent-dashboard-credential'


@pytest.fixture
def dashboard(db, monkeypatch):
    monkeypatch.setattr(time, 'time', lambda: NOW)
    monkeypatch.setattr(configs, 'chat_hosts', {'plus': 'plus.chatshare.test', 'pro': 'pro.chatshare.test'})
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    monkeypatch.setattr(app.templates.env.loader, 'searchpath', [str(Path(__file__).resolve().parents[1] / 'templates')])
    app.templates.env.cache.clear()
    monkeypatch.setattr(saas, '_page_auth', lambda request: (EMAIL, None))
    store.create_user_with_trial(EMAIL, password_hash='synthetic', seed=SEED, status='active',
                                 trial_tier='plus', trial_total=3)
    for tier in ('plus', 'pro'):
        token = 'sess-synthetic-' + tier
        store.upsert_account(token, plan_type=tier, status='healthy')
        store.set_memory_policy(token, {'status': 'ok', 'reason': 'ok', 'settings': {
            'sunshine': False, 'moonshine': False}}, NOW)
        store.create_order(tier, EMAIL, tier + '-shared-1m', '100')
        assert store.activate_order(tier, NOW + 86400)
    items = entitlement_store.sync_user_entitlements(EMAIL, NOW)['entitlements']
    for item in items:
        assert entitlement_store.activate_entitlement(EMAIL, item['entitlement_id'], NOW)['status'] == 'active'
    surface = FastAPI()
    surface.add_api_route('/dashboard', saas.dashboard_page)
    with TestClient(surface) as client:
        yield client


def cards():
    return {item['tier']: item for item in saas._user_subscriptions(EMAIL, strict=True)}


def test_api_prefix_does_not_retarget_website_chat_exchange(dashboard, monkeypatch):
    # API_PREFIX scopes operator/API routes, not the /chat/ website router.
    monkeypatch.setattr(configs, 'api_prefix', 'operator-api')
    page = dashboard.get('/dashboard')
    assert page.status_code == 200 and SEED not in page.text
    for item in cards().values():
        assert f'href="/chat/enter/{item["entitlement_id"]}"' in page.text
    assert '/operator-api/chat/' not in page.text


def test_existing_fault_is_not_mislabeled_as_awaiting_first_activation(dashboard):
    store.set_account_status('sess-synthetic-plus', 'unhealthy')
    projected = cards()
    assert projected['plus']['status_text'] == '服务暂不可用'
    assert projected['plus']['service_unavailable']
    assert projected['pro']['serviceable']
    page = dashboard.get('/dashboard')
    assert '当前套餐服务暂不可用，请联系客服排查。' in page.text
    assert '部分套餐已付款待开通' not in page.text


def test_formal_retention_uses_actual_cycle_without_legacy_seed_binding(dashboard):
    with store._connect() as conn:
        conn.execute("UPDATE orders SET created_at=?,expires_at=? WHERE order_id='plus'",
                     (NOW - 30 * 86400 - 1, NOW - 1))
    projected = cards()
    assert projected['plus']['holding'] and not projected['plus']['serviceable']
    assert projected['plus']['holding_until'] == datetime.fromtimestamp(
        NOW - 1 + 3 * 86400, timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S')
    assert projected['pro']['serviceable'] and not projected['pro']['holding']


def test_unlinked_orders_do_not_trigger_get_time_reconciliation(dashboard, monkeypatch):
    store.create_order('unlinked-renewal', EMAIL, 'plus-shared-1m', '100')
    store.activate_order('unlinked-renewal', NOW + 30 * 86400)
    def forbidden(*args, **kwargs):
        raise AssertionError('GET must not reconcile, allocate or move formal Seats')
    monkeypatch.setattr(entitlement_store, 'sync_user_entitlements', forbidden)
    monkeypatch.setattr(entitlement_store, 'activate_entitlement', forbidden)
    with store._connect() as conn:
        before = list(conn.iterdump())
    assert dashboard.get('/dashboard').status_code == 200
    with store._connect() as conn:
        assert list(conn.iterdump()) == before


def test_suspended_account_does_not_expose_either_formal_entry(dashboard):
    store.upsert_user_auth(EMAIL, status='suspended')
    projected = cards()
    assert all(not item['serviceable'] and not item['entry_url'] for item in projected.values())
    assert all(item['status_text'] == '账号暂停使用' for item in projected.values())

@pytest.mark.parametrize('remaining, expected', [(86400, '1 天'), (3601, '2 小时'), (3599, '60 分钟'), (1, '1 分钟')])
def test_remaining_time_is_readable_near_expiry(dashboard, monkeypatch, remaining, expected):
    monkeypatch.setattr(time, 'time', lambda: NOW + 86400 - remaining)
    assert all(item['remaining_label'] == expected for item in cards().values())


@pytest.mark.parametrize('existing_plan', [False, True])
def test_paid_order_awaiting_time_replaces_trial_and_preserves_active_plans(dashboard, existing_plan):
    if not existing_plan:
        with store._connect() as conn:
            conn.execute("UPDATE orders SET status='refunded'")
    oid = 'paid-awaiting-time'
    store.create_order(oid, EMAIL, 'plus-shared-1m', '31', payment_provider='epay', currency='CNY')
    store.settle_verified_payment(VerifiedPaymentReceipt(
        oid, 'epay', 'txn-awaiting-time', 3100, 'CNY', None, ''), now=NOW)
    # More recent unpaid orders must not hide the already-received payment.
    for n in range(6):
        store.create_order(f'newer-{n}', EMAIL, 'pro-shared-1m', '100')
    with store._connect() as conn:
        before = list(conn.iterdump())
    page = dashboard.get('/dashboard')
    assert page.status_code == 200
    assert 'data-paid-order-id="paid-awaiting-time"' in page.text
    assert '已付款，待核实开通' in page.text
    assert '请勿重复付款' in page.text
    assert 'href="/orders/paid-awaiting-time"' in page.text
    assert '免费试用' not in page.text
    assert 'data-first-run-guide' not in page.text
    if existing_plan:
        assert re.search(r'<a\b[^>]*\bdata-chat-entry\b', page.text)
    else:
        assert not re.search(r'<a\b[^>]*\bdata-chat-entry\b', page.text)
    with store._connect() as conn:
        assert list(conn.iterdump()) == before


def test_refunded_unverified_order_is_not_advertised_as_paid(dashboard):
    store.create_order('refunded-unverified', EMAIL, 'plus-shared-1m', '31')
    with store._connect() as conn:
        conn.execute("UPDATE orders SET status='refunded',activation_status='pending_time_verification' WHERE order_id='refunded-unverified'")
    assert 'data-paid-order-id="refunded-unverified"' not in dashboard.get('/dashboard').text
