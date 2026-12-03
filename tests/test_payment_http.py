"""Receipt wiring regressions independent of the acceptance test fixtures."""
from dataclasses import replace
import time

import pytest
from test_memory_fixture_support import prepared_memory_off

from gateway import saas
from utils import configs, entitlement_store, payment, store

NOW = 1_800_000_000
EMAIL = 'http-unit@example.test'


@pytest.fixture(autouse=True)
def isolated(db, monkeypatch):
    monkeypatch.setattr(time, 'time', lambda: NOW)
    monkeypatch.setattr(configs, 'app_env', 'test')
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    store.create_user_with_trial(EMAIL, password_hash='synthetic', seed='http-unit',
                                 status='active', trial_tier='plus', trial_total=0)
    store.upsert_account('unit-account', plan_type='plus', status='healthy')
    prepared_memory_off('unit-account', now=NOW)


def order(oid='unit', provider='epay'):
    store.create_order(oid, EMAIL, 'plus-shared-1d', '2.00',
                       payment_provider=provider, currency='CNY')
    return store.get_order(oid)


def receipt(oid='unit', source='provider_callback', paid_at=NOW - 100):
    return payment.VerifiedPaymentReceipt(oid, 'epay', 'txn-' + oid, 200, 'CNY', paid_at, source)


@pytest.mark.parametrize('first,second', [('provider_callback', 'provider_query'), ('provider_query', 'provider_callback')])
def test_corroboration_preserves_original_time_source_and_window(first, second):
    order()
    original = receipt(source=first)
    assert saas._fulfil_order('unit', receipt=original)['settled']
    before = store.get_order('unit')
    assert not saas._fulfil_order('unit', receipt=replace(original, time_source=second))['settled']
    assert store.get_payment_receipt('epay', 'txn-unit')['time_source'] == first
    assert store.get_order('unit') == before


def test_different_source_cannot_hide_changed_payment_time():
    order()
    original = receipt()
    saas._fulfil_order('unit', receipt=original)
    before = store.get_order('unit')
    with pytest.raises(payment.PaymentError, match='conflicts'):
        saas._fulfil_order('unit', receipt=replace(original, time_source='provider_query', paid_at=NOW - 99))
    assert store.get_order('unit') == before


def test_real_provider_cannot_claim_mock_source_or_server_clock():
    with pytest.raises(payment.PaymentError):
        receipt(source='mock_server_time')
    channel = type('RealChannel', (), {'name': 'epay', 'is_mock': False})()
    callback = payment.ProviderCallback('unit', 'txn', '2', 'CNY', 'epay',
                                        paid_at=NOW, time_source='mock_server_time')
    with pytest.raises(payment.PaymentError):
        payment.verified_receipt(channel, callback)
    with pytest.raises(payment.PaymentError):
        payment.mock_receipt(channel, order(), now=NOW)


def test_mock_is_disabled_outside_test_and_development_even_for_direct_seam(monkeypatch):
    current = order(provider='mock')
    provider = payment.MockProvider()
    simulation = payment.mock_receipt(provider, current, now=NOW)
    monkeypatch.setattr(configs, 'app_env', 'production')
    with pytest.raises(payment.PaymentError):
        payment.mock_receipt(provider, current, now=NOW)
    with pytest.raises(payment.PaymentError):
        store.settle_verified_payment(simulation, now=NOW)
    assert store.get_payment_receipt('mock', simulation.transaction_id) is None


def test_mock_resume_keeps_first_server_time_and_one_seat():
    current = order(provider='mock')
    provider = payment.MockProvider()
    first = payment.mock_receipt(provider, current, now=NOW)
    saas._fulfil_order('unit', receipt=first)
    next_receipt = payment.mock_receipt(provider, current, now=NOW + 100)
    assert next_receipt == first
    assert not saas._fulfil_order('unit', receipt=next_receipt, now=NOW + 100)['settled']
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM payment_receipts').fetchone()[0] == 1
        assert conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0] == 1


def test_formal_allocation_storage_failure_keeps_committed_money(monkeypatch):
    order()
    def broken(*args, **kwargs):
        raise store.StoreError('synthetic allocation failure')
    monkeypatch.setattr(entitlement_store, 'activate_entitlement', broken)
    result = saas._fulfil_order('unit', receipt=receipt())
    assert result == {'settled': True, 'paid': True, 'allocated': False, 'reason': 'store_error'}
    assert store.get_order('unit')['expires_at'] == NOW - 100 + 86400
    assert store.get_payment_receipt('epay', 'txn-unit')['paid_at'] == NOW - 100


def test_unknown_time_does_not_call_formal_allocation(monkeypatch):
    order()
    def forbidden(*args, **kwargs):
        raise AssertionError('Unknown payment time must not allocate')
    monkeypatch.setattr(entitlement_store, 'activate_entitlement', forbidden)
    result = saas._fulfil_order('unit', receipt=receipt(source='', paid_at=None))
    assert result['paid'] and not result['allocated']
    assert result['reason'] == 'pending_time_verification'


def test_unknown_payment_time_result_page_does_not_invent_activation_or_expiry():
    order()
    saas._fulfil_order('unit', receipt=receipt(source='', paid_at=None))
    context = saas._payment_result_context(store.get_order('unit'), now=NOW)
    assert context['result_title'] == '已收款，待核实开通'
    assert context['expires_text'] == '—'
    assert not context['can_resume'] and not context['can_reorder']
