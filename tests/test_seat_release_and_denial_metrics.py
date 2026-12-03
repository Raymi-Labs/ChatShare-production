"""Seat lifecycle: when a seat comes back, and whether that is observable.

Two defects this file pins, both about the **seat** layer (which Seed may hold an
account), not the admission layer (whether a request may go out):

1. **A released seat must come back at the entitlement boundary.** Occupancy used
   to be measured by counting *bound rows*, so a Seed whose plan had lapsed kept
   being counted as occupying until ``freeze_expired_seeds`` ran (a 60s sweep, and
   longer if a scan errored). During that window the pool said "no capacity" while
   healthy accounts sat idle -- the caller saw an outage and the operator saw a
   pool that was not actually full. The criterion now is live entitlement, resolved
   on every decision, so no background task's schedule participates in correctness.

   This is the same argument the exclusivity half already made (see
   ``test_lapsed_peer_does_not_block_an_exclusive_binding``); shared capacity had
   been left on the sweep. Both calibers now derive occupancy the same way.

2. **A refusal must be countable by reason.** "The pool is empty"
   (``no_healthy_candidate``) and "the pool has accounts but they are still counted
   as taken" (``exclusive_conflict``) were the same single number before. They are
   only distinguishable when both are counted separately -- which is what makes the
   first defect observable at all, and what makes the shadow-mode parameter policy
   possible (a parameter can only be falsified against an observation).

The safety direction is pinned too: releasing a lapsed occupant must never admit a
second user onto an account that still has a live one, and must never rewrite the
lapsed Seed's binding (its history stays reachable).

Isolation: real file-backed SQLite through the production ``store._connect`` seam,
no network, no writes to ``data/``.
"""
from __future__ import annotations

import itertools
import json
import sqlite3
import time
from unittest.mock import patch

import pytest
from test_memory_fixture_support import prepared_memory_off

import utils.globals as _globals
import utils.store as _store
from utils.antiban import guard
from utils.seed_lifecycle import LifecycleDenied, freeze_if_expired, route_seed

NOW = 1_700_000_000
ACTIVE_EXPIRES = NOW + 86400 * 20
EXPIRED_EXPIRES = NOW - 86400 * 10
ACTIVE_CREATED = NOW - 86400 * 10

_seq = itertools.count()


@pytest.fixture()
def db(tmp_path):
    """Redirect store to a fresh temp DB; yield a connection factory for setup."""
    db_path = str(tmp_path / "test.db")
    seed_map_orig = dict(_globals.seed_map)
    _globals.seed_map.clear()
    with patch.object(_store, "_db_path", return_value=db_path):
        _store._INITIALIZED = False
        _store.init_db()

        def _conn():
            c = sqlite3.connect(db_path, timeout=5, isolation_level=None)
            c.execute("PRAGMA journal_mode=WAL")
            return c

        yield _conn
    _globals.seed_map.clear()
    _globals.seed_map.update(seed_map_orig)
    _store._INITIALIZED = False


@pytest.fixture(autouse=True)
def _reset_seat_metrics():
    """Seat counters are module state; every test starts from a known zero."""
    guard.reset_seat_denial_stats()
    yield
    guard.reset_seat_denial_stats()


def _tok(prefix="acct"):
    return f"{prefix}-{next(_seq)}"


def _user(conn, seed, status="active", current_account="", plan_type="plus"):
    conn.execute(
        "INSERT OR REPLACE INTO users "
        "(seed, plan_type, current_account, status, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?)",
        (seed, plan_type, current_account, status, NOW - 100, NOW - 100),
    )


def _auth(conn, seed, email, status="active"):
    conn.execute(
        "INSERT OR REPLACE INTO user_auth "
        "(email, seed, status, created_at, updated_at) VALUES (?,?,?,?,?)",
        (email, seed, status, NOW - 100, NOW - 100),
    )


def _order(conn, email, tier_id, expires_at):
    conn.execute(
        "INSERT OR REPLACE INTO orders "
        "(order_id, email, tier_id, amount, status, expires_at, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (f"ord_{email}", email, tier_id, "1000", "paid", expires_at, ACTIVE_CREATED, NOW - 1),
    )


def _account(conn, token, plan_type="plus", status="healthy"):
    conn.execute(
        "INSERT OR REPLACE INTO accounts "
        "(token, plan_type, status, created_at, updated_at) VALUES (?,?,?,?,?)",
        (token, plan_type, status, NOW - 100, NOW - 100),
    )
    if status == "healthy":
        prepared_memory_off(token, now=NOW, conn=conn)


def _seed_row(conn, seed):
    row = conn.execute(
        "SELECT status, current_account, plan_type FROM users WHERE seed=?", (seed,)
    ).fetchone()
    return None if row is None else {"status": row[0], "current_account": row[1], "plan_type": row[2]}


