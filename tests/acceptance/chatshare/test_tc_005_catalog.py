"""TC-005/006 core: versioned offers and promised vehicle size.

Approved seam: plans.save_plan accepts an opaque ID and persists offer terms;
orders expose snapshot_seat_count and catalog_version. Tests use actual SQLite
checkout Holds, verified receipts and entitlement delivery. Only the HTTP auth,
checkout-intent and payment-provider boundaries are synthetic. This does not
prove the admin editor, browser rendering, real payments or fleet imports.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from test_memory_fixture_support import prepared_memory_off

from gateway import saas
from utils import configs, entitlement_store, payment, plans, seat_store, store

NOW = 1_800_000_000
DAY = 86_400
ROOT = Path(__file__).resolve().parents[3]
TERMS = ((1, 100_000), (7, 350_000), (30, 900_000),
         (90, 1_800_000), (365, 3_650_000))


@pytest.fixture(autouse=True)
def catalog_environment(monkeypatch):
    monkeypatch.setattr(time, 'time', lambda: NOW)
    # An explicit SKU's N must override this legacy default, not inherit 99.
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 99, raising=False)
    monkeypatch.setattr(configs, 'app_env', 'test')
    monkeypatch.setattr(configs, 'payment_currency', 'CNY')


@pytest.fixture(autouse=True)
def catalog_database(catalog_environment, db):
    # Configure the legacy N before the first catalog migration/bootstrap.
    return db


def publish(plan_id, *, tier='plus', density='shared', seat_count=3,
            duration_days=1, amount_minor=300, listed=True, currency='CNY'):
    save = getattr(plans, 'save_plan', None)
    assert callable(save), 'TC-005 requires the approved persistent catalog save_plan seam'
    result = save(plan_id, tier=tier, density=density, seat_count=seat_count,
                  duration_days=duration_days, amount_minor=amount_minor,
                  currency=currency, listed=listed)
    assert isinstance(result, dict)
    return result


def member(name):
    email = name + '@example.test'
    store.create_user_with_trial(email, password_hash='synthetic', seed=name,
                                 status='active', trial_tier='plus', trial_total=0)
    return email


def account(name='pool-one', tier='plus'):
    store.upsert_account(name, plan_type=tier, status='healthy')
    prepared_memory_off(name, now=NOW)
    return store.get_account(name)['account_id']


def reserve(oid, email, plan_id):
    detail = plans.plan_detail(plan_id)
    assert detail is not None
    amount = str(Decimal(detail['amount_minor']) / 100)
    return store.create_order(oid, email, plan_id, amount, payment_provider='epay',
                              payment_method='alipay', currency=detail['currency'],
                              if_absent=True, reserve_capacity=True)


def pay_and_deliver(oid, *, expected_status="active"):
    order = store.get_order(oid, strict=True)
    assert store.settle_verified_payment(payment.VerifiedPaymentReceipt(
        order_id=oid, provider='epay', transaction_id='txn-' + oid,
        amount_minor=order['amount_minor'], currency=order['currency'],
        paid_at=NOW, time_source='provider_callback'), now=NOW)
    items = entitlement_store.list_user_entitlements(order['email'], NOW)['entitlements']
    item = next(row for row in items if row['tier'] == order['snapshot_tier'])
    delivered = entitlement_store.activate_entitlement(order['email'], item['entitlement_id'], NOW)
    assert delivered['status'] == expected_status
    with store._connect() as conn:
        seat = seat_store.get(conn, item['entitlement_id'])
    if expected_status == 'active':
        assert seat is not None and not seat.released
    else:
        assert expected_status == 'pending_activation'
        assert delivered['account_id'] is None and seat is None
    return delivered, seat


def promise(order):
    return {key: order[key] for key in (
        'amount_minor', 'currency', 'duration_seconds', 'snapshot_tier',
        'snapshot_density', 'snapshot_seat_count', 'catalog_version')}


@pytest.mark.parametrize('tier', ['plus', 'pro'])
@pytest.mark.parametrize('density,seats', [('solo', 1), ('shared', 3), ('shared', 5)])
def test_catalog_supports_all_approved_terms_and_explicit_vehicle_sizes(tier, density, seats):
    saved = []
    for days, amount in TERMS:
        # IDs are opaque; their syntax must not be a second source of truth.
        legacy_duration = {1: '1d', 7: '1w', 30: '1m'}.get(days)
        pid = (f'{tier}-solo-{legacy_duration}' if density == 'solo' and legacy_duration
               else f'offer_{tier}_{seats}_{days}')
        publish(pid, tier=tier, density=density, seat_count=seats,
                duration_days=days, amount_minor=amount)
        detail = plans.plan_detail(pid)
        assert detail is not None
        assert {key: detail[key] for key in (
            'id', 'tier', 'density', 'seat_count', 'days', 'amount_minor', 'currency', 'listed')
        } == dict(id=pid, tier=tier, density=density, seat_count=seats, days=days,
                  amount_minor=amount, currency='CNY', listed=True)
        assert type(detail['version']) is int and detail['version'] >= 1
        assert type(detail['amount_minor']) is int
        saved.append(detail)
    listed = {detail['id'] for detail in plans.all_plans()}
    assert {detail['id'] for detail in saved} <= listed
    for shorter, longer in zip(saved, saved[1:]):
        assert shorter['amount_minor'] * longer['days'] > longer['amount_minor'] * shorter['days']


def test_catalog_versions_and_unlisting_survive_fresh_process():
    first = publish('persistent_offer')
    second = publish('persistent_offer', amount_minor=350, listed=False)
    assert second['version'] > first['version']
    code = '''import json,sys
sys.path.insert(0,sys.argv[1])
from utils import store,plans
store._DB_PATH=sys.argv[2]
store._INITIALIZED=False
store.init_db()
print("CATALOG_RESULT="+json.dumps(plans.plan_detail("persistent_offer")))
'''
    env = {**os.environ, 'PYTHON_DOTENV_DISABLED': '1', 'FLEET_DB_PATH': store._DB_PATH}
    result = subprocess.run([sys.executable, '-c', code, str(ROOT), store._DB_PATH],
                            env=env, capture_output=True, text=True, timeout=25)
    assert result.returncode == 0, result.stderr[-3000:]
    line = next(line for line in result.stdout.splitlines() if line.startswith('CATALOG_RESULT='))
    restored = json.loads(line.split('=', 1)[1])
    assert restored['version'] == second['version']
    assert restored['amount_minor'] == 350 and restored['listed'] is False


@pytest.mark.parametrize('invalid', [
    {'amount_minor': 3.5}, {'amount_minor': True}, {'amount_minor': 0},
    {'density': 'solo', 'seat_count': 3}, {'seat_count': 1},
    {'seat_count': 3.5}, {'seat_count': True}, {'duration_days': 2},
])
def test_catalog_rejects_unrepresentable_or_unapproved_terms_without_overwrite(invalid):
    original = publish('validated_offer')
    with pytest.raises((ValueError, store.StoreError)):
        publish('validated_offer', **invalid)
    assert plans.plan_detail('validated_offer') == original


@pytest.mark.parametrize('weekly_minor', [700, 701])
def test_catalog_rejects_equal_or_more_expensive_longer_daily_rate(weekly_minor):
    publish('daily_offer', seat_count=4, amount_minor=100)
    with pytest.raises((ValueError, store.StoreError)):
        publish('weekly_offer', seat_count=4, duration_days=7, amount_minor=weekly_minor)
    assert plans.plan_detail('weekly_offer') is None


def test_legacy_ids_remain_interpretable_and_legacy_default_n_is_frozen(monkeypatch):
    before = plans.plan_detail('plus-shared-1m')
    assert plans.parse_plan_id('plus-shared-1m') == ('plus', 'shared', '1m')
    assert before['days'] == 30 and before['tier'] == 'plus'
    assert before['seat_count'] == 99
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 2)
    assert plans.plan_detail('plus-shared-1m')['seat_count'] == 99


def test_first_hold_sets_car_size_and_conflicting_offer_waits_without_a_hold():
    publish('three')
    publish('five', seat_count=5)
    account()
    first, second = member('first'), member('second')
    assert reserve('three-order', first, 'three')
    assert reserve('five-order', second, 'five')
    assert store.get_order('five-order')['status'] == 'pending'
    assert store.get_meta('checkout.capacity.v1:five-order') is None
    # Cancelling the pending incompatible purchase leaves no ghost capacity claim.
    assert store.expire_order('five-order')
    assert reserve('second-three', second, 'three')


@pytest.mark.parametrize('seats', [3, 5])
def test_same_size_mixed_durations_share_exactly_n_formal_places(seats):
    aid = account()
    pids = []
    for days, amount in TERMS:
        pid = 'term_' + str(days)
        publish(pid, seat_count=seats, duration_days=days, amount_minor=amount)
        pids.append(pid)
    for index in range(seats):
        email = member('mixed-' + str(index))
        oid = 'mixed-order-' + str(index)
        assert reserve(oid, email, pids[index])
        delivered, _ = pay_and_deliver(oid)
        assert delivered['account_id'] == aid
        assert store.get_order(oid)['snapshot_seat_count'] == seats
    assert reserve('overflow', member('overflow'), pids[0])
    assert store.get_meta('checkout.capacity.v1:overflow') is None
    pay_and_deliver('overflow', expected_status='pending_activation')


def test_two_empty_accounts_can_supply_different_sizes_without_hard_sku_pools():
    available = {account('a'), account('b')}
    publish('three')
    publish('five', seat_count=5)
    # Reserve the first promises while both vehicles are empty. Subsequent
    # least-occupied selection must still respect those different sizes.
    for size, pid in [(3, 'three'), (5, 'five')]:
        name = f'buyer-{size}-0'
        assert reserve(name, member(name), pid)
    allocated = []
    for size, pid in [(3, 'three'), (5, 'five')]:
        group = set()
        for index in range(size):
            name = f'buyer-{size}-{index}'
            if index:
                assert reserve(name, member(name), pid)
            delivered, _ = pay_and_deliver(name)
            group.add(delivered['account_id'])
        assert len(group) == 1
        allocated.append(group)
    assert allocated[0].isdisjoint(allocated[1])
    assert allocated[0] | allocated[1] == available


def test_concurrent_conflicting_first_holds_cannot_mix_one_empty_car():
    account()
    publish('three')
    publish('five', seat_count=5)
    buyers = [member('racer-three'), member('racer-five')]
    barrier = threading.Barrier(2)

    def attempt(index):
        pid = ('three', 'five')[index]
        barrier.wait(timeout=5)
        try:
            return pid, reserve('race-' + pid, buyers[index], pid)
        except store.OrderCapacityError:
            return pid, False

    with ThreadPoolExecutor(max_workers=2) as executor:
        outcomes = list(executor.map(attempt, range(2)))
    assert all(ok for _, ok in outcomes)
    held = [pid for pid, _ in outcomes if store.get_meta('checkout.capacity.v1:race-' + pid)]
    assert len(held) == 1, 'Two paid vehicle promises must never share one incompatible car'
    winner = held[0]
    loser = next(pid for pid, _ in outcomes if pid != winner)
    assert store.get_order('race-' + loser)['status'] == 'pending'
    pay_and_deliver('race-' + loser, expected_status='pending_activation')
    assert store.get_order('race-' + winner)['snapshot_seat_count'] == {'three': 3, 'five': 5}[winner]
    # A denied conflicting Hold cannot poison subsequent compatible allocation.
    assert reserve('after-race', member('after-race'), winner)


def test_snapshot_survives_reprice_resize_duration_change_and_unlisting_until_delivery():
    aid = account()
    original = publish('mutable_offer', duration_days=7, amount_minor=1400)
    email = member('snapshot-buyer')
    assert reserve('snapshot-order', email, 'mutable_offer')
    expected = dict(amount_minor=1400, currency='CNY', duration_seconds=7 * DAY,
                    snapshot_tier='plus', snapshot_density='shared', snapshot_seat_count=3,
                    catalog_version=original['version'])
    assert promise(store.get_order('snapshot-order')) == expected
    edited = publish('mutable_offer', seat_count=5, duration_days=30,
                     amount_minor=4500, listed=False)
    assert edited['version'] > original['version']
    assert promise(store.get_order('snapshot-order')) == expected
    delivered, _ = pay_and_deliver('snapshot-order')
    assert delivered['account_id'] == aid
    order = store.get_order('snapshot-order', strict=True)
    assert promise(order) == expected
    assert order['service_start_at'] == NOW and order['expires_at'] == NOW + 7 * DAY
    publish('new_five', seat_count=5)
    assert reserve('wrong-car-size', member('wrong-car-size'), 'new_five')
    assert store.get_meta('checkout.capacity.v1:wrong-car-size') is None
    pay_and_deliver('wrong-car-size', expected_status='pending_activation')


def test_unlisted_offer_cannot_create_a_new_order_or_hold():
    account()
    publish('hidden', listed=False)
    email = member('hidden-buyer')
    with pytest.raises((store.StoreError, ValueError)):
        reserve('hidden-order', email, 'hidden')
    assert store.get_order('hidden-order', strict=True) is None
    # A failed hidden-offer checkout must not lock an empty account to N=3.
    publish('visible', seat_count=5)
    assert reserve('visible-order', email, 'visible')


def test_same_size_renewal_keeps_entitlement_and_seat_without_consuming_second_place():
    account()
    publish('three')
    publish('three_week', duration_days=7, amount_minor=1400)
    owner = member('renewing')
    assert reserve('initial', owner, 'three')
    first, seat_before = pay_and_deliver('initial')
    for index in range(2):
        assert reserve('other-' + str(index), member('other-' + str(index)), 'three')
    assert reserve('renewal', owner, 'three_week')
    renewed, seat_after = pay_and_deliver('renewal')
    assert renewed['entitlement_id'] == first['entitlement_id']
    assert seat_after.account_id == seat_before.account_id
    assert seat_after.generation == seat_before.generation
    assert store.get_order('renewal')['expires_at'] == NOW + 8 * DAY
    assert reserve('renewal-overflow', member('renewal-overflow'), 'three')
    assert store.get_meta('checkout.capacity.v1:renewal-overflow') is None
    pay_and_deliver('renewal-overflow', expected_status='pending_activation')


def test_same_tier_renewal_cannot_silently_change_promised_n_even_with_other_supply():
    account('a')
    account('b')
    publish('three')
    publish('five', seat_count=5)
    owner = member('changing-size')
    assert reserve('original', owner, 'three')
    original, old_seat = pay_and_deliver('original')
    with pytest.raises((store.StoreError, ValueError)):
        reserve('silent-change', owner, 'five')
    assert store.get_order('silent-change', strict=True) is None
    after = entitlement_store.list_user_entitlements(owner, NOW)['entitlements']
    assert len(after) == 1 and after[0]['entitlement_id'] == original['entitlement_id']
    with store._connect() as conn:
        assert seat_store.get(conn, original['entitlement_id']) == old_seat


def test_checkout_prices_from_catalog_not_tampered_browser_fields(monkeypatch):
    account()
    detail = publish('opaque_checkout_offer', amount_minor=301)
    email = member('http-buyer')
    observed = []

    class CapturingProvider:
        name = 'epay'
        is_mock = False

        def begin(self, order):
            observed.append(order)
            return {'provider': self.name}

    monkeypatch.setattr(saas, '_current_email', lambda request: email)
    monkeypatch.setattr(saas, '_verify_csrf', lambda *args: None)
    monkeypatch.setattr(saas, '_verify_checkout_intent', lambda *args: 'http-order')
    monkeypatch.setattr(payment, 'provider_for_method', lambda method: CapturingProvider())
    api = FastAPI()
    api.add_api_route('/api/checkout', saas.api_checkout, methods=['POST'])
    with TestClient(api) as client:
        response = client.post('/api/checkout', data={
            'plan': 'opaque_checkout_offer', 'method': 'alipay', 'amount': '0.01',
            'amount_minor': '1', 'seat_count': '99', 'duration_days': '365',
            'currency': 'USD', 'catalog_version': '999'}, follow_redirects=False)
    assert response.status_code == 303
    assert len(observed) == 1
    assert promise(observed[0]) == dict(
        amount_minor=301, currency='CNY', duration_seconds=DAY, snapshot_tier='plus',
        snapshot_density='shared', snapshot_seat_count=3, catalog_version=detail['version'])
    assert store.get_order('http-order')['status'] == 'pending'


def test_legacy_order_amount_duration_snapshot_control():
    # Existing snapshot machinery is a GREEN control independent of save_plan.
    store.create_order('legacy', member('legacy'), 'plus-shared-1m', '39.00', currency='CNY')
    order = store.get_order('legacy', strict=True)
    assert order['tier_id'] == 'plus-shared-1m'
    assert order['amount_minor'] == 3900 and order['duration_seconds'] == 30 * DAY
    assert order['snapshot_tier'] == 'plus' and order['snapshot_density'] == 'shared'


def test_legacy_solo_hold_never_overbooks_while_second_purchase_can_wait():
    account()
    first, second = member('solo-first'), member('solo-second')
    assert store.create_order('solo-first-order', first, 'plus-solo-1d', '6.00',
                              if_absent=True, reserve_capacity=True)
    assert store.create_order('solo-second-order', second, 'plus-solo-1d', '6.00',
                              if_absent=True, reserve_capacity=True)
    assert store.get_meta('checkout.capacity.v1:solo-second-order') is None
    assert store.get_meta('checkout.capacity.v1:solo-first-order') is not None


def test_legacy_verified_payment_and_real_seat_delivery_control():
    aid = account()
    email = member('paid-control')
    assert store.create_order('paid-control-order', email, 'plus-shared-1d', '2.00',
                              payment_provider='epay', payment_method='alipay', currency='CNY',
                              if_absent=True, reserve_capacity=True)
    delivered, seat = pay_and_deliver('paid-control-order')
    assert delivered['account_id'] == aid == seat.account_id
    order = store.get_order('paid-control-order', strict=True)
    assert order['expires_at'] == NOW + DAY
