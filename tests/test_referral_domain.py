"""Producer evidence, source compatibility and admin boundaries for referrals."""
import pytest
from utils import referrals as r, promotions as p, store, trial_window
from test_referral_acceptance import user, OWNER, FRIEND, NOW, HOUR, campaign, available_seconds


@pytest.fixture(autouse=True)
def isolated(db, monkeypatch):
    monkeypatch.setattr('time.time', lambda: NOW)


def test_inviter_reward_does_not_disable_own_one_hour_trial():
    user(OWNER)
    user(FRIEND, code=r.code_for(OWNER))
    r.record_success(FRIEND, 'completed', NOW)
    auth = store.get_user_auth(OWNER)
    assert trial_window.start(OWNER, auth['seed'], now=NOW)
    assert store.reserve_trial('ordinary', OWNER, auth['seed'], 1)
    state = p.state(OWNER, now=NOW)
    assert not state['campaigns'] and not state['can_checkin']
    assert not state['first_purchase']['eligible']
    assert p.list_campaigns() == []


def test_trial_consumption_is_deducted_but_inviter_rewards_are_not():
    user(OWNER)
    auth = store.get_user_auth(OWNER)
    assert trial_window.start(OWNER, auth['seed'], now=NOW)
    user(FRIEND, code=r.code_for(OWNER))
    r.record_success(FRIEND, 'completed', NOW)
    campaign()
    result = p.redeem(OWNER, 'GROUP7', now=NOW + 1800)
    assert result['newcomer_remaining_seconds'] == 168 * HOUR - 1800
    assert available_seconds(OWNER, NOW + 1800) == 174 * HOUR - 1800


def test_larger_campaign_is_not_reduced_by_later_email_verification():
    user(OWNER)
    user(FRIEND, status='unverified', code=r.code_for(OWNER))
    store.upsert_user_auth(FRIEND, status='active')
    campaign()
    p.redeem(FRIEND, 'GROUP7', now=NOW)
    r.verified(FRIEND, NOW)
    assert available_seconds(FRIEND) == 168 * HOUR


def test_admin_retry_requires_persisted_success_and_recovers_disabled_inviter():
    user(OWNER)
    user(FRIEND, code=r.code_for(OWNER))
    rid = r.state(OWNER)['records'][0]['id']
    with pytest.raises(ValueError, match='证据'):
        r.retry(rid, 'admin', 'test', NOW)
    store.upsert_user_auth(OWNER, status='disabled')
    assert not r.record_success(FRIEND, 'completed', NOW)
    assert r.admin_state(status='retryable')['records'][0]['invitee_email'] == FRIEND
    store.upsert_user_auth(OWNER, status='active')
    assert r.retry(rid, 'admin', 'restored', NOW)
    assert not r.retry(rid, 'admin', 'again', NOW)
    assert available_seconds(OWNER) == 6 * HOUR
    assert r.admin_state()['audit'][0]['reason'] == 'again'


def test_reward_limit_and_disable_affect_only_future_registration_rules():
    user(OWNER)
    r.configure({'max_rewards_per_user': 1}, 'admin', NOW)
    code = r.code_for(OWNER)
    user(FRIEND, code=code)
    user('another@example.test', code=code)
    r.configure({'enabled': False}, 'admin', NOW)
    r.record_success(FRIEND, 'completed1', NOW)
    r.record_success('another@example.test', 'completed2', NOW)
    user('disabled-feature@example.test', code=code)
    assert not r.state('disabled-feature@example.test')['inviter']
    assert available_seconds(OWNER) == 6 * HOUR
    assert r.state(OWNER)['stats']['qualified'] == 2


@pytest.mark.parametrize('values', [{'enabled': 'true'}, {'tier': 'free'}, {'invitee_hours': 0},
                                  {'activation_days': -1}, {'max_rewards_per_user': True}, {'version': 8}])
def test_invalid_settings_do_not_change_rules(values):
    with pytest.raises(ValueError):
        r.configure(values, 'admin')
    assert r.settings() == r.DEFAULTS


def test_state_recovers_verification_after_email_activation():
    user(OWNER)
    user(FRIEND, status='unverified', code=r.code_for(OWNER))
    store.upsert_user_auth(FRIEND, status='active')
    r.state(FRIEND)
    r.state(FRIEND)
    assert available_seconds(FRIEND) == 24 * HOUR


@pytest.mark.parametrize('mode,expected', [('complete','success'), ('disconnect','cancelled'),
    ('send_error','cancelled'), ('body_error','failed'), ('error_frame','failed'),
    ('incomplete','failed'), ('research_handoff','processing'), ('research_complete','success'),
    ('pre_response_error','failed'), ('pre_response_runtime','failed')])
def test_real_asgi_generation_qualifies_only_complete_reply(mode, expected):
    from gateway import chat_access
    from utils import entitlement_store
    from test_generation_usage import EMAIL, test_paid_generation_has_one_durable_outcome_after_transport_exit
    user(OWNER)
    store.create_user_with_trial(EMAIL, password_hash='synthetic', seed='paid-generation-seed',
        status='active', trial_tier='plus', trial_total=3, referral_code=r.code_for(OWNER))
    store.create_order('paid-generation-order', EMAIL, 'plus-shared-1m', '39')
    assert store.activate_order('paid-generation-order', 2_000_000_000)
    eid = entitlement_store.sync_user_entitlements(EMAIL)['entitlements'][0]['entitlement_id']
    access = chat_access.ChatAccess(store.get_user_auth(EMAIL)['user_id'], eid, 'plus', 'synthetic-account', 1)
    test_paid_generation_has_one_durable_outcome_after_transport_exit(access, mode, expected)
    assert available_seconds(OWNER) == (6 * HOUR if expected == 'success' else 0)


