"""A smaller newcomer offer preserves time and can open its own check-in window.

Only starting newcomer experience activates that window; unrelated earned gifts
must not silently consume the activity's calendar days.
"""
import time

import pytest

from utils import promotions as promo, referrals, store
from test_memory_fixture_support import benefits_account, prepared_memory_off
from test_referral_acceptance import (
    NOW, DAY, HOUR, FRIEND, pair, user, rewards, available_seconds, supply,
)


@pytest.fixture(autouse=True)
def isolated(db, monkeypatch):
    monkeypatch.setattr(time, 'time', lambda: NOW)


def smaller_offer():
    row = promo.create_campaign('Small newcomer offer', code='SMALL12',
        starts_at=NOW - DAY, ends_at=NOW + 30 * DAY,
        rules={'welcome_hours': 12, 'checkin_enabled': True}, now=NOW)
    promo.set_campaign_status(row['id'], 'active', now=NOW)
    return row


def pending_newcomer():
    pair()
    referrals.verified(FRIEND, now=NOW)
    supply()
    return rewards(FRIEND)[0]['id']


def assert_usable_group(group, now):
    state = promo.state(FRIEND, now=now, campaign_id=group['id'])
    assert state['can_checkin'] is True, 'starting existing newcomer time must unlock group check-in'
    assert available_seconds(FRIEND, now) == 24 * HOUR
    assert not any(r['status'] in ('pending', 'paused') and r['remaining_seconds'] <= 0
                   for r in state['rewards']), 'do not require or offer activation of a zero-hour gift'
    promo.checkin(FRIEND, now=now, campaign_id=group['id'])
    checked = promo.state(FRIEND, now=now, campaign_id=group['id'])
    assert len(checked['signins']) == 1
    assert checked['can_checkin'] is False
    assert available_seconds(FRIEND, now) == 26 * HOUR


def test_claim_smaller_offer_then_start_existing_24h_unlocks_checkin():
    gift_id = pending_newcomer()
    group = smaller_offer()
    promo.redeem(FRIEND, 'SMALL12', now=NOW)
    before = promo.state(FRIEND, now=NOW, campaign_id=group['id'])
    assert before['can_checkin'] is False
    assert available_seconds(FRIEND) == 24 * HOUR
    promo.activate(FRIEND, gift_id, now=NOW)
    assert_usable_group(group, NOW)


def test_claim_smaller_offer_while_24h_is_active_needs_no_zero_hour_activation():
    gift_id = pending_newcomer()
    promo.activate(FRIEND, gift_id, now=NOW)
    group = smaller_offer()
    promo.redeem(FRIEND, 'SMALL12', now=NOW)
    assert_usable_group(group, NOW)


@pytest.mark.parametrize('earned_source', ['referral_inviter', 'checkin'])
def test_only_unrelated_earned_gift_does_not_start_smaller_group_window(earned_source):
    pending_newcomer()
    group = smaller_offer()
    promo.redeem(FRIEND, 'SMALL12', now=NOW)
    if earned_source == 'referral_inviter':
        user('third-friend@example.test', code=referrals.code_for(FRIEND))
        referrals.record_success('third-friend@example.test', 'completed-third-friend', now=NOW)
    else:
        # Earn a Plus check-in gift from a distinct Pro campaign. No Plus
        # newcomer time has been started by these operations.
        store.upsert_account('synthetic-pro-benefits', plan_type='pro', status='healthy')
        prepared_memory_off('synthetic-pro-benefits', now=NOW)
        benefits_account('synthetic-pro-benefits', now=NOW)
        other = promo.create_campaign('Separate Pro offer', code='OTHERPRO',
            starts_at=NOW - DAY, ends_at=NOW + 30 * DAY, eligibility_group='independent-pro',
            rules={'welcome_tier': 'pro', 'welcome_hours': 1}, now=NOW)
        promo.set_campaign_status(other['id'], 'active', now=NOW)
        promo.redeem(FRIEND, 'OTHERPRO', now=NOW)
        pro_gift = next(r for r in rewards(FRIEND) if r['tier'] == 'pro')
        promo.activate(FRIEND, pro_gift['id'], now=NOW)
        promo.checkin(FRIEND, now=NOW, campaign_id=other['id'])
    earned = next(r for r in rewards(FRIEND) if r['kind'] == earned_source)
    promo.activate(FRIEND, earned['id'], now=NOW)
    assert next(r for r in rewards(FRIEND) if r['id'] == earned['id'])['status'] == 'active'
    state = promo.state(FRIEND, now=NOW, campaign_id=group['id'])
    assert state['can_checkin'] is False
    assert state['claim']['started_at'] is None
    with pytest.raises(promo.PromotionError):
        promo.checkin(FRIEND, now=NOW, campaign_id=group['id'])
