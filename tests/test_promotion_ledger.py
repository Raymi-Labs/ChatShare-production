"""Focused welfare partition and money/reward overlap regression checks."""
import sqlite3

import pytest

from test_promotions import DAY, HOUR, NOW, EMAIL, user, campaign, purchase
from test_memory_fixture_support import prepared_memory_off
from utils import promotions as promo, promotion_pool as pool, store, trial_window


def fleet(token, tier='plus', benefits=True):
    store.upsert_account(token, plan_type=tier, status='healthy')
    prepared_memory_off(token, now=NOW)
    aid = store.get_account(token)['account_id']
    if benefits:
        pool.set_purpose(aid, 'benefits', now=NOW)
    return aid


def setup(db):
    user()
    campaign()
    return promo.redeem(EMAIL, 'QQ-GROUP', now=NOW)['rewards'][0]['id']


def test_no_fallback_to_paid_and_more_than_five_users(db):
    rid = setup(db)
    paid = fleet('paid', benefits=False)
    with pytest.raises(promo.PromotionError):
        promo.activate(EMAIL, rid, now=NOW)
    benefits = fleet('benefits')
    promo.activate(EMAIL, rid, now=NOW)
    for i in range(7):
        email = user(f'user{i}@example.test')
        gift = promo.redeem(email, 'QQ-GROUP', now=NOW)['rewards'][0]['id']
        promo.activate(email, gift, now=NOW)
    with store._connect() as conn:
        assert pool.active_users(conn, benefits, NOW) == 8
        assert pool.active_users(conn, paid, NOW) == 0
        assert trial_window.candidates(conn, 'plus', NOW) == [(benefits, 'benefits')]
        assert conn.execute('SELECT COUNT(*) FROM entitlement_seats').fetchone()[0] == 0
    with pytest.raises(promo.PromotionError):
        pool.set_purpose(benefits, 'paid', now=NOW)
    fleet('second')
    new = user('new@example.test')
    gift = promo.redeem(new, 'QQ-GROUP', now=NOW)['rewards'][0]['id']
    promo.activate(new, gift, now=NOW)
    with store._connect() as conn:
        assert pool.active_users(conn, benefits, NOW) == 8


def test_purchase_pauses_without_polling_and_explicit_resume_keeps_remaining(db):
    rid = setup(db)
    fleet('welfare')
    promo.activate(EMAIL, rid, now=NOW)
    promo.checkin(EMAIL, now=NOW)
    purchase('paid', paid_at=NOW + HOUR)
    with store._connect() as conn:
        rows = conn.execute('SELECT status,remaining_seconds FROM promotion_rewards').fetchall()
        assert sorted(rows) == [('paused', 2 * HOUR), ('paused', 167 * HOUR)]
    paid_end = store.get_order('paid')['expires_at']
    reward = promo.state(EMAIL, now=paid_end)['rewards'][0]
    assert reward['activate_before'] == paid_end + 7 * DAY
    prepared_memory_off('welfare', now=paid_end)
    resumed = promo.activate(EMAIL, rid, now=paid_end)
    assert resumed['rewards'][0]['expires_at'] == paid_end + 167 * HOUR
    assert promo.state(EMAIL, now=paid_end + 1)['entries']


def test_duplicate_identity_cannot_cross_pools(db):
    user()
    for token in ('credential-a', 'credential-b'):
        store.upsert_account(token, plan_type='plus', status='healthy', real_email='same@example.test')
        prepared_memory_off(token, now=NOW)
    aid = store.get_account('credential-a')['account_id']
    pool.set_purpose(aid, 'benefits', now=NOW)
    with store._connect() as conn:
        assert len(pool.candidates(conn, 'plus', NOW)) == 1
        assert pool.purpose(conn, store.get_account('credential-b')['account_id']) == 'benefits'
    assert len(pool.list_accounts()) == 1
    assert not {'token', 'real_email', 'refresh_info'} & pool.list_accounts()[0].keys()


def test_live_supports_sqlite_row_and_never_grants(db):
    rid = setup(db)
    fleet('welfare')
    uid = store.get_user_auth(EMAIL)['user_id']
    with store._connect() as conn:
        conn.row_factory = sqlite3.Row
        assert promo.live(conn, uid, 'promotion-plus', NOW, new_entry=True) is None
    promo.activate(EMAIL, rid, now=NOW)
    with store._connect() as conn:
        conn.row_factory = sqlite3.Row
        assert promo.live(conn, uid, 'promotion-plus', NOW, new_entry=True).expires_at == NOW + 168 * HOUR


def test_redeem_closes_trial_new_admission(db):
    setup(db)
    seed = store.get_user_auth(EMAIL)['seed']
    assert not trial_window.start(EMAIL, seed, now=NOW)
    assert not store.reserve_trial('after-campaign', EMAIL, seed, 1)


def test_suspending_user_does_not_allow_repurposing_their_unexpired_grant(db):
    rid = setup(db)
    aid = fleet('welfare')
    promo.activate(EMAIL, rid, now=NOW)
    store.upsert_user_auth(EMAIL, status='frozen')
    with pytest.raises(promo.PromotionError):
        pool.set_purpose(aid, 'paid', now=NOW)


