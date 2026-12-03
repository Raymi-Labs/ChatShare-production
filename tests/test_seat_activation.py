"""Binding generation and compatibility regressions for explicit formal seats."""
import time

import pytest
from test_memory_fixture_support import prepared_memory_off

from utils import configs, entitlement_store as ledger, seat_store, seed_lifecycle, store

NOW = 1_800_000_000
DAY = 86400
EMAIL = 'seat@example.test'
SEED = 'seat-seed'


@pytest.fixture(autouse=True)
def isolated(db, monkeypatch):
    monkeypatch.setattr(time, 'time', lambda: NOW)
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    seed_lifecycle._fleet_health()
    store.create_user_with_trial(EMAIL, password_hash='synthetic', seed=SEED,
                                 status='active', trial_tier='plus', trial_total=0)


def account(token, tier='plus', now=NOW):
    store.upsert_account(token, plan_type=tier, status='healthy')
    prepared_memory_off(token, now=now)
    return store.get_account(token)['account_id']


def paid(order_id, tier='plus', now=NOW):
    store.create_order(order_id, EMAIL, tier + '-shared-1m', '100')
    with store._connect() as conn:
        conn.execute('UPDATE orders SET created_at=? WHERE order_id=?', (now, order_id))
    store.activate_order(order_id, now + 30 * DAY)
    return next(item for item in ledger.sync_user_entitlements(EMAIL, now)['entitlements'] if item['tier'] == tier)


def bind(ent, now=NOW):
    return ledger.activate_entitlement(EMAIL, ent['entitlement_id'], now)


def test_faulty_adopted_delivery_cannot_implicitly_switch():
    original = account('z-original')
    store.upsert_user(SEED, plan_type='plus', current_account='z-original', status='active')
    ent = paid('first')
    assert ent['account_id'] == original
    account('a-spare')
    store.upsert_account('z-original', status='unhealthy')
    assert bind(ent)['status'] == 'pending_activation'
    with store._connect() as conn:
        assert seat_store.get(conn, ent['entitlement_id']) is None
    store.upsert_account('z-original', status='healthy')
    assert bind(ent)['account_id'] == original


def test_generation_survives_retry_rotation_renewal_but_changes_after_release():
    aid = account('original')
    ent = paid('first')
    assert bind(ent)['account_id'] == aid
    with store._connect() as conn:
        generation = seat_store.get(conn, ent['entitlement_id']).generation
    bind(ent)
    store.rename_account('original', 'rotated')
    prepared_memory_off('rotated', now=NOW)
    renewed = paid('second', now=NOW + DAY)
    bind(renewed, now=NOW + DAY)
    with store._connect() as conn:
        assert seat_store.get(conn, ent['entitlement_id']).generation == generation
    later = NOW + 40 * DAY
    ledger.sync_user_entitlements(EMAIL, now=later)
    account('new', now=later)
    store.upsert_account('rotated', status='unhealthy')
    third = paid('third', now=later)
    assert bind(third, now=later)['status'] == 'active'
    with store._connect() as conn:
        assert seat_store.get(conn, ent['entitlement_id']).generation > generation


def test_released_explicit_seat_does_not_resurrect_stale_legacy_occupancy():
    account('a-original')
    store.upsert_user(SEED, plan_type='plus', current_account='a-original', status='active')
    ent = paid('first')
    bind(ent)
    later = NOW + 35 * DAY
    ledger.sync_user_entitlements(EMAIL, now=later)
    account('b-replacement', now=later)
    store.upsert_account('a-original', status='unhealthy')
    assert bind(paid('second', now=later), now=later)['status'] == 'active'
    store.upsert_account('a-original', status='healthy')
    prepared_memory_off('a-original', now=later)
    assert seed_lifecycle.capacity_check('plus', 'shared', now=later)['used'] == 1


def test_pool_summary_and_deletion_retention_include_both_delivered_tiers():
    account('plus')
    account('pro', 'pro')
    bind(paid('plus-paid'))
    bind(paid('pro-paid', 'pro'))
    summary = seed_lifecycle.snapshot_seat_occupancy(NOW)
    assert summary['occupied'] == 2
    assert summary['by_tier']['plus']['active'] == summary['by_tier']['pro']['active'] == 1
    with store._connect() as conn:
        retained = store._deleted_paid_seats(conn, EMAIL, SEED, NOW)
    assert {(tier, token) for tier, token, _, _ in retained} == {('plus', 'plus'), ('pro', 'pro')}


def test_sql_failure_rolls_back_seat_allocation(monkeypatch):
    account('pool')
    ent = paid('first')
    original = seat_store.bind

    def failed(*args):
        original(*args)
        raise RuntimeError('synthetic storage failure')

    monkeypatch.setattr(seat_store, 'bind', failed)
    with pytest.raises(RuntimeError, match='storage failure'):
        bind(ent)
    assert seed_lifecycle.capacity_check('plus', 'shared', now=NOW)['used'] == 0
    with store._connect() as conn:
        assert seat_store.get(conn, ent['entitlement_id']) is None


@pytest.mark.parametrize('renewal_at', [NOW + DAY, NOW + 31 * DAY])
def test_continuous_paid_renewal_preserves_seat_after_delayed_reconciliation(renewal_at):
    original = account('z-original')
    ent = paid('first')
    bind(ent)
    # Persist the payment without running the ledger reconciliation at that time.
    store.create_order('delayed-sync', EMAIL, 'plus-shared-1m', '100')
    with store._connect() as conn:
        conn.execute("UPDATE orders SET status='paid',created_at=?,updated_at=?,expires_at=? "
                     "WHERE order_id='delayed-sync'",
                     (renewal_at, renewal_at, NOW + 60 * DAY))
        conn.execute("INSERT INTO entitlement_orders(order_id,entitlement_id,source_email,source_plan) "
                     "VALUES('delayed-sync',?,?,'plus-shared-1m')", (ent['entitlement_id'], EMAIL))
        generation = seat_store.get(conn, ent['entitlement_id']).generation
    later = NOW + 35 * DAY
    prepared_memory_off('z-original', now=later)
    account('a-spare', now=later)
    # Capacity must not temporarily sell the old seat before the next sync runs.
    assert seed_lifecycle.capacity_check('plus', 'shared', now=later)['used'] == 1
    ledger.sync_user_entitlements(EMAIL, now=later)
    assert bind(ent, now=later)['account_id'] == original
    with store._connect() as conn:
        assert seat_store.get(conn, ent['entitlement_id']).generation == generation


def test_purchase_after_retention_cannot_resurrect_an_unswept_seat():
    account('z-original')
    ent = paid('first')
    bind(ent)
    later = NOW + 35 * DAY
    account('a-new', now=later)
    store.upsert_account('z-original', status='unhealthy')
    # Unlike the acceptance path, no expired-seat sync ran before this payment.
    renewed = paid('new-purchase', now=later)
    assert bind(renewed, now=later)['account_id'] == store.get_account('a-new')['account_id']
