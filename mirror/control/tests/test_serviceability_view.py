"""Pin the one serviceability verdict and the converged probe target.

The state table is written out as literals on purpose, not derived from the
module's own constant: if the collector learns a new ``account_health.state``
and this table is not updated, ``test_known_states_match_the_state_table``
fails instead of the new state silently defaulting.
"""
from __future__ import annotations

import pytest

from mirror_control import serviceability_view
from mirror_control.serviceability_view import probe_target, serviceable

# account_health.state values the collector can store: classify()
# (health.py:136-197), the egress-drift override (health.py:239-247),
# record_probe_failed (health.py:290-301), and the import path's "unchecked"
# (chrome_imports.py:331-332).  "paused" is a legacy row that health.LABEL and
# health.state_of still recognise even though the current collector never
# writes it.  "stale" is deliberately absent: health.state_of computes it at
# read time, it is not a stored value.
REAL_STATES = {
    "ok": True,
    "soft_limited": True,
    "rate_limited": True,
    "cf_challenge": True,
    "egress_drift": True,
    "unreachable": True,
    "upstream_error": True,
    "probe_failed": True,
    "absent": True,
    "unchecked": True,
    "unknown": True,
    "session_dead": False,
    "anonymous_credential": False,
    "api_mismatch": False,
    "no_credential": False,
    "paused": False,
}


def test_known_states_match_the_state_table():
    assert serviceability_view.KNOWN_STATES == frozenset(REAL_STATES)


@pytest.mark.parametrize("state,expected", sorted(REAL_STATES.items()))
def test_every_real_state_has_a_verdict(state, expected):
    assert serviceable(state, breaker_held_out=False) is expected


@pytest.mark.parametrize("state", sorted(REAL_STATES))
def test_breaker_dominates_every_health_row(state):
    """Held out beats a healthy row; it also never revives a dead one."""
    assert serviceable(state, breaker_held_out=True) is False


def test_a_healthy_account_held_out_is_not_serviceable():
    assert serviceable("ok", breaker_held_out=False) is True
    assert serviceable("ok", breaker_held_out=True) is False


@pytest.mark.parametrize("state", ["", "OK", "not-a-state", "none"])
def test_unrecognised_state_raises_instead_of_defaulting_to_serviceable(state):
    """A new state must fail loudly, not inherit "serviceable"."""
    with pytest.raises(ValueError, match="unknown account_health.state"):
        serviceable(state, breaker_held_out=False)


def test_the_literal_unknown_probe_result_is_a_known_state():
    """classify() really returns "unknown"; it is inconclusive, not unlistable."""
    assert serviceable("unknown", breaker_held_out=False) is True
    assert serviceable("unknown", breaker_held_out=True) is False


@pytest.mark.parametrize("tier", ["free", "plus", "pro"])
def test_every_real_tier_is_a_probe_target(tier):
    assert probe_target(tier) is True


def test_free_is_a_probe_target_even_though_public_health_skips_it_today():
    """public_health.py:79-84 filters to Plus/Pro; this is the closed blind spot."""
    assert probe_target("free") is True


@pytest.mark.parametrize("tier", ["guest", "", "PLUS", "off"])
def test_unrecognised_tier_raises(tier):
    with pytest.raises(ValueError, match="unknown account tier"):
        probe_target(tier)
