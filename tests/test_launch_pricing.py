"""New commercial terms must not rewrite any purchased promise."""
import sqlite3
import pytest
from utils import launch_pricing as launch, catalog_store, plans, seed_lifecycle, store


@pytest.fixture
def catalog(db):
    catalog_store.all_rows()
    return db


def test_exact_18_prices_and_no_other_listed_offers(catalog):
    store.create_order('old', 'buyer@example.test', 'plus-shared-1m', '39')
    before = store.get_order('old')
    with store._connect() as conn:
        result = launch.apply(conn, expected_fingerprint=launch.fingerprint(conn))
        first = launch.snapshot(conn)
        again = launch.apply(conn, expected_fingerprint=launch.fingerprint(conn))
        assert launch.snapshot(conn) == first
    assert result['listed'] == 18 and not again['updated'] and not again['deleted']
    expected = {('plus',5):(12,31,87),('plus',3):(21,51,143),('plus',1):(62,154,431),
                ('pro',5):(54,136,381),('pro',3):(91,227,635),('pro',1):(272,680,1904)}
    listed = plans.all_plans()
    assert len(listed) == 18
    for (tier, seats), prices in expected.items():
        rows = sorted((r for r in listed if r['tier']==tier and r['seat_count']==seats),key=lambda r:r['days'])
        assert [r['days'] for r in rows] == [7,30,90]
        assert [r['amount_minor'] for r in rows] == [n*100 for n in prices]
        assert all(r['currency']=='CNY' for r in rows)
    assert store.get_order('old') == before
    assert plans.order_detail(before)['price'] == 39
    assert plans.plan_detail('plus-shared-1m') is None


def test_changed_catalog_is_not_overwritten(catalog):
    with store._connect() as conn:
        original = launch.fingerprint(conn)
        conn.execute('UPDATE plan_catalog SET version=version+1');conn.commit()
        before = launch.snapshot(conn)
        with pytest.raises(ValueError, match='Catalog changed'):
            launch.apply(conn, expected_fingerprint=original)
        assert launch.snapshot(conn) == before


@pytest.mark.parametrize('days,expected', [(7,1),(30,3),(90,6)])
def test_retention_matches_trial_operation_rules(days,expected):
    assert seed_lifecycle.retention_days(days) == expected

@pytest.mark.parametrize('days,hold', [(7,1),(30,3),(90,6)])
def test_real_paid_seat_releases_at_exact_retention_boundary(catalog, monkeypatch, days, hold):
    import time
    from utils import configs, entitlement_store, seat_store
    from test_memory_fixture_support import prepared_memory_off
    now = 1800000000
    monkeypatch.setattr(time, 'time', lambda: now)
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    with store._connect() as conn:
        launch.apply(conn, expected_fingerprint=launch.fingerprint(conn))
    email = 'retention@example.test'
    store.create_user_with_trial(email, password_hash='synthetic', seed='retain-seed',status='active',trial_total=0,trial_tier='plus')
    store.upsert_account('retain-account', plan_type='plus',status='healthy')
    prepared_memory_off('retain-account',now=now)
    pid=f'launch-202609-plus-3p-{days}d'
    store.create_order('retain-order',email,pid,str(plans.plan_detail(pid)['price']))
    assert store.settle_order('retain-order',now=now)
    ent=entitlement_store.sync_user_entitlements(email,now=now)['entitlements'][0]
    assert entitlement_store.activate_entitlement(email,ent['entitlement_id'],now=now)['status']=='active'
    expiry=store.get_order('retain-order')['expires_at']
    assert expiry==now+days*86400
    with store._connect() as conn:
        seat=seat_store.get(conn,ent['entitlement_id'])
        assert seat_store.retained(conn,seat,email,'plus',expiry+hold*86400-1)
        assert not seat_store.retained(conn,seat,email,'plus',expiry+hold*86400)
