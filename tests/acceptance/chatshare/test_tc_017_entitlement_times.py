"""TC017/006: compact dates preserve authoritative second-level metadata.

Real verified settlement, formal Seats, device cookies and Jinja responses.
An independent UTC+8 oracle is used even when the host process runs in UTC.
"""
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import html
import re
import time

import pytest

import test_tc_007_subscription_retention as retention
import test_tc_007_subscription_windows as windows
from gateway import saas, user
from utils import configs, entitlement_store, payment, plans, store

surface = retention.surface
NOW, DAY, EMAIL = retention.NOW, retention.DAY, retention.EMAIL


def precise(stamp):
    return datetime.fromtimestamp(stamp, timezone(timedelta(hours=8))).strftime('%Y-%m-%d %H:%M:%S')


def text(markup):
    markup = re.sub(r'<(?:script|style)\b[^>]*>.*?</(?:script|style)>', '', markup, flags=re.S | re.I)
    return ' '.join(html.unescape(re.sub('<[^>]+>', ' ', markup)).split())


@pytest.fixture(autouse=True)
def utc_host(monkeypatch):
    # tzset is restored after monkeypatch restores the environment as well.
    with monkeypatch.context() as patch:
        patch.setenv('TZ', 'UTC')
        time.tzset()
        yield
    time.tzset()


@pytest.fixture
def pages(surface):
    surface.client.app.add_api_route('/dashboard', saas.dashboard_page, methods=['GET'])
    surface.client.app.add_api_route('/orders/{order_id}', saas.order_detail_page, methods=['GET'])
    return surface


def verified(pages, tier, oid, *, when, days=7):
    pages.clock[0] = when - 313
    plan = tier + '-shared-' + {7: '1w', 30: '1m'}[days]
    price = plans.plan_detail(plan)['price']
    store.create_order(oid, EMAIL, plan, str(price), payment_provider='epay',
                       payment_method='alipay', currency='CNY')
    pages.clock[0] = when
    retention.prepared_memory_off('synthetic-subscription-'+tier, now=when)
    receipt = payment.VerifiedPaymentReceipt(order_id=oid, provider='epay',
        transaction_id='synthetic-time-'+oid, amount_minor=int(Decimal(str(price))*100),
        currency='CNY', paid_at=when, time_source='provider_callback')
    assert store.settle_verified_payment(receipt, now=when)
    ent = next(e for e in entitlement_store.sync_user_entitlements(EMAIL, now=when)['entitlements']
               if e['tier'] == tier)
    assert entitlement_store.activate_entitlement(EMAIL, ent['entitlement_id'], now=when)['status'] == 'active'
    return store.get_order(oid), ent


def get(pages, route):
    signed = user._issue_session(EMAIL, sid=retention.SID)
    response = pages.client.get(route, headers={'cookie': configs.user_session_cookie+'='+signed})
    assert response.status_code == 200, response.text
    return response.text


def dashboard_cards(markup):
    articles = re.findall(r'<article\b[^>]*class="entitlement"[^>]*>(.*?)</article>', markup, re.S)
    assert articles, 'Real Dashboard must render the owner entitlement cards'
    return {tier: next(a for a in articles if re.search(r'<h2>\s*'+tier+r'\s*</h2>', a, re.I))
            for tier in ('plus', 'pro') if any(re.search(r'<h2>\s*'+tier+r'\s*</h2>', a, re.I) for a in articles)}


def fields(card):
    return {text(label): text(value) for label, value in
            re.findall(r'<dt\b[^>]*>(.*?)</dt>\s*<dd\b[^>]*>(.*?)</dd>', card, re.S)}


def value(card, label_pattern):
    matches = [v for k, v in fields(card).items() if re.search(label_pattern, k)]
    assert len(matches) == 1, 'One clearly labeled field required for '+label_pattern+': '+str(fields(card))
    return matches[0]


def test_dual_tier_dashboard_shows_compact_expiry_and_exact_metadata(pages):
    plus, _ = verified(pages, 'plus', 'precise-plus', when=NOW+17)
    pro, _ = verified(pages, 'pro', 'precise-pro', when=NOW+143, days=30)
    markup = get(pages, '/dashboard')
    assert 'UTC' not in text(markup), 'Timezone implementation details stay out of the overview'
    cards = dashboard_cards(markup)
    assert set(cards) == {'plus', 'pro'}
    for tier, order in [('plus', plus), ('pro', pro)]:
        card = cards[tier]
        assert precise(order['expires_at'])[:16] in value(card, r'有效期至|到期')
        assert 'title="'+precise(order['expires_at'])+'"' in card
        assert not any(re.search(r'付款|支付|本期开始', k) for k in fields(card))
        assert precise(order['created_at']) not in text(card), 'Order creation cannot masquerade as payment'
        assert '/chat/enter/' in card
        detail = get(pages, '/orders/'+order['order_id'])
        assert precise(order['verified_paid_at']) in text(detail)
        assert precise(order['service_start_at']) in text(detail)
    assert precise(pro['expires_at']) not in text(cards['plus'])
    assert precise(plus['expires_at']) not in text(cards['pro'])


