"""Current commercial periods use PRICING.md; custom legacy periods keep a bounded fallback."""
import pytest


def _retention_days():
    """Resolve the spec function, or fail the calling test if it is absent.

    Deferred import on purpose: an import at module scope would turn "not
    implemented yet" into a collection error that takes the whole test session
    down with it.
    """
    from utils import seed_lifecycle

    fn = getattr(seed_lifecycle, "retention_days", None)
    if fn is None:
        pytest.fail(
            "utils.seed_lifecycle.retention_days is not implemented yet. "
            "Spec: docs/ALGORITHM_POOL.md 5.1, "
            "retention_days(sub_days) = min(floor(sub_days / 7), 15). "
            "W1-D expects this file to stay red until wave 2."
        )
    return fn


def test_one_day_subscription_releases_immediately():
    """§5.1 table row 1: 1 day -> 0 days, no grace and no holding state (invariant 4)."""
    days = _retention_days()(1)
    assert days == 0
    # 0.0 and False both compare equal to 0; a retention is a whole number of days.
    assert isinstance(days, int), "retention must be whole days, not a float or bool"


def test_one_week_subscription_gets_one_grace_day():
    """§5.1 table row 2: 7 days -> floor(7 / 7) = 1 day."""
    assert _retention_days()(7) == 1


def test_thirty_day_subscription_gets_three_days():
    """§5.1 table row 3: 30 days -> 3 retention days under the approved launch terms."""
    assert _retention_days()(30) == 3


def test_year_subscription_hits_the_fifteen_day_cap():
    """§5.1 row 5: 365 days -> 15, not the bare floor(365 / 7) = 52.

    The cap is this row's whole point: uncapped, a yearly subscriber's seat would
    sit unsellable for nearly two months (§5.1 rationale, G3).
    """
    assert 365 // 7 == 52, "premise: the uncapped formula would return 52"
    assert _retention_days()(365) == 15


def test_cap_engages_exactly_at_a_105_day_subscription():
    """§5.1: the cap starts biting at 105 days, where floor(105 / 7) first reaches 15.

    90 days uses the launch policy (6); 104 days is the last period
    the bare formula computes (14); 105 is the first clamped one (15). 112 days is
    past the threshold -- the bare formula reads 16 there -- so this test observes
    the clamp itself, not merely agreement at the boundary where both forms meet.
    """
    retention_days = _retention_days()
    assert retention_days(90) == 6
    assert retention_days(104) == 14
    assert retention_days(105) == 15
    assert retention_days(112) == 15, "past the threshold the cap must bite (bare: 16)"


def test_retention_is_derived_from_the_current_period_not_accumulated():
    """Invariant 3: a derived value, recomputed per period, never accumulated.

    A pure function cannot be asked about the renewal path (decision 8: the seat
    returns to the same account, the period extends from the original expiry date).
    It can be asked the two things accumulation would break: the same period always
    yields the same number, and an earlier call never lengthens a later one.
    """
    retention_days = _retention_days()
    assert retention_days(30) == retention_days(30) == 3
    assert retention_days(365) == 15
    assert retention_days(30) == 3  # the year-long cap leaves no residue
    assert retention_days(7) == 1  # nor does the 30-day value
