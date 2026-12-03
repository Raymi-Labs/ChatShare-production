"""Unified lease lifecycle and expiry policy.

One ``pb_leases`` table is written by two systems with different expiry
semantics.  This module collapses both into a single state machine whose only
site-specific input is the :class:`OnExpire` policy, so callers never branch
on the site name:

* Commercial: a hard ``pb_leases.expires_at`` releases access but keeps the
  running task (``on_expire=KEEP``); ``commerce_grants.retain_until`` keeps
  the seat counted as occupied so a renewal can return to the same account
  (``mirror_control/public_benefit.py:73-78``,
  ``mirror_control/commerce.py:61-71``, ``mirror_control/commerce.py:330-354``).
* Public: no ``expires_at``; a lease idles after 900 s of inactivity but a
  running task pins the seat, and ``pb_quota_leases.deadline`` releases the
  lease *and cancels the task* (``carpool/public_benefit.py:17``,
  ``carpool/public_benefit.py:185-189``,
  ``carpool/public_quota.py:138-168``).

The module is pure: no database, no IO, no app imports.  ``advance`` is a
function of facts, which is what makes a sweep replayable (invariant I8) and
idempotent (invariant I7).

State model
-----------

::

    reserved -> active -> (retained | idle) -> released | expired
    on_expire = {keep | cancel}

``retained`` is a live state: access has ended, but the seat still counts as
occupied.  ``idle``, ``released`` and ``expired`` are terminal for
``advance``; the caller persists ``released_at`` and ``release_reason`` and
maps the row back to the same state on the next sweep.  Explicit release,
activation and renewal are external events and go through :func:`transition`,
not ``advance``.
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType

# Public idle timeout (``carpool/public_benefit.py:17``).
DEFAULT_IDLE_SECONDS = 900

__all__ = [
    "DEFAULT_IDLE_SECONDS",
    "LEGAL_TRANSITIONS",
    "Decision",
    "IllegalTransition",
    "LeaseFacts",
    "LeaseState",
    "OnExpire",
    "advance",
    "transition",
]


class LeaseState(StrEnum):
    """Lifecycle states shared by commercial and public leases."""

    RESERVED = "reserved"
    ACTIVE = "active"
    RETAINED = "retained"
    IDLE = "idle"
    RELEASED = "released"
    EXPIRED = "expired"


class OnExpire(StrEnum):
    """What happens to a running task when its lease reaches a deadline."""

    KEEP = "keep"      # commercial: access ends, the task keeps running
    CANCEL = "cancel"  # public: the task is cancelled with the lease


#: Every legal lifecycle edge.  ``advance`` only emits time-driven edges;
#: activation, explicit release and renewal are external events.  Renewal is
#: the one way back from a commercial ``expired``
#: (``mirror_control/commerce.py:330-354``); ``idle`` and ``released`` are
#: terminal because neither implementation revives them.
LEGAL_TRANSITIONS: Mapping[LeaseState, frozenset[LeaseState]] = MappingProxyType(
    {
        LeaseState.RESERVED: frozenset(
            {
                LeaseState.RESERVED,
                LeaseState.ACTIVE,
                LeaseState.RELEASED,
                LeaseState.EXPIRED,
            }
        ),
        LeaseState.ACTIVE: frozenset(
            {
                LeaseState.ACTIVE,
                LeaseState.RETAINED,
                LeaseState.IDLE,
                LeaseState.RELEASED,
                LeaseState.EXPIRED,
            }
        ),
        LeaseState.RETAINED: frozenset(
            {
                LeaseState.RETAINED,
                LeaseState.ACTIVE,
                LeaseState.RELEASED,
                LeaseState.EXPIRED,
            }
        ),
        LeaseState.IDLE: frozenset({LeaseState.IDLE}),
        LeaseState.RELEASED: frozenset({LeaseState.RELEASED}),
        LeaseState.EXPIRED: frozenset({LeaseState.EXPIRED, LeaseState.ACTIVE}),
    }
)

_TERMINAL = frozenset({LeaseState.IDLE, LeaseState.RELEASED, LeaseState.EXPIRED})


class IllegalTransition(ValueError):
    """Raised when a caller asks for a lifecycle edge that does not exist."""

    def __init__(self, current: LeaseState, target: LeaseState) -> None:
        self.current = current
        self.target = target
        super().__init__(f"illegal lease transition {current.value} -> {target.value}")


@dataclass(frozen=True)
class LeaseFacts:
    """A lease snapshot plus the policy that governs its expiry.

    ``state`` is the state the caller read from the ledger; ``on_expire`` is
    the policy stored with the lease (never a site-name test).  Every timestamp
    is an integer epoch second, and ``None`` means the source system does not
    define that deadline.

    ``reserved_until`` is the reservation deadline from
    ``commerce_reservations.reserved_until`` (900 s) or
    ``pb_quota_leases.reserved_until`` (60 s) in ``LEDGER_INVENTORY.md`` §3.
    """

    state: LeaseState
    now: int
    on_expire: OnExpire
    expires_at: int | None = None
    retain_until: int | None = None
    activity_at: int | None = None
    task_running: bool = False
    idle_seconds: int = DEFAULT_IDLE_SECONDS
    quota_deadline: int | None = None
    reserved_until: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.state, LeaseState):
            raise TypeError(
                f"state must be a LeaseState, got {type(self.state).__name__}"
            )
        if not isinstance(self.on_expire, OnExpire):
            raise TypeError(
                f"on_expire must be an OnExpire, got {type(self.on_expire).__name__}"
            )
        if self.idle_seconds <= 0:
            raise ValueError(f"idle_seconds must be positive, got {self.idle_seconds}")


@dataclass(frozen=True)
class Decision:
    """The result of one sweep step.

    ``cancel_task`` is advisory: the caller performs the cancellation through
    ``carpool/public_benefit.py:211-217`` / ``carpool/public_quota.py:161-168``.
    ``reason`` is a short audit token safe to persist as ``release_reason``.
    ``changed`` is ``False`` for a no-op, so a repeated sweep writes nothing.
    """

    state: LeaseState
    cancel_task: bool
    reason: str
    changed: bool


def transition(current: LeaseState, target: LeaseState) -> LeaseState:
    """Validate one lifecycle edge and return ``target``.

    ``advance`` only produces time-driven edges.  Explicit release,
    activation and renewal are external events; routing them through this
    function makes an impossible edge (for example ``released -> active``)
    raise instead of silently reviving a terminal lease.
    """
    if not isinstance(current, LeaseState) or not isinstance(target, LeaseState):
        raise TypeError("transition requires LeaseState values")
    if target not in LEGAL_TRANSITIONS[current]:
        raise IllegalTransition(current, target)
    return target


def _decide(
    facts: LeaseFacts,
    target: LeaseState,
    reason: str,
    *,
    cancel_task: bool = False,
) -> Decision:
    """Build a :class:`Decision`, refusing any illegal edge on the way."""
    state = transition(facts.state, target)
    return Decision(state, cancel_task, reason, changed=state != facts.state)


def _expire(facts: LeaseFacts, reason: str) -> Decision:
    """Expire the lease, letting ``on_expire`` decide about the task."""
    return _decide(
        facts,
        LeaseState.EXPIRED,
        reason,
        cancel_task=facts.on_expire is OnExpire.CANCEL and facts.task_running,
    )


def _advance_reserved(facts: LeaseFacts) -> Decision:
    if facts.reserved_until is None:
        # A reservation without a deadline would hold a seat forever.  Expire
        # it; the audit reason exposes the bad row instead of guessing a TTL.
        return _expire(facts, "unbounded_lease")
    if facts.now >= facts.reserved_until:
        return _expire(facts, "reservation_expired")
    return _decide(facts, LeaseState.RESERVED, "reserved")


def _advance_retained(facts: LeaseFacts) -> Decision:
    if facts.retain_until is None:
        return _expire(facts, "unbounded_lease")
    if facts.now >= facts.retain_until:
        return _expire(facts, "retention_ended")
    return _decide(facts, LeaseState.RETAINED, "retained")


def _advance_active(facts: LeaseFacts) -> Decision:
    # The quota deadline is an absolute time budget and wins over every other
    # deadline; at the deadline the public side cancels the running task.
    if facts.quota_deadline is not None and facts.now >= facts.quota_deadline:
        return _expire(facts, "quota_expired")

    if facts.expires_at is not None:
        # Commercial hard expiry: access ends at expires_at regardless of the
        # task, and retain_until decides whether the seat stays occupied.
        if facts.now < facts.expires_at:
            return _decide(facts, LeaseState.ACTIVE, "active")
        if facts.retain_until is not None and facts.retain_until > facts.now:
            return _decide(facts, LeaseState.RETAINED, "retained")
        return _expire(facts, "expired")

    # Public lifecycle: no hard expiry, so activity and running tasks decide.
    # A running task pins the seat even after the idle window
    # (``carpool/public_benefit.py:185-189``).
    if facts.task_running:
        return _decide(facts, LeaseState.ACTIVE, "task_running")
    if facts.activity_at is None:
        # Never had expires_at and never idles: do not live forever.
        return _expire(facts, "unbounded_lease")
    if facts.now - facts.activity_at >= facts.idle_seconds:
        return _decide(facts, LeaseState.IDLE, "idle")
    return _decide(facts, LeaseState.ACTIVE, "active")


def advance(facts: LeaseFacts) -> Decision:
    """Apply the facts to one lease and return its next state.

    Idempotence (I7): ``idle``, ``released`` and ``expired`` are terminal, so
    advancing one again returns the same state, never cancels again and never
    raises.  A sweeper may therefore run the same row twice.

    Precedence, which is the whole point of the unification:

    1. ``quota_deadline`` is an absolute time budget and wins.
    2. Commercial ``expires_at`` is a hard access deadline.  Inside
       ``retain_until`` it becomes ``retained`` (seat still counted as
       occupied, renewal can return to the account); afterwards ``expired``.
    3. Public leases have no ``expires_at``: a running task pins the seat,
       and ``idle_seconds`` without one releases it as ``idle``.
    4. A lease with no deadline at all is expired as ``unbounded_lease``
       rather than living forever: reclaiming the seat is fail-safe, the
       reason makes the bad row visible, and ``on_expire`` still decides
       whether a running task is cancelled.
    """
    state = facts.state
    if state in _TERMINAL:
        return _decide(facts, state, state.value)
    if state is LeaseState.RESERVED:
        return _advance_reserved(facts)
    if state is LeaseState.RETAINED:
        return _advance_retained(facts)
    if state is LeaseState.ACTIVE:
        return _advance_active(facts)
    raise AssertionError(f"unhandled lease state {state!r}")
