"""Subscription windows preserve verified service starts after audited compensation.

The observed failure: extending an already prepaid seven-day renewal by one
hour invented a gap by reconstructing start as expiry minus SKU duration.
Real verified settlement, Seats, admin events and authenticated HTTP/Jinja run.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import html
import re
import time

import pytest

import test_tc_007_subscription_retention as retention
from gateway import user
from utils import admin_entitlement_ops as operations, configs, entitlement_store, payment, plans, store

surface = retention.surface
NOW, DAY, EMAIL = retention.NOW, retention.DAY, retention.EMAIL


def paid(surface, oid, *, when=NOW):
    surface.clock[0] = when
    retention.prepared_memory_off('synthetic-subscription-plus', now=when)
    plan = 'plus-shared-1w'
    amount = plans.plan_detail(plan)['price']
    store.create_order(oid, EMAIL, plan, str(amount), payment_provider='epay',
                       payment_method='alipay', currency='CNY')
    receipt = payment.VerifiedPaymentReceipt(order_id=oid, provider='epay',
        transaction_id='synthetic-transaction-'+oid, amount_minor=int(Decimal(str(amount))*100),
        currency='CNY', paid_at=when, time_source='provider_callback')
    assert store.settle_verified_payment(receipt, now=when)
    entitlement = entitlement_store.sync_user_entitlements(EMAIL, now=when)['entitlements'][0]
    assert entitlement_store.activate_entitlement(EMAIL, entitlement['entitlement_id'], now=when)['status'] == 'active'
    return store.get_order(oid)


def compensate(oid, seconds):
    before = store.get_order(oid)
    entitlement = operations.lookup(EMAIL)['entitlements'][0]
    body = {'action': 'compensate', 'entitlement_id': entitlement['entitlement_id'],
            'order_id': oid, 'expected_version': entitlement['version'],
            'reason': 'synthetic verified interruption', 'operation_id': 'compensate-'+oid,
            'extra_seconds': seconds}
    preview = operations.preview(body)
    assert preview['before'] and preview['after']
    assert store.get_order(oid) == before
    result = operations.commit({**body, 'confirmed': True}, 'synthetic-admin')
    assert result['status'] == 'completed' and result['event_id']
    assert operations.get_operation(body['operation_id']) == result
    after = store.get_order(oid)
    assert after['service_start_at'] == before['service_start_at']
    assert after['expires_at'] == before['expires_at']+seconds
    return after


def rendered_windows(surface):
    signed = user._issue_session(EMAIL, sid=retention.SID)
    response = surface.client.get('/subscriptions', headers={
        'cookie': configs.user_session_cookie+'='+signed})
    assert response.status_code == 200, response.text
    return re.findall(r'<section\b[^>]*class="sub"[^>]*>(.*?)</section>', response.text, re.S)


def date(stamp):
    return datetime.fromtimestamp(stamp, timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S')


def visible(markup):
    return html.unescape(re.sub('<[^>]+>', ' ', markup))


def test_compensation_extends_end_without_shifting_verified_paid_start(surface):
    initial = paid(surface, 'first-week')
    assert initial['service_start_at'] == NOW and initial['expires_at'] == NOW+7*DAY
    adjusted = compensate('first-week', 2*DAY)
    windows = rendered_windows(surface)
    assert len(windows) == 1
    assert date(initial['service_start_at'])+' → '+date(adjusted['expires_at']) in html.unescape(windows[0]), (
        'Compensation must extend the paid service window without moving its original start')


@pytest.mark.parametrize('extra_seconds', [0, 3600], ids=['unadjusted-control', 'compensated-renewal'])
def test_prepaid_renewal_stays_one_window_with_true_source_ranges(surface, extra_seconds):
    first = paid(surface, 'first-week')
    renewal = paid(surface, 'second-week', when=NOW+60)
    assert renewal['service_start_at'] == first['expires_at']
    assert renewal['verified_paid_at'] < renewal['service_start_at']
    if extra_seconds:
        renewal = compensate('second-week', extra_seconds)
    windows = rendered_windows(surface)
    assert len(windows) == 1, 'Audited compensation cannot split two continuously paid periods'
    text = html.unescape(windows[0])
    assert '续费叠加' in text and 'first-week' in text and 'second-week' in text
    assert date(first['service_start_at'])+' → '+date(renewal['expires_at']) in text
    assert date(renewal['service_start_at'])+' → '+date(renewal['expires_at']) in text
