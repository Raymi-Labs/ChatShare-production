"""Persistent catalog invariants beyond the independent checkout scenarios."""
import json
import time

import pytest

from utils import catalog_store, configs, plans, store

NOW = 1800000000


@pytest.fixture(autouse=True)
def isolated(db, monkeypatch):
    monkeypatch.setattr(time, 'time', lambda: NOW)
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)


def offer(pid='offer', **changes):
    terms = dict(tier='plus', density='shared', seat_count=3,
                 duration_days=1, amount_minor=200, listed=True)
    return plans.save_plan(pid, **{**terms, **changes})


def test_same_opaque_id_is_authoritative_even_when_it_looks_like_a_legacy_id():
    offer('plus-shared-1m', tier='pro', density='solo', seat_count=1,
          duration_days=365, amount_minor=10000)
    assert plans.parse_plan_id('plus-shared-1m') == ('pro', 'solo', '1y')
    assert plans.plan_detail('plus-shared-1m')['days'] == 365


def test_display_price_is_json_safe_and_has_no_float_rounding():
    result = offer(amount_minor=301)
    assert json.loads(json.dumps(result))['amount_minor'] == 301
    assert str(result['price']) == '3.01'


def test_legacy_order_migration_freezes_capacity_without_repricing(monkeypatch):
    # A pre-catalog database contains no commercial capacity snapshots.
    with store._connect() as conn:
        conn.execute('INSERT INTO orders(order_id,email,tier_id,amount,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
                     ('old', 'old@example.test', 'plus-shared-1m', '19.50', 'paid', NOW-200, NOW-100))
    before = store.get_order('old')
    assert plans.plan_detail('plus-shared-1m')['seat_count'] == 3
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 99)
    current = store.get_order('old')
    assert current['snapshot_seat_count'] == 3 and current['catalog_version'] == 1
    for field in ('amount', 'amount_minor', 'status', 'created_at', 'updated_at', 'expires_at'):
        assert current[field] == before[field]
    with store._connect() as conn:
        assert catalog_store.order_terms(conn, 'old')['seat_count'] == 3


def test_capacity_specific_cycles_include_opaque_ids_and_exclude_unlisted():
    offer('three-day')
    offer('three-week', duration_days=7, amount_minor=1000)
    offer('five-day', seat_count=5)
    offer('hidden', duration_days=30, amount_minor=2000, listed=False)
    result = plans.duration_options('plus', 'shared', seat_count=3)
    assert {'three-day','three-week'} <= {row['id'] for row in result}
    assert 'five-day' not in {row['id'] for row in result}
    assert 'hidden' not in {row['id'] for row in result}


def test_failed_price_edit_keeps_version_and_all_prior_terms():
    daily = offer('three-day')
    offer('three-week', duration_days=7, amount_minor=1000)
    with pytest.raises(ValueError):
        offer('three-day', amount_minor=100)
    assert plans.plan_detail('three-day') == daily


def test_first_catalog_edit_cannot_change_unsnapshotted_legacy_order():
    with store._connect() as conn:
        conn.execute('INSERT INTO orders(order_id,email,tier_id,amount,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)',
                     ('old', 'old@example.test', 'plus-shared-1m', '39', 'paid', NOW-200, NOW-100))
    offer('plus-shared-1m', tier='pro', density='solo', seat_count=1,
          duration_days=365, amount_minor=10000)
    with store._connect() as conn:
        terms = catalog_store.order_terms(conn, 'old')
    assert (terms['tier'], terms['density'], terms['seat_count'], terms['days']) == ('plus','shared',3,30)


def test_concurrent_edits_return_their_own_committed_versions():
    from concurrent.futures import ThreadPoolExecutor
    offer('versioned')
    with ThreadPoolExecutor(max_workers=2) as executor:
        rows = list(executor.map(lambda amount: offer('versioned', amount_minor=amount), (301,302)))
    assert sorted(row['version'] for row in rows) == [2,3]
    assert [row['amount_minor'] for row in rows] == [301,302]
