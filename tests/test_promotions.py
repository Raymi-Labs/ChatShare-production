"""PROMO-01/03–06: independent acceptance at the public domain/payment seams."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Barrier
import time

import pytest

from test_memory_fixture_support import prepared_memory_off, benefits_account
from utils import configs, entitlements, payment, plans, promotions as promo, store

DAY = 86400
HOUR = 3600
NOW = int(datetime(2026, 9, 23, 15, 59, tzinfo=timezone.utc).timestamp())
EMAIL = 'promo@example.test'


def user(email=EMAIL, status='active'):
    store.create_user_with_trial(email, password_hash='synthetic', seed='seed-' + email,
                                 status=status, trial_tier='plus', trial_total=0, trial_seconds=HOUR)
    return email


@pytest.fixture(autouse=True)
def isolated(db, monkeypatch):
    monkeypatch.setattr(time, 'time', lambda: NOW)
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 3)
    user()


def campaign(code='QQ-GROUP', **kwargs):
    row = promo.create_campaign('群友体验', code=code, starts_at=NOW - DAY,
                                ends_at=kwargs.pop('ends_at', NOW + 60 * DAY), now=NOW, **kwargs)
    promo.set_campaign_status(row['id'], 'active', now=NOW)
    return row


def supply(now=NOW):
    for tier in ('plus', 'pro'):
        store.upsert_account('synthetic-' + tier, plan_type=tier, status='healthy')
        prepared_memory_off('synthetic-' + tier, now=now)
        benefits_account('synthetic-' + tier, now=now)


def enrolled(*, activate=False):
    campaign()
    state = promo.redeem(EMAIL, 'QQ-GROUP', now=NOW)
    if activate:
        supply()
        promo.activate(EMAIL, state['rewards'][0]['id'], now=NOW)
    return promo.state(EMAIL, now=NOW)


def retry(fn, *args, **kwargs):
    """Duplicate delivery may be an explicit business error or an idempotent reply."""
    try:
        return fn(*args, **kwargs)
    except promo.PromotionError as exc:
        assert exc.code and str(exc)
        return None


def concurrent(fn, values):
    barrier = Barrier(len(values))
    def call(value):
        barrier.wait(timeout=5)
        return retry(fn, value)
    with ThreadPoolExecutor(max_workers=len(values)) as pool:
        return list(pool.map(call, values))


def purchase(oid, *, email=EMAIL, days=30, density='shared', tier='plus', paid_at=NOW):
    pid = f'promo-test-{tier}-{density}-{days}'
    plans.save_plan(pid, tier=tier, density=density, seat_count=1 if density == 'solo' else 3,
                    duration_days=days, amount_minor=1000)
    store.create_order(oid, email, pid, '10.00', payment_provider='epay', currency='CNY')
    receipt = payment.VerifiedPaymentReceipt(order_id=oid, provider='epay', transaction_id='txn-' + oid,
        amount_minor=1000, currency='CNY', paid_at=paid_at, time_source='provider_callback')
    assert store.settle_verified_payment(receipt, now=paid_at)
    return receipt


def test_shared_code_accepts_many_users_but_one_account_cannot_stack_codes():
    campaign()
    campaign('ANOTHER-CODE')
    other = user('other@example.test')
    for email in (EMAIL, other):
        assert promo.redeem(email, 'QQ-GROUP', now=NOW)['participating']
    before = promo.state(EMAIL, now=NOW)
    retry(promo.redeem, EMAIL, 'QQ-GROUP', now=NOW)
    retry(promo.redeem, EMAIL, 'ANOTHER-CODE', now=NOW)
    after = promo.state(EMAIL, now=NOW)
    assert after['claim'] == before['claim']
    assert after['rewards'] == before['rewards']
    assert len(after['rewards']) == 1
    assert after['rewards'][0]['seconds'] == 168 * HOUR


def test_concurrent_redeem_does_not_duplicate_the_gift():
    campaign()
    concurrent(lambda _: promo.redeem(EMAIL, 'QQ-GROUP', now=NOW), range(6))
    assert len(promo.state(EMAIL, now=NOW)['rewards']) == 1


def test_last_campaign_slot_is_atomic_between_different_users():
    campaign(max_claims=1)
    emails = [EMAIL, user('racer@example.test')]
    concurrent(lambda email: promo.redeem(email, 'QQ-GROUP', now=NOW), emails)
    assert sum(promo.state(email, now=NOW)['participating'] for email in emails) == 1


@pytest.mark.parametrize('case', ['unknown', 'paused', 'expired', 'future'])
def test_unavailable_codes_have_explicit_failure_and_no_reward(case):
    row = campaign()
    stamp = NOW
    if case == 'paused':
        promo.set_campaign_status(row['id'], 'paused', now=NOW)
    elif case == 'expired':
        stamp = NOW + 60 * DAY
    elif case == 'future':
        stamp = NOW - 2 * DAY
    with pytest.raises(promo.PromotionError):
        promo.redeem(EMAIL, 'WRONG' if case == 'unknown' else 'QQ-GROUP', now=stamp)
    state = promo.state(EMAIL, now=NOW)
    assert not state['participating'] and not state['rewards']


@pytest.mark.parametrize('refunded', [False, True])
def test_real_payment_history_excludes_a_user_even_after_refund(refunded):
    supply()
    purchase('history')
    if refunded:
        assert store.claim_order_refund('history')
        assert store.resolve_order_refund('history', refunded=True)
    campaign()
    with pytest.raises(promo.PromotionError):
        promo.redeem(EMAIL, 'QQ-GROUP', now=NOW + 1)
    assert not promo.state(EMAIL, now=NOW + 1)['participating']


def test_free_admin_gift_does_not_count_as_payment_or_get_shortened():
    store.create_order('gift', EMAIL, 'plus-shared-1m', '0', payment_provider='admin')
    assert store.settle_order('gift', now=NOW)
    expiry = store.get_order('gift')['expires_at']
    state = enrolled()
    supply()
    retry(promo.activate, EMAIL, state['rewards'][0]['id'], now=NOW)
    assert store.get_order('gift')['expires_at'] == expiry
    reward = promo.state(EMAIL, now=NOW)['rewards'][0]
    assert not reward['started_at'], 'same-tier gift must not burn during existing paid/admin time'


def test_failed_allocation_keeps_gift_and_success_starts_exactly_168_hours():
    state = enrolled()
    rid = state['rewards'][0]['id']
    retry(promo.activate, EMAIL, rid, now=NOW)
    failed = promo.state(EMAIL, now=NOW)
    assert not failed['claim']['started_at']
    assert not failed['rewards'][0]['started_at']
    assert failed['rewards'][0]['seconds'] == 168 * HOUR
    supply(now=NOW + HOUR)
    promo.activate(EMAIL, rid, now=NOW + HOUR)
    active = promo.state(EMAIL, now=NOW + HOUR)
    reward = active['rewards'][0]
    assert reward['started_at'] == NOW + HOUR
    assert reward['expires_at'] == NOW + HOUR + 168 * HOUR
    retry(promo.activate, EMAIL, rid, now=NOW + 2 * HOUR)
    assert promo.state(EMAIL, now=NOW + 2 * HOUR)['rewards'][0]['expires_at'] == reward['expires_at']
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 0


def test_active_promotion_state_exposes_owned_entry_projection_without_seat_rows():
    state = enrolled(activate=True)
    assert state['entries']
    for entry in state['entries']:
        assert entry['tier'] in ('plus', 'pro')
        assert entry['entry_url']
        assert entry['expires_at'] > NOW
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0] == 0


def test_paused_campaign_keeps_existing_owner_state_but_rejects_new_claims():
    row = campaign()
    promo.redeem(EMAIL, 'QQ-GROUP', now=NOW)
    promo.set_campaign_status(row['id'], 'paused', now=NOW)
    assert promo.state(EMAIL, now=NOW)['participating']
    newcomer = user('paused-new@example.test')
    with pytest.raises(promo.PromotionError):
        promo.redeem(newcomer, 'QQ-GROUP', now=NOW)


def test_expired_owned_activity_is_visible_but_no_longer_live():
    row = campaign(ends_at=NOW + 1)
    promo.redeem(EMAIL, 'QQ-GROUP', now=NOW)
    later = NOW + 2
    state = promo.state(EMAIL, now=later)
    assert state['claim']
    assert not state['can_checkin']
    with pytest.raises(promo.PromotionError):
        promo.checkin(EMAIL, now=later)


def test_unverified_user_cannot_activate_and_another_user_cannot_take_reward():
    state = enrolled()
    supply()
    other = user('unverified@example.test', status='unverified')
    with pytest.raises(promo.PromotionError):
        promo.activate(other, state['rewards'][0]['id'], now=NOW)
    store.upsert_user_auth(EMAIL, status='unverified')
    with pytest.raises(promo.PromotionError):
        promo.activate(EMAIL, state['rewards'][0]['id'], now=NOW)
    assert not promo.state(EMAIL, now=NOW)['rewards'][0]['started_at']


def test_initial_gift_must_start_before_its_seven_day_deadline():
    state = enrolled()
    supply(now=NOW + 7 * DAY)
    assert state['claim']['activation_deadline'] == NOW + 7 * DAY
    with pytest.raises(promo.PromotionError):
        promo.activate(EMAIL, state['rewards'][0]['id'], now=NOW + 7 * DAY)


def test_beijing_midnight_opens_a_new_day_and_duplicate_clicks_do_not_award():
    enrolled(activate=True)
    promo.checkin(EMAIL, now=NOW)  # Beijing 23:59, still September 23.
    concurrent(lambda _: promo.checkin(EMAIL, now=NOW + 1), range(6))
    assert len(promo.state(EMAIL, now=NOW + 1)['signins']) == 1
    promo.checkin(EMAIL, now=NOW + 60)
    state = promo.state(EMAIL, now=NOW + 60)
    assert [s['date'] for s in state['signins']] == ['2026-09-23', '2026-09-24']
    assert sum(r['seconds'] for r in state['rewards'] if r['tier'] == 'plus') == 172 * HOUR


def test_seven_nonconsecutive_signins_award_exact_hours_and_never_restart():
    enrolled(activate=True)
    for day in (0, 1, 3, 5, 7, 10, 13):
        promo.checkin(EMAIL, now=NOW + day * DAY)
    state = promo.state(EMAIL, now=NOW + 13 * DAY)
    assert len(state['signins']) == 7
    assert not state['can_checkin']
    assert sum(r['seconds'] for r in state['rewards'] if r['tier'] == 'plus') == (168 + 14) * HOUR
    assert sorted(r['seconds'] for r in state['rewards'] if r['tier'] == 'pro') == [6 * HOUR, 24 * HOUR]
    # Expiry is a time-dependent projection; immutable award facts must stay fixed.
    def awards(value):
        return [(r['id'], r['tier'], r['seconds'], r['activate_before']) for r in value['rewards']]
    before = awards(state)
    retry(promo.checkin, EMAIL, now=NOW + 14 * DAY)
    assert awards(promo.state(EMAIL, now=NOW + 14 * DAY)) == before


def test_signin_requires_activation_and_closes_at_exact_fourteen_day_boundary():
    state = enrolled()
    with pytest.raises(promo.PromotionError):
        promo.checkin(EMAIL, now=NOW)
    supply()
    promo.activate(EMAIL, state['rewards'][0]['id'], now=NOW)
    promo.checkin(EMAIL, now=NOW + 14 * DAY - 1)
    with pytest.raises(promo.PromotionError):
        promo.checkin(EMAIL, now=NOW + 14 * DAY)
    assert len(promo.state(EMAIL, now=NOW + 14 * DAY)['signins']) == 1


def test_new_pro_reward_does_not_refresh_old_reward_deadline():
    enrolled(activate=True)
    for day in (0, 1, 2):
        promo.checkin(EMAIL, now=NOW + day * DAY)
    old = next(r for r in promo.state(EMAIL, now=NOW + 2 * DAY)['rewards'] if r['tier'] == 'pro')
    assert old['activate_before'] == NOW + 9 * DAY
    for day in (3, 4, 5, 10):
        promo.checkin(EMAIL, now=NOW + day * DAY)
    state = promo.state(EMAIL, now=NOW + 10 * DAY)
    assert next(r for r in state['rewards'] if r['id'] == old['id'])['activate_before'] == old['activate_before']
    supply(now=NOW + 10 * DAY)
    with pytest.raises(promo.PromotionError):
        promo.activate(EMAIL, old['id'], now=NOW + 10 * DAY)


@pytest.mark.parametrize('days,bonus', [(30, 3), (90, 9)])
@pytest.mark.parametrize('tier', ['plus', 'pro'])
def test_real_first_purchase_gets_bonus_once_and_preserves_sales_snapshot(days, bonus, tier):
    enrolled()
    supply()
    receipt = purchase('first', days=days, tier=tier)
    order = store.get_order('first')
    assert order['expires_at'] - order['service_start_at'] == (days + bonus) * DAY
    assert plans.order_detail(order)['days'] == days
    for _ in range(3):
        store.settle_verified_payment(receipt, now=NOW + 1)
    assert store.get_order('first')['expires_at'] == order['expires_at']
    purchase('second', days=days, tier=tier, paid_at=NOW + 1)
    second = store.get_order('second')
    assert second['expires_at'] - second['service_start_at'] == days * DAY


@pytest.mark.parametrize('days,density,offset', [(7, 'shared', 0), (30, 'solo', 0), (30, 'shared', 30 * DAY)])
def test_ineligible_first_purchase_has_no_bonus(days, density, offset):
    enrolled()
    supply(now=NOW + offset)
    purchase('excluded', days=days, density=density, paid_at=NOW + offset)
    order = store.get_order('excluded')
    assert order['expires_at'] - order['service_start_at'] == days * DAY


def test_refund_removes_bonus_access_and_does_not_restore_first_purchase_eligibility():
    enrolled()
    supply()
    purchase('refunded')
    assert store.claim_order_refund('refunded')
    assert store.resolve_order_refund('refunded', refunded=True)
    assert entitlements.active_orders(EMAIL, NOW + 1) == []
    purchase('after-refund', paid_at=NOW + 1)
    order = store.get_order('after-refund')
    assert order['expires_at'] - order['service_start_at'] == 30 * DAY
