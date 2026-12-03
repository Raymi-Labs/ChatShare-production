"""Capacity model and deterministic allocation (A1 / §3 / §4.2).

Pure-function tests: no database, no IO, no fixtures. They pin the arithmetic
from POOL_UNIFICATION_FINAL.md §3 and the ordering rule from §4.2.
"""
from __future__ import annotations

import itertools

import pytest

from mirror_control import capacity, commerce
from mirror_control.capacity import Candidate


def test_capacity_of_matches_the_commercial_inventory_mapping():
    assert capacity.capacity_of("shared_5") == 5
    assert capacity.capacity_of("shared_3") == 3
    assert capacity.capacity_of("exclusive") == 1
    # The guard against a drifted copy: capacity.py must not invent its own
    # seat counts while commerce.LIMITS is the commercial source of truth.
    assert {policy: capacity.capacity_of(policy) for policy in commerce.LIMITS} == commerce.LIMITS


def test_capacity_of_rejects_unknown_policy_instead_of_defaulting():
    with pytest.raises(ValueError, match="pool_policy"):
        capacity.capacity_of("shared_7")
    # 'unassigned' exists in commerce_policies but is not a commercial policy;
    # it has no seat count and must not be guessed as 0.
    with pytest.raises(ValueError, match="pool_policy"):
        capacity.capacity_of("unassigned")


def test_a1_twenty_one_users_over_five_five_seat_cars():
    # A1: four full cars (5 people each) and one car with 1 person.
    total = 5 * 5
    occupied = 4 * 5 + 1
    assert capacity.view(total, occupied, reserve=1).borrowable == 3
    assert capacity.view(total, occupied, reserve=0).borrowable == 4

    # The same result when the cars are evaluated one by one: full cars have
    # B == 0 and the one-person car contributes all three (or four) seats.
    cars = [capacity.view(5, 5, reserve=1) for _ in range(4)]
    cars.append(capacity.view(5, 1, reserve=1))
    assert sum(car.borrowable for car in cars) == 3


def test_borrowable_is_never_negative():
    # Includes reserve > capacity, where only the specified max(0, ...)
    # clamp can keep the result non-negative.
    for cap in range(0, 8):
        for occupied in range(0, cap + 1):
            for reserve in range(0, cap + 3):
                assert capacity.view(cap, occupied, reserve).borrowable >= 0


def test_oversubscription_is_refused_instead_of_returning_a_negative():
    # occupied > capacity means the ledger already oversold (I5). Returning
    # borrowable == 0 would hide that and let allocation continue on top of it.
    with pytest.raises(ValueError, match="exceeds capacity"):
        capacity.view(5, 6, reserve=0)


@pytest.mark.parametrize(
    "capacity_value, occupied, reserve",
    [(-1, 0, 0), (0, -1, 0), (0, 0, -1)],
)
def test_negative_inputs_are_refused(capacity_value, occupied, reserve):
    with pytest.raises(ValueError, match="must be >= 0"):
        capacity.view(capacity_value, occupied, reserve)


def _three_equal_candidates():
    return [
        Candidate(account_id="acc-b", capacity=5, occupied=2),
        Candidate(account_id="acc-a", capacity=5, occupied=2),
        Candidate(account_id="acc-c", capacity=5, occupied=5),
    ]


def test_selection_is_independent_of_input_order():
    expected = capacity.select(_three_equal_candidates())
    for ordering in itertools.permutations(_three_equal_candidates()):
        assert capacity.select(ordering) == expected


def test_tie_breaks_on_lexicographically_smallest_account_id():
    tied = [
        Candidate(account_id="acc-z", capacity=5, occupied=2),
        Candidate(account_id="acc-a", capacity=5, occupied=2),
        Candidate(account_id="acc-m", capacity=5, occupied=2),
    ]
    assert capacity.select(tied) == "acc-a"
    assert capacity.select(list(reversed(tied))) == "acc-a"


def test_unhealthy_and_exhausted_accounts_are_skipped():
    candidates = [
        # Most free seats, but it must not receive a new lease.
        Candidate(account_id="broken", capacity=5, occupied=0, healthy=False),
        # No borrowable capacity left.
        Candidate(account_id="full", capacity=5, occupied=5),
        Candidate(account_id="usable", capacity=5, occupied=3),
    ]
    assert capacity.select(candidates) == "usable"


def test_returns_none_when_nothing_is_available():
    assert capacity.select([]) is None
    assert capacity.select([
        Candidate(account_id="full", capacity=5, occupied=5),
        Candidate(account_id="broken", capacity=5, occupied=0, healthy=False),
    ]) is None


def test_reserve_can_remove_the_last_seat_from_allocation():
    last_seat = [Candidate(account_id="last-seat", capacity=5, occupied=4)]
    assert capacity.select(last_seat, reserve=0) == "last-seat"
    assert capacity.select(last_seat, reserve=1) is None
    # «R = 1» is the documented default (§3.3).
    assert capacity.select(last_seat) is None


def test_one_reserve_per_category_not_per_account():
    """预留水位是"每个大类一个"，不是"每个号一个"。

    5 个号各空 1 席：每号留 1 → 一个也借不到；每类留 1 → 能借 4 个。
    这条口径是用户 2026-11-20 明确纠正的。
    """
    five = [Candidate(account_id=f"acc-{i}", capacity=5, occupied=4,
                      category="plus:5") for i in range(5)]
    assert capacity.category_view(five).__getitem__("plus:5").borrowable == 4
    assert capacity.select(five) is not None

    # 借走 4 个之后，该类只剩 1 个空闲，正好等于水位。
    exhausted = [Candidate(account_id=f"acc-{i}", capacity=5,
                           occupied=4 if i == 0 else 5,
                           category="plus:5") for i in range(5)]
    assert capacity.select(exhausted) is None


def test_each_category_keeps_its_own_reserve():
    """Plus 5 人车和 Pro 5 人车是两个大类，各自留一个。"""
    two = [Candidate("plus-seat", 5, 4, category="plus:5"),
           Candidate("pro-seat", 5, 4, category="pro:5")]
    views = capacity.category_view(two)
    assert views["plus:5"].borrowable == 0
    assert views["pro:5"].borrowable == 0
    assert capacity.select(two) is None


def test_unhealthy_accounts_do_not_contribute_to_category_sums():
    """死号既不能拿新租约，也不该把大类的容量报大。

    生产上出现过四个死号让 `plus:public` 显示 `C=20 B=19` 的假可借余额；
    健康判断只放在 `select()` 里太晚，`category_view` 必须先剔除它们。
    """
    candidates = [
        Candidate(account_id="dead-1", capacity=5, occupied=0, healthy=False,
                  category="plus:5"),
        Candidate(account_id="dead-2", capacity=5, occupied=0, healthy=False,
                  category="plus:5"),
        Candidate(account_id="live", capacity=5, occupied=4, category="plus:5"),
    ]
    views = capacity.category_view(candidates)
    assert views["plus:5"].capacity == 5
    assert views["plus:5"].occupied == 4
    # 唯一的活号只剩水位，所以这一类一个也借不出。
    assert views["plus:5"].borrowable == 0
    assert capacity.select(candidates) is None

    # 一整个大类都是死号时，它不应该出现在视图里。
    assert capacity.category_view(candidates[:2]) == {}
