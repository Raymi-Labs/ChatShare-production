"""One-hour Plus trial window contract.

These tests use the isolated ``db`` fixture so rollout and timing assertions do
not leak state between tests or depend on the developer database.
"""

from utils import store, trial_window, trials, promotion_pool
from test_memory_fixture_support import benefits_account


EMAIL = "hour-trial@example.test"
SEED = "hour-trial-seed"


def _signup(db, email=EMAIL, seed=SEED, *, seconds=3600):
    db.create_user_with_trial(
        email,
        password_hash="synthetic",
        seed=seed,
        status="active",
        trial_tier="plus",
        trial_total=3,
        trial_seconds=seconds,
    )


def test_signup_creates_unstarted_hour_window(db):
    _signup(db)
    with store._connect() as conn:
        window = trial_window.get(conn, EMAIL, SEED)
    assert window == {"started_at": None, "expires_at": None}
    state = trials.trial_state(EMAIL, strict=True)
    assert state["mode"] == "time"
    assert state["remaining_seconds"] > 0
    assert state["used"] == 0


def test_first_start_sets_expiry_and_repeat_start_does_not_extend(db):
    _signup(db)
    assert trial_window.start(EMAIL, SEED, now=1_800_000_000) is True
    with store._connect() as conn:
        first = trial_window.get(conn, EMAIL, SEED)
    assert first == {"started_at": 1_800_000_000, "expires_at": 1_800_003_600}
    assert trial_window.start(EMAIL, SEED, now=1_800_000_100) is True
    with store._connect() as conn:
        assert trial_window.get(conn, EMAIL, SEED) == first


def test_started_window_expires_without_changing_ledger(db):
    _signup(db)
    trial_window.start(EMAIL, SEED, now=100)
    with store._connect() as conn:
        window = trial_window.get(conn, EMAIL, SEED)
    assert trial_window.available(window, 3_699) is True
    assert trial_window.available(window, 3_700) is False
    state = trials.trial_state(EMAIL, strict=True)
    assert state["used"] == 0
    assert state["remaining"] == 0
    assert state["remaining_seconds"] == 0


def test_timed_trial_settlement_does_not_consume_count(db, monkeypatch):
    _signup(db)
    monkeypatch.setattr(trial_window.time, "time", lambda: 100)
    assert trial_window.start(EMAIL, SEED, now=100)
    rid = trials.reserve(SEED)
    assert rid
    assert trials.trial_state(EMAIL, strict=True)["mode"] == "time"
    assert trials.settle(rid, SEED) is True
    state = trials.trial_state(EMAIL, strict=True)
    assert state["used"] == 0
    assert state["remaining"] == 1


def test_unused_legacy_plus_grant_is_converted_once(db):
    db.create_user_with_trial(
        EMAIL, password_hash="synthetic", seed=SEED, status="active",
        trial_tier="plus", trial_total=3,
    )
    with store._connect() as conn:
        conn.execute("DELETE FROM meta WHERE key='trial.hour.rollout.v1'")
        trial_window.convert_unused(conn)
        assert trial_window.get(conn, EMAIL, SEED) == {"started_at": None, "expires_at": None}
        trial_window.convert_unused(conn)
        assert conn.execute("SELECT COUNT(*) FROM trial_windows").fetchone()[0] == 1


def test_used_legacy_grant_is_not_converted(db):
    db.create_user_with_trial(
        EMAIL, password_hash="synthetic", seed=SEED, status="active",
        trial_tier="plus", trial_total=3,
    )
    rid = trials.reserve(SEED)
    assert trials.settle(rid, SEED)
    with store._connect() as conn:
        conn.execute("DELETE FROM meta WHERE key='trial.hour.rollout.v1'")
        trial_window.convert_unused(conn)
        assert trial_window.get(conn, EMAIL, SEED) is None


def test_trial_candidates_rank_least_occupied_first(db, monkeypatch):
    for index in range(3):
        store.upsert_account(f"plus-{index}", status="healthy", plan_type="plus")
        benefits_account(f"plus-{index}")
    occupancy = {"plus-0": 4, "plus-1": 0, "plus-2": 2}
    monkeypatch.setattr(
        "utils.promotion_pool.active_users",
        lambda conn, aid, now: occupancy[conn.execute(
            "SELECT token FROM accounts WHERE account_id=?", (aid,)).fetchone()[0]],
    )
    with store._connect() as conn:
        assert [token for _aid, token in trial_window.candidates(conn, "plus", 100)] == [
            "plus-1", "plus-2", "plus-0"
        ]


def test_expiry_denies_new_requests_but_keeps_admitted_research(db, monkeypatch):
    import pytest
    from utils import chat_sessions, configs, experience_tasks as tasks
    from test_memory_fixture_support import prepared_memory_off
    now = 1_800_000_000
    monkeypatch.setattr(trial_window.time, 'time', lambda: now)
    monkeypatch.setattr(configs, 'chat_hosts', {'plus': 'plus.example.test'})
    _signup(db)
    store.upsert_account('hour-account', status='healthy', plan_type='plus')
    prepared_memory_off('hour-account', now=now)
    benefits_account('hour-account', now=now)
    store.create_user_session('hour-device', EMAIL, now=now, expires_at=now+7200)
    assert trial_window.start(EMAIL, SEED)
    with store._connect() as conn:
        live = chat_sessions._live_context(conn, 'hour-device', 'trial', 'plus.example.test', now, new_entry=True)
    assert live
    context = live[0]
    reservation = trials.reserve(SEED, trial_host=True)
    tasks.attach_attempt('hour-research', email=EMAIL, seed=SEED,
        account_id=context['account_id'], reservation_id=reservation, kind='research',
        chat_user_id=context['user_id'], now=now)
    lease = tasks.acquire_lease('hour-research', owner='test', now=now, ttl=1000)
    assert tasks.record_submission('hour-research', lease, now=now)
    now += 3600
    with pytest.raises(trials.TrialDenied):
        trials.reserve(SEED, trial_host=True)
    with store._connect() as conn:
        assert chat_sessions._live_context(conn, 'hour-device', 'trial', 'plus.example.test', now,
            trial_account=context['account_id'])
        assert not chat_sessions._live_context(conn, 'hour-device', 'trial', 'plus.example.test', now,
            new_entry=True)
    lease = tasks.acquire_lease('hour-research', owner='test', now=now, ttl=1000)
    assert tasks.observe('hour-research', lease, status='completed', now=now)
    assert tasks.finish_delivery('hour-research', complete=True, now=now)
    assert not tasks.finish_delivery('hour-research', complete=True, now=now)
    assert store.get_trial_grant(EMAIL)['used'] == 0
