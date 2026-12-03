"""Targeted mutation probes for the allocation logic.

Each test verifies that a specific critical behavior in public_benefit.py holds,
providing evidence that the boundary conditions are actually tested. This is a
lightweight alternative to full mutation testing (which is too slow for CI).

The tests are named M1–M4 after the mutation classes they cover.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'carpool'))

import pytest
from carpool.db import Db
from carpool.errors import Denied, SoldOut
from carpool.offers import sync_on

from carpool import public_benefit as pb

# import conftest helpers that set up a fully routed account
sys.path.insert(0, str(ROOT / 'carpool/tests'))
from conftest import add_public_account


# Use a fixed timestamp well ahead of real clock so health freshness checks
# (checked_at > now - HEALTH_MAX_AGE) always pass without depending on wall time.
def _setup(td):
    """Create a fresh db with one routed public account. AT is taken at call time
    so health freshness (checked_at <= now) always holds regardless of when in
    the test suite this runs."""
    import time
    at = int(time.time())
    db = Db(Path(td) / 't.db')
    db.migrate()
    db.write_now(sync_on)
    add_public_account(db, 'acc-1', tier='plus', at=at)
    db._test_at = at   # stash for callers
    return db


def _visitor(db):
    return db.write_now(lambda c: pb.create_visitor_on(c, db._test_at))


def _acquire(db, token):
    return db.write_now(lambda c: pb.acquire_on(c, token, 'plus', db._test_at, queue_enabled=False))


# ---------------------------------------------------------------------------
# M1: < vs <= in capacity check — real code must refuse (cap+1)th request
# ---------------------------------------------------------------------------

def test_m1_capacity_boundary_is_strict():
    """M1: the (cap+1)th acquire must fail; cap acquires must succeed.

    This covers the mutation: < → <= in
      occupied.get(r['account_id'], 0) < SEATS_PER_ACCOUNT
    If <= were used, one extra seat would be granted silently.
    """
    cap = pb.SEATS_PER_ACCOUNT
    with tempfile.TemporaryDirectory() as td:
        db = _setup(td)
        # fill to cap
        for _ in range(cap):
            token = _visitor(db)
            _acquire(db, token)

        count = db.read_now(lambda c: c.execute(
            "SELECT COUNT(*) FROM pb_leases WHERE released_at IS NULL").fetchone()[0])
        assert count == cap, f"expected {cap} leases, got {count}"

        # the (cap+1)th must be rejected
        extra = _visitor(db)
        with pytest.raises(SoldOut):
            _acquire(db, extra)


# ---------------------------------------------------------------------------
# M2: sweep boundary — lease must expire at activity_at + IDLE_SECONDS
# ---------------------------------------------------------------------------

def test_m2_sweep_boundary():
    """M2: lease is active 1 second before IDLE_SECONDS, gone at IDLE_SECONDS.

    Covers the mutation: <= → < in sweep_on's WHERE clause.
    If < were used, the lease would be swept one second too early.
    """
    with tempfile.TemporaryDirectory() as td:
        db = _setup(td)
        token = _visitor(db)
        lease = _acquire(db, token)
        lid = lease.lease_id

        # one second before the threshold: lease must still be active
        db.write_now(lambda c: pb.sweep_on(c, db._test_at + pb.IDLE_SECONDS - 1))
        active = db.read_now(lambda c: c.execute(
            "SELECT COUNT(*) FROM pb_leases WHERE lease_id=? AND released_at IS NULL",
            (lid,)).fetchone()[0])
        assert active == 1, (
            f"M2: lease swept too early at IDLE_SECONDS-1 "
            f"(activity_at={db._test_at}, idle={pb.IDLE_SECONDS})")

        # at exactly the threshold: lease must be swept
        db.write_now(lambda c: pb.sweep_on(c, db._test_at + pb.IDLE_SECONDS))
        active = db.read_now(lambda c: c.execute(
            "SELECT COUNT(*) FROM pb_leases WHERE lease_id=? AND released_at IS NULL",
            (lid,)).fetchone()[0])
        assert active == 0, (
            f"M2: lease NOT swept at exactly IDLE_SECONDS "
            f"(activity_at={db._test_at}, idle={pb.IDLE_SECONDS})")


# ---------------------------------------------------------------------------
# M3: health gate — unhealthy account must never be allocated
# ---------------------------------------------------------------------------

def test_m3_unhealthy_account_blocked():
    """M3: session_dead account must not be allocated.

    Covers the mutation: `in fresh` → `not in fresh` or negating the health check.
    """
    with tempfile.TemporaryDirectory() as td:
        db = _setup(td)
        db.write_now(lambda c: c.execute(
            "UPDATE account_health SET state='session_dead' WHERE account_id='acc-1'"))
        token = _visitor(db)
        with pytest.raises((SoldOut, Denied)):
            _acquire(db, token)


# ---------------------------------------------------------------------------
# M4: release ownership — different visitor must not release another's lease
# ---------------------------------------------------------------------------

def test_m4_release_requires_owner():
    """M4: release must be rejected if the visitor does not own the lease.

    Covers the mutation: AND → OR in the visitor_hash check in release_on.
    """
    with tempfile.TemporaryDirectory() as td:
        db = _setup(td)
        token_a = _visitor(db)
        token_b = _visitor(db)
        lease = _acquire(db, token_a)

        # token_b must NOT release token_a's lease
        released = db.write_now(lambda c: pb.release_on(c, token_b, lease.lease_id, db._test_at))
        assert not released, "M4: different visitor released another's lease"

        # token_a CAN release its own lease
        released = db.write_now(lambda c: pb.release_on(c, token_a, lease.lease_id, db._test_at))
        assert released, "M4: owner could not release own lease"