def test_upgrading_active_newcomer_keeps_other_earned_queue_without_time_holes():
    from test_referral_acceptance import supply, rewards
    user(OWNER)
    user(FRIEND, code=r.code_for(OWNER))
    # The invited user earns six hours by inviting one more friend.
    user('third@example.test', code=r.code_for(FRIEND))
    r.record_success('third@example.test', 'third-complete', NOW)
    supply()
    for gift in rewards(FRIEND):
        p.activate(FRIEND, gift['id'], now=NOW)
    campaign()
    p.redeem(FRIEND, 'GROUP7', now=NOW + 2 * HOUR)
    rows = rewards(FRIEND, NOW + 2 * HOUR)
    inviter_gift = next(row for row in rows if row['kind'] == 'referral_inviter')
    assert inviter_gift['started_at'] == NOW + 2 * HOUR
    assert inviter_gift['expires_at'] == NOW + 8 * HOUR
    assert available_seconds(FRIEND, NOW + 2 * HOUR) == 172 * HOUR
    with store._connect() as conn:
        assert not trial_window.available(trial_window.get(conn, FRIEND, 'seed-' + FRIEND), NOW + 2 * HOUR, pending=True)


def test_cannot_activate_superseded_reward_again():
    from test_referral_acceptance import rewards
    user(OWNER)
    user(FRIEND, code=r.code_for(OWNER))
    old_id = rewards(FRIEND)[0]['id']
    campaign()
    p.redeem(FRIEND, 'GROUP7', now=NOW)
    with pytest.raises(p.PromotionError, match='合并'):
        p.activate(FRIEND, old_id, now=NOW)


def test_smaller_campaign_after_spent_newcomer_starts_today_without_restart():
    from test_referral_acceptance import supply, rewards
    user(OWNER)
    user(FRIEND, code=r.code_for(OWNER))
    supply()
    gift = rewards(FRIEND)[0]
    p.activate(FRIEND, gift['id'], now=NOW)
    later = NOW + 3 * 86400
    group = p.create_campaign('Later smaller', code='LATER', starts_at=NOW, ends_at=later + 86400,
                              rules={'welcome_hours':12}, now=NOW)
    p.set_campaign_status(group['id'], 'active')
    p.redeem(FRIEND, 'LATER', now=later)
    state = p.state(FRIEND, now=later, campaign_id=group['id'])
    assert state['can_checkin']
    assert state['claim']['started_at'] == later
    assert state['claim']['checkin_deadline'] == later + 14 * 86400
    assert available_seconds(FRIEND, later) == 0
    assert all(row['status'] != 'pending' for row in state['rewards'])
    p.state(FRIEND, now=later + 100, campaign_id=group['id'])
    after = p.state(FRIEND, now=later + 100, campaign_id=group['id'])
    assert after['claim']['started_at'] == later
    original = next(row for row in after['rewards'] if row['id'] == gift['id'])
    assert original['expires_at'] == NOW + 24 * HOUR


def test_smaller_campaign_without_supply_has_no_start_or_zero_hour_action():
    user(OWNER)
    user(FRIEND, code=r.code_for(OWNER))
    group = p.create_campaign('Small', code='SMALL', starts_at=NOW-1, ends_at=NOW+86400,
                              rules={'welcome_hours':12}, now=NOW)
    p.set_campaign_status(group['id'], 'active')
    state = p.redeem(FRIEND, 'SMALL', now=NOW)
    gift = next(row for row in state['rewards'] if row['kind']=='referral_invitee')
    with pytest.raises(p.PromotionError, match='暂时不可用'):
        p.activate(FRIEND, gift['id'], now=NOW)
    state = p.state(FRIEND, now=NOW, campaign_id=group['id'])
    assert state['claim']['started_at'] is None and not state['can_checkin']
    assert not any(row['seconds']==0 and row['status'] in ('pending','paused') for row in state['rewards'])


def test_smaller_campaign_clock_waits_for_paid_end_and_keeps_activation_grace():
    from test_referral_acceptance import supply, rewards
    user(OWNER)
    user(FRIEND, code=r.code_for(OWNER))
    supply()
    p.activate(FRIEND, rewards(FRIEND)[0]['id'], now=NOW)
    store.create_order('paid-later', FRIEND, 'plus-shared-1m', '0', payment_provider='admin')
    assert store.settle_order('paid-later', now=NOW)
    paid_end = store.get_order('paid-later')['expires_at']
    group = p.create_campaign('Small', code='SMALL', starts_at=NOW-1, ends_at=NOW+86400,
                              rules={'welcome_hours':12}, now=NOW)
    p.set_campaign_status(group['id'], 'active')
    state = p.redeem(FRIEND, 'SMALL', now=NOW)
    assert not state['can_checkin'] and state['claim']['started_at'] is None
    assert state['claim']['activation_deadline'] >= paid_end + 7 * 86400
    state = p.state(FRIEND, now=paid_end, campaign_id=group['id'])
    assert state['can_checkin']
    assert state['claim']['started_at'] == paid_end
    assert state['claim']['checkin_deadline'] == paid_end + 14 * 86400
