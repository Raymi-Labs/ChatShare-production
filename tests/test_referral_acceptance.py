"""Independent REF-20260924 domain acceptance; synthetic users and isolated SQLite.

The transport must independently prove that only completed replies invoke
record_success; invoking that public domain seam here does not prove streaming.
"""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import json
import time

import pytest

from utils import promotions as promo, store
from test_memory_fixture_support import benefits_account, prepared_memory_off

HOUR = 3600
DAY = 24 * HOUR
NOW = 1790208000
OWNER = 'owner-private@example.test'
FRIEND = 'friend-private@example.test'


@pytest.fixture(autouse=True)
def isolated(db, monkeypatch):
    monkeypatch.setattr(time, 'time', lambda: NOW)


def refs():
    # Deliberately import inside tests: a missing implementation yields individual
    # RED cases instead of preventing all acceptance-test collection.
    from utils import referrals
    return referrals


def user(email, *, status='active', code=None):
    kwargs = dict(password_hash='synthetic', seed='seed-' + email, status=status,
                  trial_tier='plus', trial_total=0, trial_seconds=HOUR)
    if code is not None:
        kwargs['referral_code'] = code
    store.create_user_with_trial(email, **kwargs)
    return email


def pair(*, status='active'):
    user(OWNER)
    code = refs().code_for(OWNER)
    user(FRIEND, status=status, code=code)
    return refs()


def rewards(email, now=NOW):
    return promo.state(email, now=now)['rewards']


def available_seconds(email, now=NOW):
    total = 0
    for reward in rewards(email, now):
        if reward['status'] == 'active':
            total += max(0, reward['expires_at'] - max(now, reward['started_at']))
        elif reward['status'] in ('pending', 'paused'):
            total += reward['remaining_seconds']
    return total


def supply(now=NOW):
    store.upsert_account('synthetic-benefits', plan_type='plus', status='healthy')
    prepared_memory_off('synthetic-benefits', now=now)
    benefits_account('synthetic-benefits', now=now)


def campaign():
    row = promo.create_campaign('Existing group offer', code='GROUP7',
                                starts_at=NOW - DAY, ends_at=NOW + 30 * DAY, now=NOW)
    promo.set_campaign_status(row['id'], 'active', now=NOW)
    return row


def test_personal_codes_are_unique_stable_and_preview_is_private():
    r = refs()
    codes = []
    for n in range(12):
        email = user(f'private-{n}@example.test')
        code = r.code_for(email)
        assert code and r.code_for(email) == code
        assert r.preview(code)['valid'] is True
        assert email not in json.dumps(r.preview(code))
        codes.append(code)
    assert len(set(codes)) == len(codes)


def test_invalid_referral_never_prevents_registration_or_creates_relationship():
    r = refs()
    user(FRIEND, code='DOES-NOT-EXIST')
    assert store.get_user_auth(FRIEND)['status'] == 'active'
    r.verified(FRIEND, now=NOW)
    assert not r.state(FRIEND, now=NOW)['inviter']
    assert not rewards(FRIEND)
    assert store.get_trial_grant(FRIEND)


def test_registration_relationship_cannot_be_rebound_by_duplicate_registration():
    r = pair()
    second = user('second-owner@example.test')
    code = r.code_for(second)
    initial = r.state(FRIEND, now=NOW)['inviter']
    assert initial
    with pytest.raises(store.StoreError):
        user(FRIEND, code=code)
    assert r.state(FRIEND, now=NOW)['inviter'] == initial
    assert r.state(OWNER, now=NOW)['stats']['invited'] == 1
    assert r.state(second, now=NOW)['stats']['invited'] == 0


def test_unverified_user_gets_no_reward_then_verification_grants_once():
    r = pair(status='unverified')
    try:
        r.verified(FRIEND, now=NOW)
    except ValueError:
        pass  # Rejecting this invalid transition and ignoring it are both safe.
    assert not rewards(FRIEND)
    assert not rewards(OWNER)
    store.upsert_user_auth(FRIEND, status='active')
    r.verified(FRIEND, now=NOW)
    r.verified(FRIEND, now=NOW + 1)
    gift = rewards(FRIEND)
    assert len(gift) == 1
    assert gift[0]['tier'] == 'plus'
    assert gift[0]['seconds'] == 24 * HOUR
    assert gift[0]['remaining_seconds'] == 24 * HOUR
    assert not gift[0]['started_at']
    assert not rewards(OWNER)
    assert not promo.state(FRIEND, now=NOW)['can_checkin']


