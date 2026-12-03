"""TC-013/006: explicit, previewed admin mutations against real dual-tier state.

Approved JSON lookup/preview/commit/reconcile routes; no auth or CSRF bypass.
Only provider refunds are synthetic. Durable SQL observations prove the local
mutation/audit contract, not real money transfer or rendered browser UX.
"""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import importlib
import json
import time

import pytest
from fastapi.testclient import TestClient
from test_memory_fixture_support import prepared_memory_off

from app import app
from gateway import admin
from utils import configs, entitlement_store, payment, plans, seat_store, store

NOW = 1_800_000_000
DAY = 86400
ROOT = '/admin/api/entitlement-ops'
ADMIN = 'synthetic-admin-secret'
EMAIL = 'dual-owner@example.test'


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    monkeypatch.setattr(time, 'time', lambda: NOW)
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    monkeypatch.setattr(configs, 'app_env', 'test')
    monkeypatch.setattr(admin, 'admin_password', ADMIN)
    monkeypatch.setattr(admin, 'admin_ip_whitelist', [])
    monkeypatch.setattr(admin, 'admin_ip_whitelist_bypass_file', '')
    monkeypatch.setattr(admin, 'admin_ip_whitelist_dryrun', False)
    admin.rate_limit_buckets.clear()
    yield
    admin.rate_limit_buckets.clear()


@pytest.fixture(autouse=True)
def database(environment, db):
    return db


def client(*, authenticated=True):
    result = TestClient(app, raise_server_exceptions=False)
    if authenticated:
        result.cookies.set('admin_auth', ADMIN)
    result.cookies.set(configs.user_csrf_cookie, 'test-csrf')
    return result


def account(token, tier='plus'):
    store.upsert_account(token, plan_type=tier, status='healthy')
    prepared_memory_off(token, now=NOW)
    return store.get_account(token)['account_id']


def paid(oid, tier):
    plan = tier + '-shared-1d'
    price = plans.plan_detail(plan)['price']
    store.create_order(oid, EMAIL, plan, str(price), payment_provider='epay',
                       payment_method='alipay', currency='CNY')
    receipt = payment.VerifiedPaymentReceipt(
        order_id=oid, provider='epay', transaction_id='txn-' + oid,
        amount_minor=int(Decimal(str(price)) * 100), currency='CNY',
        paid_at=NOW, time_source='provider_callback')
    assert store.settle_verified_payment(receipt, now=NOW)
    eid = item(tier)['entitlement_id']
    assert entitlement_store.activate_entitlement(EMAIL, eid, NOW)['status'] == 'active'
    return receipt


@pytest.fixture
def dual():
    store.create_user_with_trial(EMAIL, password_hash='synthetic', seed='private-user-seed',
                                 status='active', trial_tier='plus', trial_total=0)
    account('private-upstream-plus')
    account('private-upstream-pro', 'pro')
    receipts = {tier: paid(tier + '-order', tier) for tier in ('plus', 'pro')}
    return receipts


def item(tier):
    return next(row for row in entitlement_store.list_user_entitlements(EMAIL, NOW)['entitlements']
                if row['tier'] == tier)


def seat(tier):
    with store._connect() as conn:
        return seat_store.for_user_tier(conn, EMAIL, tier)


def snapshot(tier):
    return {'item': item(tier), 'seat': seat(tier),
            'order': store.get_order(tier + '-order', strict=True)}


def lookup(c, query=EMAIL):
    response = c.get(ROOT + '/lookup', params={'query': query})
    assert response.status_code == 200, response.text
    return response.json()


def command(c, action='compensate', *, op='operation-one', tier='plus', **fields):
    row = next(x for x in lookup(c)['entitlements'] if x['tier'] == tier)
    return {'action': action, 'entitlement_id': row['entitlement_id'],
            'order_id': tier + '-order', 'expected_version': row['version'],
            'reason': 'verified service interruption', 'operation_id': op,
            'extra_seconds': DAY, 'csrf_token': 'test-csrf', **fields}


def post(c, stage, body, expected=200):
    response = c.post(ROOT + '/' + stage, json=body)
    assert response.status_code == expected, response.text
    return response.json()


def execute(c, body):
    preview = post(c, 'preview', body)
    assert preview['before'] and preview['after'] and preview['impact']
    return post(c, 'commit', {**body, 'confirmed': True})


def operation(opid):
    module = importlib.import_module('utils.admin_entitlement_ops')
    return module.get_operation(opid)


def assert_private_absent(value):
    text = json.dumps(value)
    for secret in (ADMIN, 'private-user-seed', 'private-upstream-plus', 'private-upstream-pro'):
        assert secret not in text


def test_real_verified_dual_tier_fixture_control(dual):
    assert item('plus')['status'] == item('pro')['status'] == 'active'
    assert seat('plus').account_id != seat('pro').account_id
    assert store.get_order('plus-order')['amount_minor'] == dual['plus'].amount_minor


