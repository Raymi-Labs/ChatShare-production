"""Unified lease state machine (task 2.3).

Pure-function tests: no database, no IO, no fixtures.  They pin the two
lifecycles from POOL_UNIFICATION_FINAL.md §7.2 and the release rules in
LEDGER_INVENTORY.md §2.3:

* commercial hard expiry (``mirror_control/public_benefit.py:73-78``) with
  ``retain_until`` occupancy (``mirror_control/commerce.py:61-71``);
* public idle timeout with a running task pinning the seat
  (``carpool/public_benefit.py:185-189``) and quota deadline cancelling the
  task (``carpool/public_quota.py:138-168``).
"""
from __future__ import annotations

import pytest

from mirror_control.lease_state import (
    DEFAULT_IDLE_SECONDS,
    LEGAL_TRANSITIONS,
    IllegalTransition,
    LeaseFacts,
    LeaseState,
    OnExpire,
    advance,
    transition,
)


def commercial(**overrides) -> LeaseFacts:
    """A commercial snapshot: hard expiry at 2000, no retention by default."""
    base = dict(
        state=LeaseState.ACTIVE,
        now=1000,
        on_expire=OnExpire.KEEP,
        expires_at=2000,
        retain_until=None,
        activity_at=1000,
        task_running=False,
        quota_deadline=None,
        reserved_until=None,
    )
    base.update(overrides)
    return LeaseFacts(**base)


def public(**overrides) -> LeaseFacts:
    """A public snapshot: no expires_at, idle governed by activity_at."""
    base = dict(
        state=LeaseState.ACTIVE,
        now=1000,
        on_expire=OnExpire.CANCEL,
        expires_at=None,
        retain_until=None,
        activity_at=1000,
        task_running=False,
        quota_deadline=None,
        reserved_until=None,
    )
    base.update(overrides)
    return LeaseFacts(**base)


def test_idle_default_is_the_public_900_seconds():
    assert DEFAULT_IDLE_SECONDS == 900


# --- commercial lifecycle -------------------------------------------------


def test_commercial_hard_expiry_keeps_a_running_task():
    decision = advance(commercial(now=2000, task_running=True))
    assert decision.state is LeaseState.EXPIRED
    assert decision.cancel_task is False
    assert decision.reason == "expired"
    assert decision.changed is True


def test_commercial_expiry_is_inclusive_of_the_deadline():
    # SQL releases on expires_at <= at (mirror_control/public_benefit.py:75).
    assert advance(commercial(now=1999)).state is LeaseState.ACTIVE
    assert advance(commercial(now=2000)).state is LeaseState.EXPIRED


def test_commercial_activity_never_idles_while_the_hard_expiry_holds():
    # A commercial lease has no idle timeout: old activity must not release it.
    decision = advance(commercial(activity_at=0, now=1999))
    assert decision.state is LeaseState.ACTIVE
    assert decision.reason == "active"


def test_commercial_retains_the_seat_until_retain_until():
    decision = advance(commercial(now=1500, expires_at=1000, retain_until=2000))
    assert decision.state is LeaseState.RETAINED
    assert decision.cancel_task is False
    assert decision.reason == "retained"
    assert decision.changed is True


def test_commercial_retained_seat_keeps_a_running_task_under_keep():
    decision = advance(
        commercial(
            state=LeaseState.RETAINED,
            now=1500,
            expires_at=1000,
            retain_until=2000,
            task_running=True,
        )
    )
    assert decision.state is LeaseState.RETAINED
    assert decision.cancel_task is False
    assert decision.changed is False


def test_commercial_retention_ends_at_its_boundary():
    # occupied_on counts retain_until > at, so equality is already expired.
    decision = advance(
        commercial(state=LeaseState.RETAINED, now=2000, expires_at=1000, retain_until=2000)
    )
    assert decision.state is LeaseState.EXPIRED
    assert decision.reason == "retention_ended"
    assert decision.cancel_task is False


def test_commercial_expiry_without_retention_is_expired():
    decision = advance(commercial(now=2000, expires_at=1000, retain_until=None))
    assert decision.state is LeaseState.EXPIRED
    assert decision.reason == "expired"


# --- public lifecycle -----------------------------------------------------


