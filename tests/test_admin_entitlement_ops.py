"""Recovery and operator-page checks beyond the protected TC-013 baseline."""
from decimal import Decimal
from pathlib import Path
import time

from fastapi import FastAPI
from fastapi.testclient import TestClient
from jinja2 import FileSystemLoader
import pytest

from app import templates
from gateway import admin
from gateway.admin_entitlement_ops import router
from test_memory_fixture_support import prepared_memory_off
from utils import admin_entitlement_ops as ops
from utils import configs, entitlement_store, payment, plans, store


@pytest.fixture
def paid(db, monkeypatch):
    now = int(time.time())
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    monkeypatch.setattr(configs, 'app_env', 'test')
    store.create_user_with_trial('ops@example.test', password_hash='synthetic', seed='synthetic-user-seed',
                                 status='active', trial_tier='plus', trial_total=0)
    store.upsert_account('synthetic-upstream-secret', plan_type='plus', status='healthy')
    prepared_memory_off('synthetic-upstream-secret', now=now)
    price = plans.plan_detail('plus-shared-1d')['price']
    store.create_order('ops-order', 'ops@example.test', 'plus-shared-1d', str(price), payment_provider='epay',
                       payment_method='alipay', currency='CNY')
    amount = int(Decimal(str(price)) * 100)
    store.settle_verified_payment(payment.VerifiedPaymentReceipt(
        order_id='ops-order', provider='epay', transaction_id='ops-transaction', amount_minor=amount,
        currency='CNY', paid_at=now, time_source='provider_callback'), now=now)
    row = entitlement_store.list_user_entitlements('ops@example.test', now)['entitlements'][0]
    entitlement_store.activate_entitlement('ops@example.test', row['entitlement_id'], now)
    row = ops.lookup('ops-order')['entitlements'][0]
    return {'action': 'refund', 'entitlement_id': row['entitlement_id'], 'order_id': 'ops-order',
            'expected_version': row['version'], 'reason': 'operator verified exception',
            'operation_id': 'ops-refund', 'channel': 'provider', 'amount_minor': amount, 'confirmed': True}


def test_provider_sees_durable_pending_claim_before_external_call(paid, monkeypatch):
    class Channel:
        name = 'epay'
        def refund(self, order, transaction_id, amount):
            saved = ops.get_operation(paid['operation_id'])
            assert saved['status'] == 'pending'
            assert store.get_order('ops-order')['status'] == 'refunding'
            assert transaction_id == 'ops-transaction'
            assert amount == Decimal(paid['amount_minor']) / 100
            return payment.ProviderRefund(payment.REFUND_SUCCEEDED)
    monkeypatch.setattr(payment, 'get_provider', lambda _: Channel())
    result = ops.commit(paid, 'admin:test')
    assert result['status'] == 'confirmed'
    assert result['confirmation_source'] == 'provider'
    assert store.get_order('ops-order')['status'] == 'refunded'
    with store._connect() as conn:
        states = conn.execute('SELECT status FROM admin_entitlement_events ORDER BY id').fetchall()
    assert states == [('pending',), ('confirmed',)]
    assert len(store.list_notifications('ops@example.test', strict=True)) == 1


def test_pending_and_unknown_can_be_reconciled_without_resending(paid, monkeypatch):
    class Channel:
        calls = 0
        queries = 0
        def refund(self, *_):
            self.calls += 1
            return payment.ProviderRefund(payment.REFUND_PENDING)
        def query_refund(self, *_):
            self.queries += 1
            if self.queries in (1, 3):
                raise TimeoutError('synthetic lost response')
            return payment.ProviderRefund(payment.REFUND_PENDING if self.queries == 2 else payment.REFUND_SUCCEEDED)
    channel = Channel()
    monkeypatch.setattr(payment, 'get_provider', lambda _: channel)
    assert ops.commit(paid, 'admin:test')['status'] == 'pending'
    assert ops.reconcile(paid['operation_id'])['status'] == 'unknown'
    assert ops.reconcile(paid['operation_id'])['status'] == 'pending'
    assert ops.reconcile(paid['operation_id'])['status'] == 'unknown'
    assert ops.reconcile(paid['operation_id'])['status'] == 'confirmed'
    assert ops.commit(paid, 'admin:another')['status'] == 'confirmed'
    assert channel.calls == 1
    assert len(store.list_notifications('ops@example.test', strict=True)) == 1


