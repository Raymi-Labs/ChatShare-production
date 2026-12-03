"""Vehicle promise retention, expired Hold reuse and mutable catalog boundaries."""
import time

import pytest
from test_memory_fixture_support import prepared_memory_off

from utils import catalog_store, configs, entitlement_store, payment, plans, seed_lifecycle, store

NOW = 1800000000


@pytest.fixture(autouse=True)
def isolated(db, monkeypatch):
    monkeypatch.setattr(time, 'time', lambda: NOW)
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    for token in ('a', 'b'):
        store.upsert_account(token, plan_type='plus', status='healthy')
        prepared_memory_off(token, now=NOW)
    for name in ('one','two','three','four'):
        store.create_user_with_trial(name+'@example.test', password_hash='synthetic', seed=name,
                                     status='active',trial_tier='plus',trial_total=0)
    for n in (3,5):
        plans.save_plan('offer-'+str(n),tier='plus',density='shared',seat_count=n,duration_days=1,amount_minor=200)


def reserve(oid, who='one', size=3):
    return store.create_order(oid,who+'@example.test','offer-'+str(size),'0.01',currency='USD',
                              payment_provider='epay',payment_method='alipay',if_absent=True,reserve_capacity=True)


def pay(oid):
    order=store.get_order(oid)
    store.settle_verified_payment(payment.VerifiedPaymentReceipt(order_id=oid,provider='epay',transaction_id='txn-'+oid,
        amount_minor=order['amount_minor'],currency='CNY',paid_at=NOW,time_source='provider_callback'),now=NOW)
    item=entitlement_store.list_user_entitlements(order['email'],NOW)['entitlements'][0]
    return entitlement_store.activate_entitlement(order['email'],item['entitlement_id'],NOW)


def test_same_user_pending_purchase_cannot_change_n_using_other_empty_supply():
    reserve('first')
    with pytest.raises(store.OrderCapacityError):
        reserve('different-size',size=5)
    assert store.get_order('different-size') is None
    assert reserve('same-size')


def test_mutable_offer_cannot_reprice_existing_resume_or_legacy_settlement():
    reserve('snapshot')
    assert store.get_order('snapshot')['amount_minor']==200
    assert store.get_order('snapshot')['currency']=='CNY'
    plans.save_plan('offer-3',tier='pro',density='solo',seat_count=1,duration_days=365,amount_minor=15000,listed=False)
    seed_lifecycle.reserve_pending_order('snapshot',now=NOW)
    assert store.settle_order('snapshot',now=NOW)
    assert store.get_order('snapshot')['expires_at']==NOW+86400
    with store._connect() as conn:
        terms=catalog_store.order_terms(conn,'snapshot')
    assert terms['tier']=='plus' and terms['seat_count']==3


def test_cancelled_last_hold_releases_size_for_new_offer():
    store.set_account_status('b','disabled')
    reserve('old')
    with store._connect() as conn:
        conn.execute("UPDATE orders SET status='cancelled' WHERE order_id='old'")
    assert reserve('new','two',5)


def test_expired_last_hold_releases_size_without_cleanup_worker():
    store.set_account_status('b','disabled')
    reserve('old')
    with store._connect() as conn:
        conn.execute('UPDATE orders SET created_at=? WHERE order_id=?',(NOW-configs.order_pending_ttl,'old'))
    assert reserve('new','two',5)


def test_explicit_capacity_preview_excludes_incompatible_occupied_car():
    store.set_account_status('b','disabled')
    reserve('first')
    assert seed_lifecycle.capacity_check('plus','shared',NOW,seat_count=3)['ok']
    assert not seed_lifecycle.capacity_check('plus','shared',NOW,seat_count=5)['ok']


def test_vehicle_identity_survives_credential_rotation_and_config_change(monkeypatch):
    store.set_account_status('b','disabled')
    reserve('first')
    first=pay('first')
    assert store.rename_account('a','rotated-a')
    prepared_memory_off('rotated-a',now=NOW)
    monkeypatch.setattr(configs,'max_shared_seeds_per_account',99)
    for oid,who in [('second','two'),('third','three')]:
        reserve(oid,who)
        assert pay(oid)['account_id']==first['account_id']
    assert reserve('overflow','four')
    assert store.get_meta('checkout.capacity.v1:overflow') is None
    overflow = pay('overflow')
    assert overflow['status'] == 'pending_activation'
    assert overflow['account_id'] is None
    assert seed_lifecycle.capacity_check('plus', 'shared', NOW, seat_count=3)['used'] == 3


def test_legacy_routing_cannot_exceed_formal_vehicle_promise(monkeypatch):
    store.set_account_status('b','disabled')
    for oid,who in [('first','one'),('second','two'),('third','three')]:
        reserve(oid,who)
        pay(oid)
    store.create_order('direct-paid','four@example.test','offer-3','2')
    store.activate_order('direct-paid',NOW+86400)
    monkeypatch.setattr(configs,'max_shared_seeds_per_account',99)
    with pytest.raises(seed_lifecycle.LifecycleDenied):
        seed_lifecycle.route_seed('four',99,now=NOW)