@pytest.mark.parametrize('status', ['paid', 'refunding', 'refunded'])
def test_legacy_payment_without_provider_still_excludes_newcomer(db, status):
    user()
    store.create_order('legacy-money', EMAIL, 'plus-shared-1m', '10')
    with store._connect() as conn:
        conn.execute('UPDATE orders SET payment_provider=NULL,status=? WHERE order_id=?', (status, 'legacy-money'))
    campaign()
    with pytest.raises(promo.PromotionError, match='尚未成功付费'):
        promo.redeem(EMAIL, 'QQ-GROUP', now=NOW)


@pytest.mark.parametrize('phase', ['pending', 'active', 'paused'])
def test_expired_rewards_are_projected_without_mutating_ledger(db, phase):
    rid = setup(db)
    if phase != 'pending':
        fleet('welfare')
        promo.activate(EMAIL, rid, now=NOW)
    if phase == 'paused':
        purchase('money', paid_at=NOW + HOUR)
    reward = promo.state(EMAIL, now=NOW + HOUR)['rewards'][0]
    end = reward['expires_at'] if phase == 'active' else reward['activate_before']
    assert promo.state(EMAIL, now=end)['rewards'][0]['status'] == 'expired'
    with pytest.raises(promo.PromotionError):
        promo.activate(EMAIL, rid, now=end)
    with store._connect() as conn:
        assert conn.execute('SELECT status FROM promotion_rewards WHERE id=?', (rid,)).fetchone()[0] == phase


def test_four_hop_trial_sessions_are_counted_once_without_legacy_bindings(db, monkeypatch):
    from utils import chat_sessions, configs
    monkeypatch.setattr(store.time, 'time', lambda: NOW)
    host, nonce = 'plus.chatshare.test', 'synthetic-browser-nonce-at-least-32-characters'
    monkeypatch.setattr(configs, 'chat_hosts', {'plus': host}, raising=False)
    first = fleet('welfare-a')
    email = 'fourhop@example.test'
    store.create_user_with_trial(email, password_hash='synthetic', seed='fourhop', status='active',
                                 trial_tier='plus', trial_total=3, trial_seconds=HOUR)
    for i in range(2):
        sid = 'device-' + str(i)
        store.create_user_session(sid, email, now=NOW, expires_at=NOW + 2 * HOUR)
        code = chat_sessions.issue_exchange(sid, 'trial', host, nonce, now=NOW)
        assert code
        assert chat_sessions.consume_exchange(code, host, nonce, now=NOW)
    with store._connect() as conn:
        assert not conn.execute('SELECT current_account FROM users WHERE seed=?', ('fourhop',)).fetchone()[0]
        assert pool.active_users(conn, first, NOW) == 1
    assert trial_window.start(email, 'fourhop', now=NOW)
    second = fleet('welfare-b')
    with store._connect() as conn:
        assert pool.candidates(conn, 'plus', NOW)[0][0] == second
        assert pool.active_users(conn, first, NOW + HOUR) == 0
    with pytest.raises(promo.PromotionError):
        pool.set_purpose(first, 'paid', now=NOW)
    store.revoke_user_session('device-0', email=email, now=NOW)
    store.revoke_user_session('device-1', email=email, now=NOW)
    with store._connect() as conn:
        assert pool.active_users(conn, first, NOW) == 0


def test_short_paid_window_pauses_future_reward_without_expanding_seconds(db, monkeypatch):
    from utils import plans
    rid = setup(db)
    fleet('welfare')
    promo.activate(EMAIL, rid, now=NOW)
    queued = promo.checkin(EMAIL, now=NOW)['rewards'][1]['id']
    plans.save_plan('one-day-gift', tier='plus', density='shared', seat_count=3,
                    duration_days=1, amount_minor=1000)
    monkeypatch.setattr(store.time, 'time', lambda: NOW + HOUR)
    store.create_order('short-gift', EMAIL, 'one-day-gift', '0', payment_provider='admin')
    assert store.settle_order('short-gift', now=NOW + HOUR)
    end = store.get_order('short-gift')['expires_at']
    paused = promo.state(EMAIL, now=NOW + HOUR)['rewards']
    assert [(r['status'], r['remaining_seconds']) for r in paused] == [('paused', 167 * HOUR), ('paused', 2 * HOUR)]
    prepared_memory_off('welfare', now=end)
    promo.activate(EMAIL, rid, now=end)
    promo.activate(EMAIL, queued, now=end)
    resumed = promo.state(EMAIL, now=end + HOUR)['rewards']
    assert [r['status'] for r in resumed] == ['active', 'active']
    assert resumed[0]['expires_at'] == end + 167 * HOUR
    assert resumed[1]['expires_at'] == end + 169 * HOUR
    assert resumed[1]['remaining_seconds'] == 2 * HOUR
    # The second payment consumes only one resumed hour, never the queued 2h.
    purchase('new-payment', days=7, paid_at=end + HOUR)
    second_pause = promo.state(EMAIL, now=end + HOUR)['rewards']
    assert [(r['status'], r['remaining_seconds']) for r in second_pause] == [('paused', 166 * HOUR), ('paused', 2 * HOUR)]