def test_failed_provider_refund_is_not_reported_as_returned_money(paid, monkeypatch):
    class Channel:
        def refund(self, *_):
            return payment.ProviderRefund(payment.REFUND_FAILED, reason='private upstream error text')
    monkeypatch.setattr(payment, 'get_provider', lambda _: Channel())
    result = ops.commit(paid, 'admin:test')
    assert result['status'] == 'failed'
    assert store.get_order('ops-order')['status'] == 'paid'
    assert store.list_notifications('ops@example.test')[0]['kind'] == 'refund_failed'
    assert 'private upstream error text' not in str(result)


def test_notification_insert_failure_rolls_back_local_and_audit_rows(paid):
    body = {**paid, 'action': 'compensate', 'extra_seconds': 3600}
    before = store.get_order('ops-order')
    with store._connect() as conn:
        conn.execute("CREATE TRIGGER reject_notification BEFORE INSERT ON notifications BEGIN SELECT RAISE(ABORT,'synthetic'); END")
    with pytest.raises(Exception, match='synthetic'):
        ops.commit(body, 'admin:test')
    assert store.get_order('ops-order') == before
    assert ops.get_operation(body['operation_id']) is None
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM admin_entitlement_events').fetchone()[0] == 0


def test_offline_notification_has_distinct_honest_kind(paid):
    result = ops.commit({**paid, 'channel': 'offline', 'reference': 'verified-bank-record'}, 'admin:test')
    assert result['confirmation_source'] == 'verified_offline'
    assert store.list_notifications('ops@example.test')[0]['kind'] == 'refund_offline_recorded'


def test_compensation_after_retention_does_not_resurrect_old_seat(paid, monkeypatch):
    from utils import seat_store
    now = store.get_order('ops-order')['expires_at'] + 40 * 86400
    monkeypatch.setattr(time, 'time', lambda: now)
    row = ops.lookup('ops-order')['entitlements'][0]
    body = {**paid, 'action': 'compensate', 'extra_seconds': 60 * 86400, 'expected_version': row['version']}
    forecast = ops.preview(body)
    result = ops.commit(body, 'admin:test')
    assert forecast['after']['status'] == result['after']['status'] == 'pending_activation'
    assert forecast['after']['account_id'] == result['after']['account_id'] is None
    with store._connect() as conn:
        assert seat_store.get(conn, row['entitlement_id']).released


def test_operator_page_is_renderable_without_secrets_and_requires_login(paid, monkeypatch):
    monkeypatch.setattr(admin, 'admin_password', 'synthetic-admin-page-password')
    monkeypatch.setattr(admin, 'admin_ip_whitelist', [])
    monkeypatch.setattr(templates.env, 'loader', FileSystemLoader(str(Path(__file__).resolve().parents[1] / 'templates')))
    local = FastAPI()
    local.include_router(router)
    client = TestClient(local)
    assert client.get('/admin/entitlement-ops', follow_redirects=False).status_code == 302
    client.cookies.set('admin_auth', 'synthetic-admin-page-password')
    page = client.get('/admin/entitlement-ops')
    assert page.status_code == 200
    assert '核对操作影响' in page.text and '登记已核实线下退款' in page.text
    assert 'synthetic-admin-page-password' not in page.text
    assert 'synthetic-upstream-secret' not in page.text
    assert page.headers['cache-control'] == 'no-store'


@pytest.mark.parametrize('field,value', [('extra_seconds', True), ('extra_seconds', 0),
                                        ('extra_seconds', 365 * 86400 + 1)])
def test_invalid_compensation_is_rejected(paid, field, value):
    before = store.get_order('ops-order')
    with pytest.raises(ops.OperationError):
        ops.commit({**paid, 'action': 'compensate', field: value}, 'admin:test')
    assert store.get_order('ops-order') == before