def test_success_evidence_is_atomic_across_replays_and_distinct_event_ids():
    r = pair()
    r.verified(FRIEND, now=NOW)
    assert r.state(OWNER, now=NOW)['stats']['qualified'] == 0
    barrier = Barrier(6)
    def notify(index):
        barrier.wait(timeout=5)
        r.record_success(FRIEND, 'completed-' + str(index % 2), now=NOW + 1)
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(notify, range(6)))
    assert len(rewards(OWNER, NOW + 1)) == 1
    assert available_seconds(OWNER, NOW + 1) == 6 * HOUR
    assert r.state(OWNER, now=NOW + 1)['stats']['qualified'] == 1
    r.record_success(FRIEND, 'later-complete', now=NOW + HOUR)
    assert len(rewards(OWNER, NOW + HOUR)) == 1
    assert available_seconds(OWNER, NOW + HOUR) == 6 * HOUR


def test_rules_are_snapshotted_for_existing_relationships():
    r = pair(status='unverified')
    r.configure({'invitee_hours': 48, 'inviter_hours': 12}, actor='test-admin', now=NOW + 1)
    store.upsert_user_auth(FRIEND, status='active')
    r.verified(FRIEND, now=NOW + 2)
    r.record_success(FRIEND, 'old-relationship-completion', now=NOW + 3)
    assert available_seconds(FRIEND, NOW + 3) == 24 * HOUR
    assert available_seconds(OWNER, NOW + 3) == 6 * HOUR
    newcomer = user('new-rules@example.test', code=r.code_for(OWNER))
    r.verified(newcomer, now=NOW + 4)
    r.record_success(newcomer, 'new-relationship-completion', now=NOW + 5)
    assert available_seconds(newcomer, NOW + 5) == 48 * HOUR
    assert available_seconds(OWNER, NOW + 5) == 18 * HOUR


def test_user_state_does_not_disclose_other_users_or_credentials():
    r = pair()
    r.verified(FRIEND, now=NOW)
    outsider = user('outsider-private@example.test')
    payload = json.dumps(r.state(OWNER, now=NOW))
    assert FRIEND not in payload
    assert 'seed-' not in payload
    assert 'synthetic' not in payload
    assert len(r.state(OWNER, now=NOW)['records']) == 1
    assert r.state(outsider, now=NOW)['records'] == []
    assert r.state(outsider, now=NOW)['stats']['invited'] == 0


@pytest.mark.parametrize('used_hours', [0, 2])
def test_group_upgrade_preserves_invitation_and_grants_only_total_newcomer_time(used_hours):
    r = pair()
    r.verified(FRIEND, now=NOW)
    supply()
    if used_hours:
        promo.activate(FRIEND, rewards(FRIEND)[0]['id'], now=NOW)
    group = campaign()
    later = NOW + used_hours * HOUR
    prepared_memory_off('synthetic-benefits', now=later)
    promo.redeem(FRIEND, 'GROUP7', now=later)
    assert available_seconds(FRIEND, later) == (168 - used_hours) * HOUR
    assert r.state(FRIEND, now=later)['inviter']
    for reward in rewards(FRIEND, later):
        if reward['status'] in ('pending', 'paused'):
            promo.activate(FRIEND, reward['id'], now=later)
    state = promo.state(FRIEND, now=later, campaign_id=group['id'])
    assert state['can_checkin'] is True
    promo.checkin(FRIEND, now=later, campaign_id=group['id'])
    assert available_seconds(FRIEND, later) == (170 - used_hours) * HOUR
    r.record_success(FRIEND, 'post-group-success', now=later)
    assert available_seconds(OWNER, later) == 6 * HOUR


def test_unavailable_pool_does_not_start_reward_or_take_formal_seats():
    r = pair()
    r.verified(FRIEND, now=NOW)
    gift = rewards(FRIEND)[0]
    with pytest.raises(promo.PromotionError):
        promo.activate(FRIEND, gift['id'], now=NOW)
    assert available_seconds(FRIEND) == 24 * HOUR
    assert not rewards(FRIEND)[0]['started_at']
    supply(now=NOW + HOUR)
    promo.activate(FRIEND, gift['id'], now=NOW + HOUR)
    active = rewards(FRIEND, NOW + HOUR)[0]
    assert active['expires_at'] == NOW + 25 * HOUR
    with store._connect() as conn:
        assert conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0] == 0
        assert conn.execute('SELECT COUNT(*) FROM orders').fetchone()[0] == 0


def test_same_tier_existing_paid_or_admin_entitlement_preserves_reward():
    r = pair()
    r.verified(FRIEND, now=NOW)
    store.create_order('existing-admin-grant', FRIEND, 'plus-shared-1m', '0', payment_provider='admin')
    assert store.settle_order('existing-admin-grant', now=NOW)
    expiry = store.get_order('existing-admin-grant')['expires_at']
    supply()
    promo.activate(FRIEND, rewards(FRIEND)[0]['id'], now=NOW)
    pending = rewards(FRIEND)[0]
    assert pending['blocked_by_paid'] is True
    assert not pending['started_at']
    assert pending['remaining_seconds'] == 24 * HOUR
    assert store.get_order('existing-admin-grant')['expires_at'] == expiry
