"""Checkout may collect without stock; reservations must never overbook supply."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import time
import pytest
from test_memory_fixture_support import prepared_memory_off
from fastapi import FastAPI
from fastapi.testclient import TestClient
from gateway import saas
from utils import configs, store, seed_lifecycle


@pytest.fixture
def fleet(db, monkeypatch):
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 1)
    store.upsert_account('capacity-account', plan_type='plus', status='healthy')
    prepared_memory_off('capacity-account')
    for name in ('one', 'two'):
        store.create_user_with_trial(name + '@test.invalid', password_hash='synthetic',
                                     seed=name, status='active', trial_tier='plus', trial_total=0)


def test_distinct_concurrent_checkout_both_begin_payment_without_overbooking(fleet, monkeypatch):
    monkeypatch.setattr(saas, '_current_email', lambda request: request.headers['x-test-email'])
    monkeypatch.setattr(saas, '_verify_csrf', lambda *a: None)
    # Both preflight reads saw the last seat; only the atomic claim may decide.
    monkeypatch.setattr(saas, '_plan_capacity', lambda *a: {'ok': True})
    calls = []
    class Provider:
        name = 'mock'
        def begin(self, order):
            calls.append(order['order_id'])
            return {}
    monkeypatch.setattr(saas.payment, 'require_provider', lambda: Provider())
    api = FastAPI()
    api.add_api_route('/api/checkout', saas.api_checkout, methods=['POST'])
    gate = Barrier(2)
    def submit(name):
        email = name + '@test.invalid'
        token = saas._checkout_intent('ord_' + name.ljust(24, 'a'), email, 'plus-shared-1d', int(time.time()) + 600)
        with TestClient(api) as client:
            gate.wait()
            return client.post('/api/checkout', headers={'x-test-email': email},
                               data={'plan': 'plus-shared-1d', 'checkout_intent': token}, follow_redirects=False).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(submit, ('one', 'two')))
    assert sorted(statuses) == [303, 303]
    assert len(calls) == len(store.list_orders()) == 2
    assert seed_lifecycle.capacity_check('plus', 'shared')['used'] == 1


def claim(order_id, name='one', density='shared'):
    return store.create_order(order_id, name + '@test.invalid', f'plus-{density}-1d', '1',
                              if_absent=True, reserve_capacity=True)


@pytest.mark.parametrize('release', ['cancel', 'timeout'])
def test_cancel_and_exact_ttl_release_without_cleanup(fleet, monkeypatch, release):
    now = int(time.time())
    monkeypatch.setattr(time, 'time', lambda: now)
    claim('first')
    monkeypatch.setattr(time, 'time', lambda: now + 1)
    assert claim('second', 'two')
    assert store.get_order('second')['status'] == 'pending'
    assert store.get_meta('checkout.capacity.v1:second') is None
    if release == 'cancel':
        store.expire_order('first')
    else:
        monkeypatch.setattr(time, 'time', lambda: now + configs.order_pending_ttl)
    seed_lifecycle.reserve_pending_order('second')
    assert store.get_meta('checkout.capacity.v1:second') is not None


@pytest.mark.parametrize('first,second', [('solo', 'shared'), ('shared', 'solo')])
def test_pending_solo_and_shared_exclude_each_other(fleet, monkeypatch, first, second):
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    claim('first', density=first)
    assert claim('second', 'two', second)
    assert store.get_meta('checkout.capacity.v1:second') is None
    assert seed_lifecycle.capacity_check('plus', 'shared')['used'] == 1


def test_paid_claim_keeps_seat_until_binding_is_committed(fleet):
    claim('first')
    assert store.settle_order('first')
    assert not seed_lifecycle.capacity_check('plus', 'shared')['ok']
    assert claim('second', 'two')
    assert store.get_meta('checkout.capacity.v1:second') is None
    seed_lifecycle.route_seed('one', 1)
    assert store.get_meta('checkout.capacity.v1:first') is None
    # Binding replaces, rather than doubles or drops, the paid reservation.
    cap = seed_lifecycle.capacity_check('plus', 'shared')
    assert cap['used'] == 1 and not cap['ok']
    assert seed_lifecycle.capacity_check('plus', 'shared', seed='one')['ok']


def test_renewal_and_resume_do_not_take_a_second_seat(fleet, monkeypatch):
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 2)
    claim('first')
    store.settle_order('first')
    seed_lifecycle.route_seed('one', 2)
    assert claim('renewal')
    assert not claim('renewal')
    seed_lifecycle.reserve_pending_order('renewal')
    assert seed_lifecycle.capacity_check('plus', 'shared')['used'] == 1
    assert claim('second', 'two')
    assert not seed_lifecycle.capacity_check('plus', 'shared')['ok']


def test_legacy_pending_resume_claims_before_payment(fleet):
    store.create_order('legacy', 'one@test.invalid', 'plus-shared-1d', '1')
    seed_lifecycle.reserve_pending_order('legacy')
    seed_lifecycle.reserve_pending_order('legacy')
    assert claim('other', 'two')
    assert store.get_meta('checkout.capacity.v1:other') is None


def test_lost_order_insert_rolls_back_the_reservation(fleet):
    store.create_order('existing', 'one@test.invalid', 'plus-shared-1d', '1')
    with pytest.raises(store.StoreError):
        store.create_order('existing', 'one@test.invalid', 'plus-shared-1d', '1', reserve_capacity=True)
    assert seed_lifecycle.capacity_check('plus', 'shared')['used'] == 0
    assert claim('other', 'two')


def test_rotation_and_sibling_credentials_cannot_duplicate_reserved_capacity(fleet):
    store.upsert_account('capacity-account', real_email='upstream@test.invalid')
    store.upsert_account('sibling-account', real_email='upstream@test.invalid', plan_type='plus', status='healthy')
    prepared_memory_off('sibling-account')
    claim('first')
    assert claim('second', 'two')
    assert store.get_meta('checkout.capacity.v1:second') is None
    assert store.rename_account('capacity-account', 'rotated-account')
    seed_lifecycle.reserve_pending_order('second')
    assert store.get_meta('checkout.capacity.v1:second') is None
    store.expire_order('first')
    seed_lifecycle.reserve_pending_order('second')
    assert store.get_meta('checkout.capacity.v1:second') is not None


def test_late_settlement_records_payment_while_occupied_supply_stays_reserved(fleet, monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(time, 'time', lambda: now)
    claim('late')
    monkeypatch.setattr(time, 'time', lambda: now + configs.order_pending_ttl)
    claim('new-buyer', 'two')
    assert store.settle_order('late')
    assert store.get_order('late')['status'] == 'paid'
    assert store.get_meta('checkout.capacity.v1:late') is None
    expiry = store.get_order('late')['expires_at']
    assert seed_lifecycle.capacity_check('plus', 'shared')['used'] == 1
    store.expire_order('new-buyer')
    assert not store.settle_order('late')
    assert store.get_order('late')['expires_at'] == expiry
    seed_lifecycle.route_seed('one', 1)
    assert seed_lifecycle.capacity_check('plus', 'shared')['used'] == 1


def test_late_settlement_and_new_checkout_serialize_the_last_seat(fleet, monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(time, 'time', lambda: now)
    claim('late-race')
    monkeypatch.setattr(time, 'time', lambda: now + configs.order_pending_ttl)
    gate = Barrier(2)
    def attempt(kind):
        gate.wait()
        try:
            if kind == 'late':
                return store.settle_order('late-race')
            return claim('new-race', 'two')
        except store.StoreError:
            return False
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(attempt, ('late', 'new'))) == [True, True]
    assert seed_lifecycle.capacity_check('plus', 'shared')['used'] == 1