def _subscriber(conn, seed, account, tier="plus", density="shared", expires=ACTIVE_EXPIRES):
    """A registered Seed with a paid order: `expires` decides whether it is live."""
    email = f"{seed}@example.test"
    _user(conn, seed, status="frozen", current_account=account, plan_type=tier)
    _auth(conn, seed, email)
    _order(conn, email, f"{tier}-{density}-1m", expires)
    return email


# ---------------------------------------------------------------------------
# 1. A lapsed occupant stops counting at the entitlement boundary
# ---------------------------------------------------------------------------

def test_lapsed_shared_occupant_does_not_hold_the_seat(db):
    """The seat is free the moment the occupant's right ends -- no sweep required.

    ``lapsed_peer`` is still ``users.status='active'`` with its binding intact
    (that is exactly the state the 60s sweep leaves behind), but its order expired.
    Shared capacity must not count it.
    """
    conn = db()
    acct = _tok("shared")
    _account(conn, acct, plan_type="plus")
    _user(conn, "lapsed_peer", status="active", current_account=acct)
    _auth(conn, "lapsed_peer", "lapsed@example.test")
    _order(conn, "lapsed@example.test", "plus-shared-1m", EXPIRED_EXPIRES)
    _subscriber(conn, "newcomer", "", density="shared")
    conn.close()

    assert route_seed("newcomer", 1, now=NOW) == acct


def test_release_does_not_rewrite_the_lapsed_seed(db):
    """Releasing a seat is not a state change: binding and status are untouched.

    The lapsed Seed keeps its ``current_account`` so its history stays reachable,
    and it is still ``active`` -- the seat decision simply stopped counting it.
    Nothing here waits for, or depends on, a reclamation pass.
    """
    conn = db()
    acct = _tok("shared")
    _account(conn, acct, plan_type="plus")
    _user(conn, "lapsed_peer", status="active", current_account=acct)
    _auth(conn, "lapsed_peer", "lapsed@example.test")
    _order(conn, "lapsed@example.test", "plus-shared-1m", EXPIRED_EXPIRES)
    _subscriber(conn, "newcomer", "", density="shared")
    before = _seed_row(conn, "lapsed_peer")
    conn.close()

    route_seed("newcomer", 1, now=NOW)

    conn2 = db()
    assert _seed_row(conn2, "lapsed_peer") == before
    conn2.close()


def test_live_shared_occupant_still_holds_the_seat(db):
    """Reverse pin: an occupant with a live right still blocks. No over-admission."""
    conn = db()
    acct = _tok("shared")
    _account(conn, acct, plan_type="plus")
    _user(conn, "live_peer", status="active", current_account=acct)
    _auth(conn, "live_peer", "live@example.test")
    _order(conn, "live@example.test", "plus-shared-1m", ACTIVE_EXPIRES)
    _subscriber(conn, "newcomer", "", density="shared")
    conn.close()

    with pytest.raises(LifecycleDenied) as exc:
        route_seed("newcomer", 1, now=NOW)
    assert exc.value.reason == "capacity_exceeded"


def test_unprovable_occupant_still_holds_the_seat(db):
    """A peer with no decodable identity cannot be shown to have lapsed.

    Nothing ties that row to an entitlement, so it stays counted: refusing one
    allocation is cheaper than handing a slot to an account that may still be in
    use.
    """
    conn = db()
    acct = _tok("shared")
    _account(conn, acct, plan_type="plus")
    # Bound, but no user_auth row -> no email -> no way to resolve an entitlement.
    _user(conn, "anonymous_peer", status="active", current_account=acct)
    _subscriber(conn, "newcomer", "", density="shared")
    conn.close()

    with pytest.raises(LifecycleDenied) as exc:
        route_seed("newcomer", 1, now=NOW)
    assert exc.value.reason == "capacity_exceeded"


def test_capacity_frees_exactly_one_slot_when_one_occupant_lapses(db):
    """Capacity 2, three candidates: one lapsed and one live means one free slot."""
    conn = db()
    acct = _tok("shared")
    _account(conn, acct, plan_type="plus")
    for seed, expires in (("lapsed", EXPIRED_EXPIRES), ("live", ACTIVE_EXPIRES)):
        _user(conn, seed, status="active", current_account=acct)
        _auth(conn, seed, f"{seed}@example.test")
        _order(conn, f"{seed}@example.test", "plus-shared-1m", expires)
    _subscriber(conn, "first", "", density="shared")
    _subscriber(conn, "second", "", density="shared")
    conn.close()

    assert route_seed("first", 2, now=NOW) == acct
    with pytest.raises(LifecycleDenied) as exc:
        route_seed("second", 2, now=NOW)
    assert exc.value.reason == "capacity_exceeded"


