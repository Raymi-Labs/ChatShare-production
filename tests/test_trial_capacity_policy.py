"""Focused regressions for temporary trial bindings and their execution locks."""
import time

import pytest
from fastapi import HTTPException
from test_memory_fixture_support import prepared_memory_off, benefits_account

import app  # noqa: F401
from gateway import admin_pool
from utils import configs, seed_lifecycle, store

NOW = 1_800_000_000


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(time, 'time', lambda: NOW)
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 1)


def account(token, *, ready=True):
    store.upsert_account(token, plan_type='plus', status='healthy')
    benefits_account(token, now=NOW)
    if ready:
        prepared_memory_off(token, now=NOW)


def user(seed, total=3):
    store.create_user_with_trial(seed + '@example.test', password_hash='synthetic', seed=seed,
                                 status='active', trial_tier='plus', trial_total=total)


def reserve(seed, reservation):
    assert store.reserve_trial(reservation, seed + '@example.test', seed, 1)


def solo(seed='buyer'):
    user(seed, total=0)
    assert store.create_order('order-' + seed, seed + '@example.test', 'plus-solo-1m', '1',
                              if_absent=True, reserve_capacity=True)


def test_last_reserved_attempt_keeps_routing(db):
    account('first')
    user('trial')
    assert seed_lifecycle.route_seed('trial', 1, now=NOW) == 'first'
    for i in range(2):
        reserve('trial', 'done-' + str(i))
        assert store.settle_trial_reservation('done-' + str(i), 'trial')
    reserve('trial', 'third')
    assert not store.reserve_trial('fourth', 'trial@example.test', 'trial', 1)
    assert seed_lifecycle.route_seed('trial', 1, now=NOW) == 'first'
    assert store.settle_trial_reservation('third', 'trial')


def test_idle_binding_moves_after_repurposing_without_rewriting_history(db):
    account('first')
    user('trial')
    assert seed_lifecycle.route_seed('trial', 1, now=NOW) == 'first'
    store.upsert_conversation('old-conversation', 'trial', 'first', 'Synthetic', NOW, NOW)
    history = store.list_seed_conversations('trial')
    from utils import promotion_pool
    promotion_pool.set_purpose(store.get_account('first')['account_id'], 'paid', now=NOW)
    solo()
    with pytest.raises(seed_lifecycle.LifecycleDenied):
        seed_lifecycle.route_seed('trial', 1, now=NOW)
    account('second')
    assert seed_lifecycle.route_seed('trial', 1, now=NOW) == 'second'
    assert store.list_seed_conversations('trial') == history


def test_pending_solo_purchase_does_not_reserve_benefits_or_disable_unpaid_trial(db):
    account('first')
    user('trial')
    assert store.create_order('own-order', 'trial@example.test', 'plus-solo-1m', '1',
                              if_absent=True, reserve_capacity=True)
    assert store.get_meta('checkout.capacity.v1:own-order') is None
    assert seed_lifecycle.route_seed('trial', 1, now=NOW) == 'first'


def test_unbound_reservation_does_not_lock_unrelated_inventory(db):
    account('first')
    user('unbound')
    reserve('unbound', 'unbound-reservation')
    solo()


@pytest.mark.parametrize('force_switch', [False, True])
def test_open_work_never_moves_its_account_lock(db, force_switch):
    account('first')
    user('trial')
    seed_lifecycle.route_seed('trial', 1, now=NOW)
    reserve('trial', 'open')
    account('second')
    store.upsert_account('first', status='unhealthy')
    with pytest.raises(seed_lifecycle.LifecycleDenied):
        seed_lifecycle.route_seed('trial', 1, now=NOW, force_switch=force_switch)
    assert store.get_user('trial')['current_account'] == 'first'
    assert store.get_trial_reservation('open')['status'] == 'reserved'


def test_trial_does_not_need_memory_proof(db):
    account('first', ready=False)
    user('trial')
    store.upsert_user('trial', status='trial', current_account='first', plan_type='plus')
    assert seed_lifecycle.route_seed('trial', 1, now=NOW) == 'first'


def test_trial_does_not_require_formal_shared_capacity(db):
    account('first')
    user('trial')
    assert seed_lifecycle.route_seed('trial', 0, now=NOW) == 'first'


def test_account_delete_preserves_open_trial(db):
    account('first')
    user('trial')
    seed_lifecycle.route_seed('trial', 1, now=NOW)
    reserve('trial', 'open')
    with pytest.raises(HTTPException) as exc:
        admin_pool._soft_delete_one('first')
    assert exc.value.status_code == 409
    assert store.get_account('first') is not None
