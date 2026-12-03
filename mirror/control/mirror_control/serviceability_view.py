"""One health-based serviceability verdict for the unified pool.

This module replaces two definitions that exist today:

* Commercial: ``mirror_control/serviceability.py:87-89`` — ``eligible`` refuses
  a new sale when the latest ``account_health.state`` is ``session_dead``,
  ``anonymous_credential``, ``api_mismatch`` or ``no_credential`` and the
  observation is newer than the stored credentials.  Note that the
  ``serviceable`` function beside it (lines 51-73) does **not** read health, so
  seats already being served keep running on a credential the probe has already
  proved dead.
* Public: ``carpool/serviceability.py:74-99`` — neither ``serviceable`` nor
  ``eligible`` reads ``account_health``.  New-sale health isolation is bolted on
  separately by ``public_breaker.held_out_on`` (``public_breaker.py:151-162``),
  and the loop that feeds those rows (``public_health.py:46-73``) probes
  Plus/Pro alone (``public_health.py:79-84``).

While the two diverge, the Free account is the failure: the public loop never
probes it (``public_health.py:79-84``), ``held_out_on`` skips it by tier
(``public_breaker.py:154-159``), and ``carpool/serviceability.py`` never asks
its health row.  A Free account therefore keeps whatever state it last had —
``unchecked`` after import, or an ``ok`` that no later probe ever corrects —
and stays sellable even after its session died.  Public new-sale admission
combines that stale row with the breaker and nothing else
(``public_benefit._eligible_on``; ``LEDGER_INVENTORY.md:578-581``).  That is
the "looks healthy forever" case.

Both functions here are pure and are deliberately **not wired in**: they change
no running behaviour.  They exist so both pools can later read one verdict.

Known limits of this signature
------------------------------

``serviceable(state, breaker_held_out=...)`` carries two facts, so two parts of
the old rules cannot be expressed and must stay with the caller:

* Credential freshness.  Commercial used to refuse only when the bad
  observation was newer than the current credential; a freshly rotated
  credential was treated as covering an older failure.  That shortcut let the
  slot keepalive re-export a dead session and reopen sales, so it was removed
  (``serviceability.py`` ``eligible``): a bad health state now blocks new sales
  until a successful observation clears it, and this function has no timestamps
  because none are needed.
* ``api_status`` for ``api_mismatch``.  Public only holds it out when
  ``api_status == 401`` (``public_breaker.py:157-159``).  The unified verdict
  treats every ``api_mismatch`` as unsafe, matching commercial and the
  classifier's own "still excludes new sales" rule (``health.py:169-175``).
  A caller that needs public's narrower rule must resolve ``api_mismatch``
  before calling.

It also does not decide *what* the verdict gates.  Public's breaker cuts new
admissions only and leaves existing seats alone (``public_breaker.py:12-13``),
while commercial's ``eligible`` only gates new sales and its ``serviceable``
ignores health.  A caller must still choose new-sale-only or existing-seats-too;
this module supplies the account-level answer, not that policy.
"""
from __future__ import annotations

