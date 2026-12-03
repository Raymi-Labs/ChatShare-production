"""Targeted mutation probes for the control-plane allocator (capacity.select).

Covers the four highest-risk mutations in capacity.py:
M1: free > 0 → free >= 0 (would allocate a full account)
M2: borrowable > 0 → borrowable >= 0 (would ignore reserve)
M3: healthy check inverted (would allocate unhealthy accounts)
M4: argmax(-free) → argmin(-free) (would pick the most-loaded account)
"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'mirror/control'))

from mirror_control import capacity as seats


def _make_candidate(account_id, capacity, occupied, healthy=True):
    return seats.Candidate(
        account_id=account_id,
        capacity=capacity,
        occupied=occupied,
        healthy=healthy,
        category=f'plus:{capacity}',
    )


# ---------------------------------------------------------------------------
# M1: full account must not be selected (free > 0 boundary)
# ---------------------------------------------------------------------------

def test_m1_full_account_not_selected():
    """M1: when occupied == capacity, free == 0, account must not be selected."""
    cap = seats.capacity_of('shared_5')
    full = _make_candidate('full', cap, cap)        # occupied == capacity
    partial = _make_candidate('partial', cap, cap - 1)  # one seat free
    result = seats.select([full, partial], reserve=0)
    assert result == 'partial', f"M1: expected 'partial', got {result!r}"


def test_m1_all_full_returns_none():
    """M1: when all candidates are full, select returns None."""
    cap = seats.capacity_of('shared_5')
    result = seats.select([
        _make_candidate('a', cap, cap),
        _make_candidate('b', cap, cap),
    ], reserve=0)
    assert result is None, f"M1: expected None for all-full candidates, got {result!r}"


# ---------------------------------------------------------------------------
# M2: reserve must prevent lending when category is too tight
# ---------------------------------------------------------------------------

def test_m2_reserve_blocks_lending():
    """M2: with reserve=1 and only 1 seat free, the category must not lend."""
    cap = seats.capacity_of('shared_5')
    candidate = _make_candidate('a', cap, cap - 1)  # exactly 1 free
    result = seats.select([candidate], reserve=1)
    assert result is None, (
        f"M2: expected None with reserve=1 and 1 free seat, got {result!r}")


def test_m2_reserve_allows_lending_when_enough_free():
    """M2: with reserve=1 and 2 seats free, lending must succeed."""
    cap = seats.capacity_of('shared_5')
    candidate = _make_candidate('a', cap, cap - 2)  # 2 free
    result = seats.select([candidate], reserve=1)
    assert result == 'a', (
        f"M2: expected 'a' with 2 free seats and reserve=1, got {result!r}")


# ---------------------------------------------------------------------------
# M3: unhealthy accounts must never be selected
# ---------------------------------------------------------------------------

def test_m3_unhealthy_account_skipped():
    """M3: an unhealthy account must not be selected even when it has free seats."""
    cap = seats.capacity_of('shared_5')
    sick = _make_candidate('sick', cap, 0, healthy=False)   # lots of free seats but sick
    well = _make_candidate('well', cap, cap - 1, healthy=True)  # one free, healthy
    result = seats.select([sick, well], reserve=0)
    assert result == 'well', (
        f"M3: expected 'well', but got {result!r} (unhealthy account was selected)")


def test_m3_all_unhealthy_returns_none():
    """M3: if all accounts are unhealthy, select must return None."""
    cap = seats.capacity_of('shared_5')
    result = seats.select([
        _make_candidate('a', cap, 0, healthy=False),
        _make_candidate('b', cap, 0, healthy=False),
    ], reserve=0)
    assert result is None, f"M3: expected None for all-unhealthy, got {result!r}"


# ---------------------------------------------------------------------------
# M4: load-balancing must pick the account with the MOST free seats
# ---------------------------------------------------------------------------

def test_m4_picks_most_free_not_least():
    """M4: select picks argmax(free seats), not argmin."""
    cap = seats.capacity_of('shared_5')
    light = _make_candidate('light', cap, 1)      # 4 free
    heavy = _make_candidate('heavy', cap, cap - 1) # 1 free
    result = seats.select([light, heavy], reserve=0)
    assert result == 'light', (
        f"M4: expected 'light' (most free), got {result!r}")


def test_m4_tie_breaks_by_account_id():
    """M4: when free seats are equal, tie-breaks deterministically by account_id."""
    cap = seats.capacity_of('shared_5')
    occ = cap // 2
    a = _make_candidate('aaa', cap, occ)
    b = _make_candidate('bbb', cap, occ)
    result = seats.select([b, a], reserve=0)
    # Both have same free seats; must always pick the same one regardless of input order
    result2 = seats.select([a, b], reserve=0)
    assert result == result2, (
        f"M4: tie-break is not deterministic: [{b,a}]→{result!r}, [{a,b}]→{result2!r}")
