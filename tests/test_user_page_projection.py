"""User page projections remain truthful during the shadow-ledger transition."""
from pathlib import Path
import sqlite3
import time

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient
from test_memory_fixture_support import prepared_memory_off

import app
from gateway import saas
from utils import entitlement_store, store

EMAIL = 'projection@example.test'
SEED = 'projection-seed'
NOW = 1800000000


@pytest.fixture(autouse=True)
def isolated(db, monkeypatch):
    monkeypatch.setattr(time, 'time', lambda: NOW)
    monkeypatch.setattr(app.templates.env.loader, 'searchpath', [str(Path(__file__).resolve().parents[1] / 'templates')])
    app.templates.env.cache.clear()
    monkeypatch.setattr(saas, '_page_auth', lambda request: (EMAIL, None))
    store.create_user_with_trial(EMAIL, password_hash='synthetic', seed=SEED, status='active',
                                 trial_tier='plus', trial_total=3)
    store.upsert_account('private-upstream', plan_type='plus', status='healthy')
    prepared_memory_off('private-upstream', now=NOW)
    store.upsert_user(SEED, current_account='private-upstream', plan_type='plus', status='active')
    paid('plus', 'plus')


def paid(oid, tier, expiry=NOW + 86400):
    store.create_order(oid, EMAIL, tier + '-shared-1m', '10')
    store.activate_order(oid, expiry)


def client():
    surface = FastAPI()
    surface.add_api_route('/dashboard', saas.dashboard_page, response_class=HTMLResponse)
    surface.add_api_route('/wallet', saas.wallet_page, response_class=HTMLResponse)
    return TestClient(surface)


def test_existing_plus_entry_is_not_offered_when_legacy_router_would_select_pro():
    paid('pro', 'pro')
    rows = saas._user_subscriptions(EMAIL)
    assert {row['tier'] for row in rows} == {'plus', 'pro'}
    assert not any(row['serviceable'] for row in rows)
    response = client().get('/dashboard')
    assert response.status_code == 200
    assert f'/?token={SEED}' not in response.text
    wallet = client().get('/wallet')
    assert wallet.status_code == 200 and f'/?token={SEED}' not in wallet.text


def test_repeated_get_does_not_sync_or_invalidate_a_stale_memory_proof(monkeypatch):
    first = saas._user_subscriptions(EMAIL)
    with store._connect() as conn:
        conn.execute('UPDATE account_probe_dimensions SET checked_at=0')
        before = list(conn.iterdump())

    def forbidden(*args, **kwargs):
        raise AssertionError('ordinary GET must not sync existing sources')

    monkeypatch.setattr(entitlement_store, 'sync_user_entitlements', forbidden)
    monkeypatch.setattr(time, 'time', lambda: NOW + 3600)
    response = client().get('/dashboard')
    assert response.status_code == 200 and f'/?token={SEED}' in response.text
    assert first[0]['entitlement_id'] in response.text
    with store._connect() as conn:
        assert list(conn.iterdump()) == before


def test_shadow_invalidation_does_not_replace_legacy_routing_authority():
    initial = saas._user_subscriptions(EMAIL)[0]
    with store._connect() as conn:
        conn.execute("UPDATE user_entitlements SET delivery_state='invalidated'")
    # Shadow migration state is not a second authorization authority.
    current = saas._user_subscriptions(EMAIL)[0]
    assert current['entitlement_id'] == initial['entitlement_id']
    assert current['serviceable']


def test_shadow_sync_failure_after_payment_does_not_relabel_a_committed_payment(monkeypatch):
    real_sync = entitlement_store.sync_user_entitlements
    monkeypatch.setattr(store, 'settle_order', lambda oid: False)
    monkeypatch.setattr(saas, '_allocate_seed', lambda email: (True, ''))

    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError('synthetic shadow failure')

    monkeypatch.setattr(entitlement_store, 'sync_user_entitlements', unavailable)
    result = saas._fulfil_order('plus')
    assert result['paid'] and result['allocated']
    assert store.get_order('plus')['status'] == 'paid'
    assert client().get('/dashboard').status_code == 503
    monkeypatch.setattr(entitlement_store, 'sync_user_entitlements', real_sync)
    assert client().get('/dashboard').status_code == 200
    assert entitlement_store.list_user_entitlements(EMAIL, NOW)['entitlements']


def test_sqlite_projection_failure_is_a_503_not_a_missing_plan(monkeypatch):
    def unavailable(*args, **kwargs):
        raise sqlite3.OperationalError('synthetic failure')

    monkeypatch.setattr(entitlement_store, 'sync_user_entitlements', unavailable)
    response = client().get('/dashboard')
    assert response.status_code == 503
    assert '套餐信息暂时读取失败' in response.text
    assert '还没有套餐' not in response.text


def test_refund_removes_entry_without_deleting_order_history():
    saas._user_subscriptions(EMAIL)
    store.update_order_status('plus', 'refunded')
    response = client().get('/wallet')
    assert response.status_code == 200
    assert '已退款' in response.text and '/orders/plus' in response.text
    assert f'/?token={SEED}' not in response.text
    assert not any(word in response.text for word in ('邀请码', '兑换码', '钱包'))


def test_ambiguous_seed_never_exposes_an_entry():
    store.upsert_user_auth('another@example.test', seed=SEED, password_hash='synthetic', status='active')
    rows = saas._user_subscriptions(EMAIL)
    assert len(rows) == 1 and not rows[0]['serviceable']


def test_second_tier_does_not_inherit_holding_from_old_binding():
    paid('pro', 'pro', NOW - 60)
    rows = {row['tier']: row for row in saas._user_subscriptions(EMAIL)}
    assert rows['plus']['serviceable']
    assert not rows['pro']['holding'] and not rows['pro']['serviceable']