# account_health.state -> may this account serve?  Every value the collector
# can store is present: ``classify`` (health.py:136-197), the egress-drift
# override (health.py:239-247), ``record_probe_failed`` (health.py:290-301),
# and the import path's ``unchecked`` (chrome_imports.py:331-332).  Anything
# not listed raises in ``serviceable`` rather than defaulting: a newly added
# failure state must not silently inherit "serviceable".
_STATE_SERVICEABLE: dict[str, bool] = {
    # Verified healthy.
    "ok": True,
    # The page was downgraded but the API still answered 200: the session is
    # alive.  Treating this as dead was the most expensive misclassification in
    # the classifier (health.py:186-192).
    "soft_limited": True,
    # Throttles, challenges and transport/upstream trouble are not credential
    # death.  The public breaker treats them as inconclusive and keeps holding
    # (public_breaker.py:140-142); commercial eligibility never excluded them.
    "rate_limited": True,
    "cf_challenge": True,
    "unreachable": True,
    "upstream_error": True,
    "probe_failed": True,
    # Egress drift is an identity problem flagged for a person; the slot-egress
    # gate is the separate authority (public_health.py:57-61;
    # serviceability.py:65-72).  Counting it here too would remove an account
    # for a fault that does not stop the credential from answering.
    "egress_drift": True,
    # Inconclusive or not-yet-known facts.  The legacy rules exclude only
    # confirmed auth failures, and the new-sale path has separate slot,
    # credential and freshness gates.  ``unchecked`` is transient once
    # ``probe_target`` includes Free; leaving it out forever is the bug this
    # module exists to make visible.
    "absent": True,
    "unchecked": True,
    "unknown": True,
    # Confirmed auth failure: these four are what commercial ``eligible``
    # refuses (serviceability.py:87-89), and the first two are public
    # ``UNHEALTHY`` (public_breaker.py:62).  ``api_mismatch`` is unconditional
    # here because api_status is not in this signature (see module docstring).
    "session_dead": False,
    "anonymous_credential": False,
    "api_mismatch": False,
    "no_credential": False,
    # Legacy row: no current writer, but ``health.LABEL`` and ``health.state_of``
    # still recognise it.  A manual pause must not be resurrected by an older
    # green health row.
    "paused": False,
}

# Exposed so callers and tests can check coverage.  ``stale`` is intentionally
# absent: ``health.state_of`` (health.py:357-367) computes it at read time from
# ``next_due_at``; it is not a stored ``account_health.state``.  Callers must
# pass the stored fact, not the display state.
KNOWN_STATES = frozenset(_STATE_SERVICEABLE)

# Every tier the accounts table permits (migration 0001_mirror_core.sql:20).
# The converged loop probes all of them; see ``probe_target``.
_PROBE = {"free": True, "plus": True, "pro": True}


def serviceable(state: str, *, breaker_held_out: bool) -> bool:
    """May an account whose latest health row is ``state`` serve?

    ``breaker_held_out`` is the public breaker's answer
    (``public_breaker.held_out_on`` / a ``pb_account_breaker`` row) and it
    dominates the health row: the breaker records evidence the probe has not
    seen yet, so a healthy ``ok`` row must not un-hold an account the breaker
    removed.  A held-out account is never serviceable.

    ``state`` must be a real ``account_health.state``.  An unrecognised value
    raises ``ValueError`` instead of defaulting to serviceable: a new failure
    state silently read as green is exactly how the Free blind spot persisted.
    Returning ``False`` by default would be safer but still hides the drift;
    the caller must see the error and decide what the new state means.
    """
    if state not in _STATE_SERVICEABLE:
        raise ValueError(f"unknown account_health.state: {state!r}")
    return _STATE_SERVICEABLE[state] and not breaker_held_out


def probe_target(tier: str) -> bool:
    """Should the health loop probe an account of ``tier``?

    Yes for every tier the accounts table permits — ``free``, ``plus`` and
    ``pro`` (migration 0001_mirror_core.sql:20).

    The reason this has to be stated explicitly: the current public loop probes
    Plus/Pro only (``public_health.py:79-84``) because the mirror's identity
    probe accepts Plus/Pro plans alone.  Probing a healthy Free account today
    would record ``session_dead`` (checked 2026-11-03).  That workaround is the
    blind spot: the only way to learn a Free session died is to probe it, and
    while it is never probed its row never changes.  New-sale admission then
    reads a stale ``ok``/``unchecked`` forever.

    This is the target rule, not current behaviour.  Wiring it in requires the
    mirror identity rule to accept a Free plan first, otherwise the first Free
    probe takes the account out on a false ``session_dead`` verdict.  An
    unrecognised tier raises for the same reason an unrecognised state does:
    silently excluding it would stop probing that account for good.
    """
    if tier not in _PROBE:
        raise ValueError(f"unknown account tier: {tier!r}")
    return _PROBE[tier]