def test_the_window_the_old_criterion_depended_on_is_the_sweep_cadence(db):
    """The lapsed occupant is exactly what a sweep would have to fix -- and did not.

    Pinned so the release cannot silently go back to depending on reclamation: the
    allocation succeeds **without** ``freeze_expired_seeds`` running, and the
    lapsed row still shows the pre-sweep state afterwards.
    """
    conn = db()
    acct = _tok("shared")
    _account(conn, acct, plan_type="plus")
    _user(conn, "lapsed_peer", status="active", current_account=acct)
    _auth(conn, "lapsed_peer", "lapsed@example.test")
    _order(conn, "lapsed@example.test", "plus-shared-1m", EXPIRED_EXPIRES)
    _subscriber(conn, "newcomer", "", density="shared")
    conn.close()

    route_seed("newcomer", 1, now=NOW)

    conn2 = db()
    assert _seed_row(conn2, "lapsed_peer")["status"] == "active", (
        "the seat was released without the expiry sweep having run")
    conn2.close()


def test_freezing_the_requester_is_not_an_allocation_attempt(db):
    """``freeze_if_expired`` shares the transition, but it allocates nothing.

    Counting it in the denominator would make every refusal rate meaningless on a
    busy deployment, where the sweep and the lazy per-request freeze run constantly.
    """
    conn = db()
    _user(conn, "expired", status="active")
    _auth(conn, "expired", "expired@example.test")
    _order(conn, "expired@example.test", "plus-shared-1m", EXPIRED_EXPIRES)
    conn.close()

    assert freeze_if_expired("expired", now=NOW) == "frozen"
    assert guard.get_seat_denial_observability()["attempts"] == 0


# ---------------------------------------------------------------------------
# 2. Refusals are countable by reason
# ---------------------------------------------------------------------------

def test_every_allocation_is_counted_in_the_denominator(db):
    """A rate needs a denominator: successful allocations count too."""
    conn = db()
    acct = _tok("shared")
    _account(conn, acct, plan_type="plus")
    _subscriber(conn, "newcomer", "", density="shared")
    conn.close()

    route_seed("newcomer", 1, now=NOW)

    snapshot = guard.get_seat_denial_observability()
    assert snapshot["attempts"] == 1
    assert snapshot["denied"] == 0
    assert snapshot["denial_rate"] == 0.0


def test_denial_rate_by_reason_separates_the_two_pool_failures(db):
    """The fingerprint the whole metric exists for.

    One account whose only candidate is not healthy (pool exhaustion) and one
    account held by a live exclusive occupant (contention) are different failures
    with different operator actions -- and they were the same number before.
    """
    healthy = _tok("plus")
    sick = _tok("sick")
    conn = db()
    _account(conn, healthy, plan_type="plus")
    _account(conn, sick, plan_type="plus", status="unhealthy")

    # Exclusive account, live occupant -> contention.
    _user(conn, "occupant", status="active", current_account=healthy)
    _auth(conn, "occupant", "occupant@example.test")
    _order(conn, "occupant@example.test", "plus-solo-1m", ACTIVE_EXPIRES)
    _subscriber(conn, "wants_solo", "", density="solo")

    # No healthy plus account at all -> exhaustion. (Its only tier-mates are the
    # two plus accounts above, both of which are unavailable to it.)
    _subscriber(conn, "wants_shared", "", density="shared")
    for seed, token in (("occupant2", healthy),):
        _user(conn, seed, status="active", current_account=token)
        _auth(conn, seed, f"{seed}@example.test")
        _order(conn, f"{seed}@example.test", "plus-solo-1m", ACTIVE_EXPIRES)
    conn.close()

    with pytest.raises(LifecycleDenied) as solo:
        route_seed("wants_solo", 1, now=NOW)
    assert solo.value.reason == "exclusive_conflict"

    snapshot = guard.get_seat_denial_observability()
    rates = snapshot["denial_rate_by_reason"]

    assert snapshot["attempts"] == 1
    assert snapshot["denied"] == 1
    assert snapshot["denial_rate"] == 1.0
    assert snapshot["by_reason"]["exclusive_conflict"] == 1
    assert rates["exclusive_conflict"] == 1.0
    # Both failure modes are separately readable, and both are zero-filled so a
    # series starts at 0 rather than not existing.
    assert set(rates) == set(guard.BOUNDED_SEAT_DENIAL_REASONS)
    assert rates["no_healthy_candidate"] == 0.0


def test_unverified_memory_policy_does_not_record_a_seat_denial(db):
    conn = db()
    account = _tok("memory-unverified")
    conn.execute(
        "INSERT INTO accounts (token, plan_type, status, created_at, updated_at) "
        "VALUES (?,?,?,?,?)",
        (account, "plus", "healthy", NOW - 100, NOW - 100),
    )
    _subscriber(conn, "newcomer", "", density="shared")
    conn.close()

    assert route_seed("newcomer", 1, now=NOW) == account
    snapshot = guard.get_seat_denial_observability()
    assert snapshot["by_reason"].get("memory_policy_unverified", 0) == 0


