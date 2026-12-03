"""Trial mounts preserve the original quota ledger and never allocate a Seat."""
import pytest

from test_memory_fixture_support import prepared_memory_off, benefits_account
from utils import chat_sessions, configs, entitlement_store, experience_tasks, store, trials

NOW = 1_800_000_000
EMAIL = 'trial-mount@example.test'
SEED = 'trial-mount-owner'
NONCE = 'synthetic-browser-nonce-long-enough-for-exchange'
HOSTS = {'plus': 'plus.chatshare.test', 'pro': 'pro.chatshare.test'}


@pytest.fixture
def mount(db, monkeypatch):
    monkeypatch.setattr(store.time, 'time', lambda: NOW)
    monkeypatch.setattr(configs, 'chat_hosts', HOSTS, raising=False)
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 1)
    store.create_user_with_trial(EMAIL, password_hash='synthetic', seed=SEED,
                                 status='active', trial_tier='plus', trial_total=3)
    store.create_user_session('trial-device', EMAIL, now=NOW, expires_at=NOW + 3600)
    for tier in HOSTS:
        token = 'synthetic-trial-' + tier
        store.upsert_account(token, status='healthy', plan_type=tier)
        prepared_memory_off(token, now=NOW)
        benefits_account(token, now=NOW)
    return store.get_user_auth(EMAIL)['user_id']


def exchange(tier='plus'):
    code = chat_sessions.issue_exchange('trial-device', 'trial', HOSTS[tier], NONCE, now=NOW)
    assert code
    secret = chat_sessions.consume_exchange(code, HOSTS[tier], NONCE, now=NOW)
    assert secret
    return secret, chat_sessions.authorize_session(secret, HOSTS[tier], now=NOW)


def purchase(email, name, density='solo'):
    store.upsert_account('paid-plus', status='healthy', plan_type='plus')
    prepared_memory_off('paid-plus', now=NOW)
    store.create_order(name, email, 'plus-' + density + '-1d', '2')
    assert store.activate_order(name, NOW + 1800)
    eid = entitlement_store.sync_user_entitlements(email, NOW)['entitlements'][0]['entitlement_id']
    assert entitlement_store.activate_entitlement(email, eid, NOW)['status'] == 'active'


def attach(uid, context, reservation):
    return experience_tasks.attach_attempt('mount-attempt', email=EMAIL, seed=SEED,
        account_id=context['account_id'], reservation_id=reservation, kind='research',
        chat_user_id=uid, now=NOW)


@pytest.mark.parametrize('tier', ['plus', 'pro'])
def test_grant_selects_host_without_creating_legacy_or_formal_binding(mount, tier):
    with store._connect() as conn:
        conn.execute('UPDATE trial_grants SET tier=? WHERE email=?', (tier, EMAIL))
        before = conn.execute('SELECT current_account,status FROM users WHERE seed=?', (SEED,)).fetchall()
    assert chat_sessions.trial_entry_tier('trial-device', now=NOW) == tier
    secret, context = exchange(tier)
    assert context['tier'] == tier and context['generation'] == 0
    assert chat_sessions.authorize_session(secret, HOSTS['pro' if tier == 'plus' else 'plus'], now=NOW) is None
    with store._connect() as conn:
        assert conn.execute('SELECT * FROM entitlement_seats').fetchall() == []
        assert conn.execute('SELECT current_account,status FROM users WHERE seed=?', (SEED,)).fetchall() == before


def test_repurposed_account_during_exchange_cannot_be_consumed(mount):
    code = chat_sessions.issue_exchange('trial-device', 'trial', HOSTS['plus'], NONCE, now=NOW)
    store.create_user_with_trial('buyer@example.test', password_hash='synthetic', seed='other-buyer',
                                 status='active', trial_tier='plus', trial_total=0)
    from utils import promotion_pool
    aid = store.get_account('synthetic-trial-plus')['account_id']
    promotion_pool.set_purpose(aid, 'paid', now=NOW)
    purchase('buyer@example.test', 'solo-during-flow')
    assert chat_sessions.consume_exchange(code, HOSTS['plus'], NONCE, now=NOW) is None


def test_temporary_mount_attaches_original_account_without_legacy_binding(mount):
    _, context = exchange()
    reservation = trials.reserve(SEED, trial_host=True)
    task = attach(mount, context, reservation)
    assert task.account_id == context['account_id'] and task.seed == SEED
    assert task.settlement == 'reserved'
    with store._connect() as conn:
        assert conn.execute('SELECT instance_id FROM trial_reservations WHERE res_id=?',
                            (reservation,)).fetchone() == ('task:mount-attempt',)
        assert conn.execute('SELECT * FROM entitlement_seats').fetchall() == []


def test_shared_settings_failure_does_not_reject_trial_mount(mount):
    _, context = exchange()
    reservation = trials.reserve(SEED, trial_host=True)
    store.set_memory_policy('synthetic-trial-plus', {'status': 'failed', 'reason': 'unverified'}, NOW)
    task = attach(mount, context, reservation)
    assert task.account_id == context['account_id']
    assert len(experience_tasks.list_tasks(seed=SEED)) == 1


def test_purchase_between_reservation_and_attach_prevents_trial_submission(mount):
    _, context = exchange()
    reservation = trials.reserve(SEED, trial_host=True)
    purchase(EMAIL, 'payment-race', density='shared')
    with pytest.raises(ValueError, match='purchase'):
        attach(mount, context, reservation)
    assert experience_tasks.list_tasks(seed=SEED) == []


def test_foreign_user_cannot_attach_a_trial_execution(mount):
    _, context = exchange()
    reservation = trials.reserve(SEED, trial_host=True)
    with pytest.raises(ValueError, match='mismatch'):
        attach('another-user-id', context, reservation)


def test_purchased_trial_session_cannot_admit_new_turn_but_keeps_identity(mount):
    secret, context = exchange()
    reservation = trials.reserve(SEED, trial_host=True)
    original = attach(mount, context, reservation)
    purchase(EMAIL, 'buy-shared', density='shared')
    assert chat_sessions.authorize_session(secret, HOSTS['plus'], now=NOW) == context
    with pytest.raises(trials.TrialDenied, match='subscription_purchased'):
        trials.reserve(SEED, trial_host=True)
    assert experience_tasks.get_task(original.attempt_id) == original
    assert chat_sessions.trial_entry_tier('trial-device', now=NOW) is None


def test_pro_mount_reserves_the_existing_grant_ledger(mount):
    with store._connect() as conn:
        conn.execute("UPDATE trial_grants SET tier='pro' WHERE email=?", (EMAIL,))
    _, context = exchange('pro')
    reservation = trials.reserve(SEED, trial_host=True)
    task = attach(mount, context, reservation)
    assert task.account_id == context['account_id']
    state = trials.trial_state(EMAIL, strict=True)
    assert (state['used'], state['reserved'], state['remaining']) == (0, 1, 2)


def test_payment_after_precheck_cannot_win_a_trial_reservation(mount):
    assert not trials._has_ever_purchased(EMAIL, strict=True)
    # A checkout commits after the caller's preliminary read but before INSERT.
    purchase(EMAIL, 'paid-before-atomic-reserve', density='shared')
    assert not store.reserve_trial('late-reservation', EMAIL, SEED, 1)
    assert store.get_trial_reservation('late-reservation') is None
    assert trials.trial_state(EMAIL, strict=True)['reserved'] == 0