def test_lookup_by_user_and_order_returns_both_entitlements_without_credentials(dual):
    c = client()
    by_user = lookup(c)
    by_order = lookup(c, 'plus-order')
    assert by_user['user_id'] == by_order['user_id']
    for result in (by_user, by_order):
        assert {x['tier'] for x in result['entitlements']} == {'plus', 'pro'}
        assert {x['entitlement_id'] for x in result['entitlements']} == {
            item('plus')['entitlement_id'], item('pro')['entitlement_id']}
        assert all(x['version'] is not None for x in result['entitlements'])
        assert_private_absent(result)


def test_preview_is_read_only_and_compensation_is_explicit_atomic_deduplicated(dual):
    c = client()
    body = command(c)
    plus, pro = snapshot('plus'), snapshot('pro')
    notifications = store.list_notifications(EMAIL, strict=True)
    preview = post(c, 'preview', body)
    assert preview['impact'] and preview['before'] and preview['after']
    assert snapshot('plus') == plus and snapshot('pro') == pro
    assert store.list_notifications(EMAIL, strict=True) == notifications
    result = post(c, 'commit', {**body, 'confirmed': True})
    assert result['status'] == 'completed'
    assert result['actor'] and result['before'] and result['after'] and result['event_id']
    assert_private_absent(result)
    assert store.get_order('plus-order')['expires_at'] == plus['order']['expires_at'] + DAY
    assert snapshot('pro') == pro
    assert operation(body['operation_id']) == result
    assert post(c, 'commit', {**body, 'confirmed': True}) == result
    feed = store.list_notifications(EMAIL, strict=True)
    assert len(feed) == len(notifications) + 1
    assert sum(n['dedupe_key'] == result['event_id'] for n in feed) == 1
    assert store.get_order('plus-order')['expires_at'] == plus['order']['expires_at'] + DAY
    # Event-time replay must retain the audited extension.
    store.settle_verified_payment(dual['plus'], now=NOW + 1)
    assert store.get_order('plus-order')['expires_at'] == plus['order']['expires_at'] + DAY


@pytest.mark.parametrize('field,value', [('reason', ''), ('entitlement_id', ''),
                                        ('order_id', ''), ('confirmed', False)])
def test_commit_requires_reason_explicit_targets_and_confirmation(dual, field, value):
    c = client()
    body = {**command(c), 'confirmed': True, field: value}
    before = snapshot('plus'), snapshot('pro')
    response = c.post(ROOT + '/commit', json=body)
    assert response.status_code in (400, 422), response.text
    assert (snapshot('plus'), snapshot('pro')) == before


def test_admin_auth_and_csrf_remain_real_http_boundaries(dual):
    authorized = client()
    body = command(authorized)
    assert client(authenticated=False).get(ROOT + '/lookup', params={'query': EMAIL}).status_code == 401
    for stage in ('preview', 'commit', 'reconcile'):
        response = authorized.post(ROOT + '/' + stage,
                                   json={**body, 'confirmed': True, 'csrf_token': 'wrong'})
        assert response.status_code == 403, response.text
    assert store.get_order('plus-order')['expires_at'] == NOW + DAY


def test_stale_version_and_operation_payload_reuse_rejected_without_second_mutation(dual):
    c = client()
    first, stale = command(c), command(c, op='stale')
    execute(c, first)
    expiry = store.get_order('plus-order')['expires_at']
    post(c, 'commit', {**stale, 'confirmed': True}, 409)
    post(c, 'commit', {**first, 'extra_seconds': 2 * DAY, 'confirmed': True}, 409)
    assert store.get_order('plus-order')['expires_at'] == expiry


def test_two_admins_same_version_only_one_compensation_commits(dual):
    c = client()
    bodies = [command(c, op='race-' + str(i)) for i in range(2)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(lambda body: client().post(ROOT + '/commit',
                              json={**body, 'confirmed': True}), bodies))
    assert sorted(response.status_code for response in responses) == [200, 409]
    assert store.get_order('plus-order')['expires_at'] == NOW + 2 * DAY


def test_event_failure_rolls_back_local_mutation_and_notifications(dual, monkeypatch):
    c = client()
    body = command(c)
    before = snapshot('plus'), store.list_notifications(EMAIL, strict=True)
    module = importlib.import_module('utils.admin_entitlement_ops')
    def unavailable(*args, **kwargs):
        raise store.StoreError('synthetic event write failure')
    monkeypatch.setattr(module, '_append_event', unavailable)
    response = c.post(ROOT + '/commit', json={**body, 'confirmed': True})
    assert response.status_code >= 500
    assert snapshot('plus') == before[0]
    assert store.list_notifications(EMAIL, strict=True) == before[1]
    assert operation(body['operation_id']) is None


def test_fault_switch_preserves_time_and_other_tier_and_does_not_revert_on_recovery(dual):
    c = client()
    old, pro = snapshot('plus'), snapshot('pro')
    replacement = account('replacement-plus')
    store.upsert_account('private-upstream-plus', status='unhealthy')
    result = execute(c, command(c, 'switch', account_id=replacement))
    assert result['status'] == 'completed'
    assert seat('plus').account_id == replacement
    assert seat('plus').generation > old['seat'].generation
    assert store.get_order('plus-order')['expires_at'] == old['order']['expires_at']
    assert snapshot('pro') == pro
    store.upsert_account('private-upstream-plus', status='healthy')
    entitlement_store.activate_entitlement(EMAIL, item('plus')['entitlement_id'], NOW)
    assert seat('plus').account_id == replacement