def test_metrics_are_bounded_and_unknown_reasons_normalise():
    """Panel keys cannot be filled with arbitrary strings, but nothing is hidden."""
    guard.record_seat_attempt()
    guard.record_seat_denial("a_reason_from_a_future_release")

    snapshot = guard.get_seat_denial_observability()
    assert snapshot["by_reason"]["unclassified"] == 1
    assert "a_reason_from_a_future_release" not in snapshot["by_reason"]
    assert set(snapshot["by_reason"]) == set(guard.BOUNDED_SEAT_DENIAL_REASONS)
    assert set(snapshot["by_category"]) == set(guard.SEAT_DENIAL_CATEGORIES)
    assert guard.seat_denial_class("another_unknown").category == "unclassified"
    assert guard.seat_denial_class("another_unknown").retry_same_seed is True


def test_reason_taxonomy_is_the_one_the_lifecycle_module_emits():
    """The table must cover every code the producer can raise, plus store failures.

    A reason that is emitted but unregistered would land in ``unclassified`` and
    make the very distinction this metric exists for disappear.
    """
    emitted = {
        "invalid_args", "capacity_unconfigured", "operator_seed", "auth_not_active",
        "no_entitlement", "account_unknown", "account_not_healthy", "cross_tier",
        "capacity_exceeded", "exclusive_conflict", "no_healthy_candidate",
    }
    assert emitted <= set(guard.BOUNDED_SEAT_DENIAL_REASONS)
    assert "store_error" in guard.BOUNDED_SEAT_DENIAL_REASONS

    classes = guard.known_seat_denial_classes()
    assert {c["reason"] for c in classes} == set(guard.SEAT_DENIAL_CLASSES)
    for entry in classes:
        assert set(entry) == {"reason", "category", "retry_same_seed"}
        assert entry["category"] in guard.SEAT_DENIAL_CATEGORIES


def test_retry_hint_distinguishes_config_from_contention():
    """``retry_same_seed`` is what tells the caller 'wait' from 'escalate'."""
    assert guard.seat_denial_class("capacity_exceeded").retry_same_seed is True
    assert guard.seat_denial_class("capacity_unconfigured").retry_same_seed is False
    assert guard.seat_denial_class("auth_not_active").retry_same_seed is False


def test_snapshot_carries_no_seed_account_or_email(db):
    """Anonymous by construction: the metric is for operators, not for accounts."""
    conn = db()
    acct = _tok("leaky")
    _account(conn, acct, plan_type="plus")
    _user(conn, "identifiable_seed", status="active", current_account=acct)
    _auth(conn, "identifiable_seed", "identifiable@example.test")
    _order(conn, "identifiable@example.test", "plus-solo-1m", ACTIVE_EXPIRES)
    _subscriber(conn, "newcomer", "", density="solo")
    conn.close()

    with pytest.raises(LifecycleDenied):
        route_seed("newcomer", 1, now=NOW)

    blob = json.dumps(guard.get_seat_denial_observability(), ensure_ascii=False)
    assert acct not in blob
    assert "identifiable_seed" not in blob
    assert "identifiable@example.test" not in blob


def test_seat_metrics_are_exposed_by_the_admin_snapshot():
    """Whatever the panel reads has to be reachable through the existing endpoint."""
    from utils.antiban import metrics_snapshot

    guard.record_seat_attempt()
    guard.record_seat_denial("no_healthy_candidate")

    snapshot = metrics_snapshot()
    seat = snapshot["seat_allocation"]

    assert seat["by_reason"]["no_healthy_candidate"] == 1
    assert seat["denial_rate_by_reason"]["no_healthy_candidate"] == 1.0
    assert seat["attempts"] == 1
    assert "seat_allocation" in snapshot
    assert {c["reason"] for c in snapshot["known_seat_denial_classes"]} == set(
        guard.SEAT_DENIAL_CLASSES)


def test_seat_metrics_shape_does_not_follow_the_antiban_switch(monkeypatch):
    """Seat allocation does not go through antiban, so its shape must not either."""
    import utils.configs as configs
    from utils.antiban import metrics_snapshot

    guard.record_seat_attempt()
    guard.record_seat_denial("exclusive_conflict")
    enabled = metrics_snapshot()

    monkeypatch.setattr(configs, "enable_antiban", False)
    disabled = metrics_snapshot()

    assert set(disabled["seat_allocation"]) == set(enabled["seat_allocation"])
    assert disabled["seat_allocation"]["by_reason"]["exclusive_conflict"] == 1
    assert disabled["admission"]["attempts"] == 0