def test_prepaid_compensated_renewal_distinguishes_paid_time_and_future_start(pages):
    first, _ = verified(pages, 'plus', 'time-first', when=NOW+17)
    renewal, _ = verified(pages, 'plus', 'time-renewal', when=NOW+79)
    adjusted = windows.compensate('time-renewal', 3607)
    assert adjusted['service_start_at'] == first['expires_at']
    assert adjusted['verified_paid_at'] < adjusted['service_start_at']
    card = dashboard_cards(get(pages, '/dashboard'))['plus']
    assert precise(adjusted['expires_at'])[:16] in value(card, r'有效期至|到期')
    assert 'title="'+precise(adjusted['expires_at'])+'"' in card
    rendered = windows.rendered_windows(pages)
    assert len(rendered) == 1, 'Compensation must not split continuously purchased service'
    assert precise(first['service_start_at'])+' → '+precise(adjusted['expires_at']) in html.unescape(rendered[0])
    assert precise(renewal['service_start_at'])+' → '+precise(adjusted['expires_at']) in html.unescape(rendered[0])


def test_expired_plus_exact_retention_keeps_pro_entry_and_get_read_only(pages, monkeypatch):
    plus, _ = verified(pages, 'plus', 'held-time-plus', when=NOW+17)
    pro, _ = verified(pages, 'pro', 'active-time-pro', when=NOW+143, days=30)
    retention.advance(pages, plus['expires_at']+1)
    def forbidden(*args, **kwargs):
        raise AssertionError('Dashboard GET must not reconcile or allocate Seats')
    monkeypatch.setattr(entitlement_store, 'sync_user_entitlements', forbidden)
    monkeypatch.setattr(entitlement_store, 'activate_entitlement', forbidden)
    with store._connect() as conn:
        before = [line for line in conn.iterdump() if not line.startswith('INSERT INTO "user_sessions"')]
    markup = get(pages, '/dashboard')
    with store._connect() as conn:
        # Authentication legitimately updates user_sessions.last_seen_at. Business rows remain read-only.
        assert [line for line in conn.iterdump() if not line.startswith('INSERT INTO "user_sessions"')] == before
    cards = dashboard_cards(markup)
    assert '/chat/enter/' not in cards['plus'] and '/chat/enter/' in cards['pro']
    assert precise(plus['expires_at']+DAY) in text(cards['plus'])
    assert precise(pro['expires_at'])[:16] in text(cards['pro'])
    subpage = get(pages, '/subscriptions')
    assert 'UTC' not in text(subpage)
    assert precise(plus['expires_at']+DAY) in text(subpage)


def test_legacy_missing_payment_and_service_instants_are_not_invented(pages):
    order, _ = verified(pages, 'plus', 'legacy-time', when=NOW+17)
    # Model an already delivered legacy row whose migration cannot prove either instant.
    with store._connect() as conn:
        conn.execute('UPDATE orders SET verified_paid_at=NULL,service_start_at=NULL WHERE order_id=?',
                     (order['order_id'],))
    card = dashboard_cards(get(pages, '/dashboard'))['plus']
    assert not any(re.search(r'付款|支付|本期开始', k) for k in fields(card))
    assert precise(order['created_at']) not in text(card)


def test_subscription_window_oracle_is_independent_of_utc_host(pages):
    order, _ = verified(pages, 'plus', 'utc-window', when=NOW+17)
    assert time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(NOW+17)) != precise(NOW+17)
    markup = get(pages, '/subscriptions')
    assert precise(order['service_start_at'])+' → '+precise(order['expires_at']) in html.unescape(markup)
    assert 'UTC' not in text(markup)


def test_time_metadata_does_not_require_get_to_activate_or_reconcile(pages, monkeypatch):
    plus, plus_ent = verified(pages, 'plus', 'read-only-time-plus', when=NOW+17)
    pro, pro_ent = verified(pages, 'pro', 'read-only-time-pro', when=NOW+143, days=30)
    def forbidden(*args, **kwargs):
        raise AssertionError('Rendering time metadata cannot mutate entitlement delivery')
    monkeypatch.setattr(entitlement_store, 'sync_user_entitlements', forbidden)
    monkeypatch.setattr(entitlement_store, 'activate_entitlement', forbidden)
    before = {tier: retention.seat(ent) for tier, ent in [('plus', plus_ent), ('pro', pro_ent)]}
    cards = dashboard_cards(get(pages, '/dashboard'))
    for tier, ent in [('plus', plus_ent), ('pro', pro_ent)]:
        assert f'/chat/enter/{ent["entitlement_id"]}' in cards[tier]
        assert retention.seat(ent) == before[tier]
    assert store.get_order('read-only-time-plus') == plus
    assert store.get_order('read-only-time-pro') == pro