@pytest.mark.parametrize('target', ['wrong-tier', 'unhealthy', 'full'])
def test_fault_switch_rechecks_target_compatibility_and_capacity(dual, target):
    c = client()
    aid = account('candidate', 'pro' if target == 'wrong-tier' else 'plus')
    if target == 'unhealthy':
        store.upsert_account('candidate', status='unhealthy')
    elif target == 'full':
        # Existing solo occupancy must exclude this account from another owner's switch.
        store.upsert_user_auth('exclusive@example.test', password_hash='x', seed='solo-seed', status='active')
        store.upsert_user('solo-seed', current_account='candidate', plan_type='plus', status='active')
        store.create_order('solo-order', 'exclusive@example.test', 'plus-solo-1d', '10', status='paid')
        with store._connect() as conn:
            conn.execute('UPDATE orders SET expires_at=? WHERE order_id=?', (NOW + DAY, 'solo-order'))
    body = command(c, 'switch', account_id=aid)
    before = seat('plus'), snapshot('pro')
    response = c.post(ROOT + '/commit', json={**body, 'confirmed': True})
    assert response.status_code in (400, 409, 422), response.text
    assert (seat('plus'), snapshot('pro')) == before


def test_order_and_entitlement_must_belong_together(dual):
    c = client()
    body = command(c, order_id='pro-order')
    before = snapshot('plus'), snapshot('pro')
    response = c.post(ROOT + '/commit', json={**body, 'confirmed': True})
    assert response.status_code in (400, 409, 422), response.text
    assert (snapshot('plus'), snapshot('pro')) == before


def test_verified_offline_exceptional_refund_revokes_only_target_and_is_idempotent(dual):
    c = client()
    pro = snapshot('pro')
    body = command(c, 'refund', channel='offline', reference='verified-bank-refund-123',
                   amount_minor=dual['plus'].amount_minor)
    result = execute(c, body)
    assert result['status'] == 'confirmed'
    assert store.get_order('plus-order')['status'] == 'refunded'
    assert item('plus')['status'] == 'revoked'
    assert snapshot('pro') == pro
    assert post(c, 'commit', {**body, 'confirmed': True}) == result
    assert operation(body['operation_id']) == result
    assert sum(n['dedupe_key'] == result['event_id'] for n in store.list_notifications(EMAIL)) == 1
    store.settle_verified_payment(dual['plus'], now=NOW + 1)
    assert store.get_order('plus-order')['status'] == 'refunded'
    assert snapshot('pro') == pro


@pytest.mark.parametrize('invalid', ['overpayment', 'missing-reference', 'unverified-money'])
def test_refund_requires_verified_money_bounded_total_and_offline_reference(dual, invalid):
    c = client()
    body = command(c, 'refund', channel='offline', reference='verified-refund',
                   amount_minor=dual['plus'].amount_minor)
    if invalid == 'overpayment':
        body['amount_minor'] += 1
    elif invalid == 'missing-reference':
        body['reference'] = ''
    else:
        with store._connect() as conn:
            conn.execute('DELETE FROM payment_receipts WHERE order_id=?', ('plus-order',))
    before = snapshot('plus'), snapshot('pro')
    response = c.post(ROOT + '/commit', json={**body, 'confirmed': True})
    assert response.status_code in (400, 409, 422), response.text
    assert (snapshot('plus'), snapshot('pro')) == before


def test_ambiguous_provider_result_persists_unknown_and_never_sends_second_refund(dual, monkeypatch):
    class Channel:
        name = 'epay'
        def __init__(self):
            self.refunds = []
        def refund(self, order, transaction_id, amount):
            self.refunds.append((order['order_id'], transaction_id, amount))
            raise TimeoutError('synthetic upstream response lost after accepting refund')
        def query(self, order):
            return payment.ProviderQuery(payment.QUERY_UNKNOWN)
    channel = Channel()
    monkeypatch.setattr(payment, 'get_provider', lambda name: channel)
    c = client()
    pro = snapshot('pro')
    body = command(c, 'refund', channel='provider', amount_minor=dual['plus'].amount_minor)
    result = execute(c, body)
    assert result['status'] == 'unknown'
    assert store.get_order('plus-order')['status'] == 'refunding'
    assert len(channel.refunds) == 1
    assert operation(body['operation_id'])['status'] == 'unknown'
    post(c, 'commit', {**body, 'confirmed': True})
    for _ in range(2):
        reconciled = post(c, 'reconcile', {'operation_id': body['operation_id'], 'csrf_token': 'test-csrf'})
        assert reconciled['status'] == 'unknown'
    assert len(channel.refunds) == 1
    assert snapshot('pro') == pro
    second = command(c, 'refund', op='another-refund', channel='provider',
                     amount_minor=dual['plus'].amount_minor)
    response = c.post(ROOT + '/commit', json={**second, 'confirmed': True})
    assert response.status_code in (400, 409, 422)
    assert len(channel.refunds) == 1