def test_public_idle_with_a_running_task_stays_active():
    # A running task pins the seat even after 900 s of inactivity
    # (carpool/public_benefit.py:185-189).
    decision = advance(public(now=5000, activity_at=0, task_running=True))
    assert decision.state is LeaseState.ACTIVE
    assert decision.cancel_task is False
    assert decision.reason == "task_running"
    assert decision.changed is False


def test_public_idle_boundary_without_a_task_releases_as_idle():
    decision = advance(public(now=900, activity_at=0, task_running=False))
    assert decision.state is LeaseState.IDLE
    assert decision.cancel_task is False
    assert decision.reason == "idle"
    assert decision.changed is True


def test_public_one_second_before_idle_stays_active():
    decision = advance(public(now=899, activity_at=0, task_running=False))
    assert decision.state is LeaseState.ACTIVE
    assert decision.reason == "active"


def test_public_quota_deadline_expires_and_cancels_the_task():
    decision = advance(
        public(now=1000, quota_deadline=1000, activity_at=999, task_running=True)
    )
    assert decision.state is LeaseState.EXPIRED
    assert decision.cancel_task is True
    assert decision.reason == "quota_expired"
    assert decision.changed is True


def test_public_quota_deadline_without_a_task_does_not_cancel():
    decision = advance(
        public(now=1000, quota_deadline=1000, activity_at=0, task_running=False)
    )
    assert decision.state is LeaseState.EXPIRED
    assert decision.cancel_task is False
    assert decision.reason == "quota_expired"


def test_quota_deadline_wins_over_a_later_hard_expiry():
    decision = advance(
        commercial(
            now=1000,
            expires_at=5000,
            quota_deadline=1000,
            task_running=True,
            on_expire=OnExpire.CANCEL,
        )
    )
    assert decision.state is LeaseState.EXPIRED
    assert decision.reason == "quota_expired"
    assert decision.cancel_task is True


# --- on_expire is data, not a site-name branch ----------------------------


def test_on_expire_is_the_only_difference_between_the_two_sites():
    facts = dict(now=2000, task_running=True)
    kept = advance(commercial(**facts, on_expire=OnExpire.KEEP))
    cancelled = advance(commercial(**facts, on_expire=OnExpire.CANCEL))

    assert kept.state is cancelled.state is LeaseState.EXPIRED
    assert kept.reason == cancelled.reason == "expired"
    assert kept.cancel_task is False
    assert cancelled.cancel_task is True


# --- idempotence (I7) -----------------------------------------------------


@pytest.mark.parametrize(
    "state",
    [LeaseState.IDLE, LeaseState.RELEASED, LeaseState.EXPIRED],
)
def test_advancing_a_terminal_lease_is_a_noop(state):
    # Even stale facts that would cancel under CANCEL must not fire twice.
    decision = advance(
        public(state=state, now=10_000, activity_at=0, task_running=True,
               on_expire=OnExpire.CANCEL)
    )
    assert decision.state is state
    assert decision.cancel_task is False
    assert decision.changed is False
    assert decision.reason == state.value


def test_sweep_is_idempotent_after_expiry():
    first = advance(commercial(now=2000, task_running=True))
    second = advance(commercial(state=first.state, now=2000, task_running=True))
    assert first.changed is True
    assert second.changed is False
    assert second.state is first.state
    assert second.cancel_task is False


# --- reservations ---------------------------------------------------------


def test_reserved_waits_until_its_deadline():
    decision = advance(
        commercial(
            state=LeaseState.RESERVED,
            now=1000,
            expires_at=None,
            reserved_until=1001,
        )
    )
    assert decision.state is LeaseState.RESERVED
    assert decision.changed is False
    assert decision.reason == "reserved"


def test_reserved_deadline_expires_the_hold():
    decision = advance(
        commercial(
            state=LeaseState.RESERVED,
            now=1000,
            expires_at=None,
            reserved_until=1000,
        )
    )
    assert decision.state is LeaseState.EXPIRED
    assert decision.reason == "reservation_expired"
    assert decision.cancel_task is False


# --- misconfiguration must not live forever -------------------------------


