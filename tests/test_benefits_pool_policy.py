"""Explicit pool policy: no fallback, least active welfare users, no sale blocking."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import time

import pytest

from test_memory_fixture_support import prepared_memory_off, benefits_account
from utils import configs, entitlement_store, promotion_pool, promotions, seed_lifecycle, store, trial_window

NOW = 1_800_000_000
DAY = 86400


@pytest.fixture(autouse=True)
def fixed_clock(db, monkeypatch):
    monkeypatch.setattr(time, 'time', lambda: NOW)
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 1)


def account(token, *, benefits=False):
    store.upsert_account(token, status='healthy', plan_type='plus')
    prepared_memory_off(token, now=NOW)
    if benefits:
        benefits_account(token, now=NOW)
    return store.get_account(token)['account_id']


def user(index):
    email, seed = f'pool-{index}@example.test', f'pool-{index}'
    store.create_user_with_trial(email, password_hash='synthetic', seed=seed,
        status='active', trial_tier='plus', trial_total=0, trial_seconds=3600)
    return email, seed


def campaign():
    value = promotions.create_campaign('福利分池验收', code='POOL-TEST',
        starts_at=NOW-1, ends_at=NOW+DAY, now=NOW)
    promotions.set_campaign_status(value['id'], 'active', now=NOW)


def activate(email):
    reward = promotions.redeem(email, 'POOL-TEST', now=NOW)['rewards'][0]
    return promotions.activate(email, reward['id'], now=NOW)


def test_default_paid_supply_cannot_start_trial_or_promotion():
    aid = account('formal-default')
    email, seed = user('new')
    with store._connect() as conn:
        assert promotion_pool.purpose(conn, aid) == 'paid'
        assert trial_window.candidates(conn, 'plus', NOW) == []
    with pytest.raises(seed_lifecycle.LifecycleDenied):
        seed_lifecycle.route_seed(seed, 1, now=NOW)
    campaign()
    reward = promotions.redeem(email, 'POOL-TEST', now=NOW)['rewards'][0]
    with pytest.raises(promotions.PromotionError):
        promotions.activate(email, reward['id'], now=NOW)
    assert promotions.state(email, now=NOW)['rewards'][0]['started_at'] is None


def test_formal_delivery_waits_when_only_welfare_exists_then_uses_paid_supply():
    welfare = account('benefits-only', benefits=True)
    email, seed = user('buyer')
    assert store.create_order('waiting-order', email, 'plus-solo-1m', '99', reserve_capacity=True, if_absent=True)
    assert store.get_meta('checkout.capacity.v1:waiting-order') is None
    assert store.settle_order('waiting-order', now=NOW)
    eid = entitlement_store.sync_user_entitlements(email, NOW)['entitlements'][0]['entitlement_id']
    pending = entitlement_store.activate_entitlement(email, eid, NOW)
    assert pending['status'] == 'pending_activation' and pending['account_id'] is None
    paid = account('formal-replenishment')
    active = entitlement_store.activate_entitlement(email, eid, NOW)
    assert active['status'] == 'active' and active['account_id'] == paid
    assert active['account_id'] != welfare
    assert store.get_order('waiting-order')['status'] == 'paid'
    assert len(store.list_orders(email=email)) == 1


def test_concurrent_welfare_activation_balances_without_commercial_limit():
    aids = [account('benefits-a', benefits=True), account('benefits-b', benefits=True)]
    account('paid-untouched')
    campaign()
    emails = [user(i)[0] for i in range(12)]
    barrier = Barrier(len(emails))
    def claim(email):
        barrier.wait(timeout=10)
        return activate(email)
    with ThreadPoolExecutor(max_workers=len(emails)) as pool:
        states = list(pool.map(claim, emails))
    assert all(state['entries'] for state in states)
    with store._connect() as conn:
        counts = [promotion_pool.active_users(conn, aid, NOW) for aid in aids]
        assert sum(counts) == 12 and max(counts) - min(counts) <= 1
        assert conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 0


def test_trial_and_promotion_share_least_active_selection():
    aid_a = account('benefits-a', benefits=True)
    trial_email, trial_seed = user('trial')
    assert trial_window.start(trial_email, trial_seed, now=NOW)
    assert seed_lifecycle.route_seed(trial_seed, 1, now=NOW) == 'benefits-a'
    aid_b = account('benefits-b', benefits=True)
    campaign()
    email, _ = user('promo')
    activate(email)
    with store._connect() as conn:
        assert promotion_pool.active_users(conn, aid_a, NOW) == 1
        assert promotion_pool.active_users(conn, aid_b, NOW) == 1


def test_welfare_selection_skips_unhealthy_but_allows_memory_unproven_accounts():
    bad = account('bad', benefits=True)
    unproven = account('unproven', benefits=True)
    good = account('good', benefits=True)
    store.upsert_account('bad', status='dead')
    store.set_memory_policy('unproven', {'status': 'failed', 'reason': 'synthetic'}, NOW)
    campaign()
    email, _ = user('healthy')
    activate(email)
    with store._connect() as conn:
        assert promotion_pool.active_users(conn, good, NOW) + promotion_pool.active_users(conn, unproven, NOW) == 1
        assert promotion_pool.active_users(conn, bad, NOW) == 0


def test_formal_pending_reservation_prevents_pool_reassignment():
    aid = account('reserved-formal')
    email, _ = user('reserved')
    store.create_order('reserved-order', email, 'plus-solo-1m', '99', reserve_capacity=True, if_absent=True)
    with pytest.raises(promotions.PromotionError):
        promotion_pool.set_purpose(aid, 'benefits', now=NOW)
    with store._connect() as conn:
        assert promotion_pool.purpose(conn, aid) == 'paid'
    assert store.expire_order('reserved-order')
    promotion_pool.set_purpose(aid, 'benefits', now=NOW)
    with store._connect() as conn:
        assert promotion_pool.purpose(conn, aid) == 'benefits'