def test_unbounded_public_lease_expires_instead_of_living_forever():
    # No expires_at, no activity, no quota: the row was misconfigured.  The
    # decision is EXPIRED with an auditable reason rather than ACTIVE forever.
    decision = advance(public(activity_at=None, task_running=False))
    assert decision.state is LeaseState.EXPIRED
    assert decision.reason == "unbounded_lease"
    assert decision.changed is True
    assert decision.cancel_task is False


def test_unbounded_lease_with_a_running_task_is_pinned_until_it_finishes():
    # A running task is real liveness, so it pins the seat; once it ends the
    # same snapshot expires as unbounded.
    pinned = advance(public(activity_at=None, task_running=True))
    assert pinned.state is LeaseState.ACTIVE
    assert pinned.reason == "task_running"

    finished = advance(public(activity_at=None, task_running=False))
    assert finished.state is LeaseState.EXPIRED
    assert finished.reason == "unbounded_lease"


def test_unbounded_reservation_expires():
    decision = advance(
        commercial(
            state=LeaseState.RESERVED,
            now=1000,
            expires_at=None,
            reserved_until=None,
        )
    )
    assert decision.state is LeaseState.EXPIRED
    assert decision.reason == "unbounded_lease"


def test_unbounded_retention_expires():
    decision = advance(
        commercial(
            state=LeaseState.RETAINED,
            now=2000,
            expires_at=1000,
            retain_until=None,
        )
    )
    assert decision.state is LeaseState.EXPIRED
    assert decision.reason == "unbounded_lease"


# --- transition table -----------------------------------------------------


def test_every_state_has_a_transition_set():
    assert set(LEGAL_TRANSITIONS) == set(LeaseState)


@pytest.mark.parametrize("state", [LeaseState.IDLE, LeaseState.RELEASED])
def test_irreversible_states_only_loop_to_themselves(state):
    assert LEGAL_TRANSITIONS[state] == frozenset({state})


def test_expired_is_terminal_for_time_but_renewable():
    # commerce.renew_on revives release_reason='expired' (commerce.py:335-346);
    # nothing revives an explicit release or a public idle release.
    assert LEGAL_TRANSITIONS[LeaseState.EXPIRED] == frozenset(
        {LeaseState.EXPIRED, LeaseState.ACTIVE}
    )


@pytest.mark.parametrize(
    "current, target",
    [
        (LeaseState.RESERVED, LeaseState.ACTIVE),
        (LeaseState.RESERVED, LeaseState.RELEASED),
        (LeaseState.ACTIVE, LeaseState.RETAINED),
        (LeaseState.ACTIVE, LeaseState.IDLE),
        (LeaseState.ACTIVE, LeaseState.RELEASED),
        (LeaseState.RETAINED, LeaseState.ACTIVE),   # renewal
        (LeaseState.RETAINED, LeaseState.EXPIRED),
        (LeaseState.EXPIRED, LeaseState.ACTIVE),    # commercial renewal
    ],
)
def test_legal_external_transitions_return_the_target(current, target):
    assert transition(current, target) is target


@pytest.mark.parametrize(
    "current, target",
    [
        (LeaseState.RELEASED, LeaseState.ACTIVE),
        (LeaseState.RELEASED, LeaseState.RETAINED),
        (LeaseState.EXPIRED, LeaseState.RETAINED),
        (LeaseState.IDLE, LeaseState.ACTIVE),
        (LeaseState.RESERVED, LeaseState.RETAINED),
        (LeaseState.ACTIVE, LeaseState.RESERVED),
    ],
)
def test_illegal_transition_raises(current, target):
    with pytest.raises(IllegalTransition, match=f"{current.value} -> {target.value}"):
        transition(current, target)


def test_transition_rejects_raw_strings():
    with pytest.raises(TypeError, match="LeaseState"):
        transition("active", LeaseState.ACTIVE)


# --- fact validation ------------------------------------------------------


@pytest.mark.parametrize("idle_seconds", [0, -1])
def test_idle_seconds_must_be_positive(idle_seconds):
    with pytest.raises(ValueError, match="idle_seconds"):
        public(idle_seconds=idle_seconds)


def test_facts_reject_an_unknown_state():
    with pytest.raises(TypeError, match="LeaseState"):
        public(state="active")


def test_facts_reject_an_unknown_policy():
    with pytest.raises(TypeError, match="OnExpire"):
        public(on_expire="keep")
