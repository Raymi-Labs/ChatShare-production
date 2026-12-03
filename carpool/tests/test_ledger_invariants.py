"""账本不变量 — hypothesis 属性测试。

验证任意一组操作序列结束后，以下不变量必须成立：
I1. 任何账号的活跃租约数 ≤ SEATS_PER_ACCOUNT
I2. 释放后的 lease_id 不会重新变成 active
I3. 同一访客同一档位最多持有一个活跃租约
I4. capacity_on() 的 free 计数与 pb_leases 实际活跃数一致
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'carpool'))

from carpool.db import Db
from carpool.offers import sync_on

from carpool import public_benefit as pb

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _make_db(tmp_path):
    db = Db(Path(tmp_path) / 't.db')
    db.migrate()
    db.write_now(sync_on)
    return db


def _add_account(db, account_id='acc-1', tier='plus', at=1_767_225_600):
    from carpool.identity import virtual_profile

    from carpool import accounts
    db.write_now(lambda c: accounts.add_on(c, account_id, tier=tier,
                                            purpose='paid', status='active'))
    profile = virtual_profile(account_id, 'UTC')
    db.write_now(lambda c: c.execute(
        'UPDATE accounts SET client_profile=? WHERE account_id=?',
        (profile.as_json(), account_id)))
    db.write_now(lambda c: accounts.put_credentials_on(
        c, account_id, session_token='synthetic'))
    db.write_now(lambda c: c.execute(
        "INSERT INTO account_health(account_id,state,checked_at,next_due_at)"
        " VALUES (?,'ok',?,?) ON CONFLICT(account_id) DO UPDATE SET"
        " state='ok',checked_at=excluded.checked_at,"
        "next_due_at=excluded.next_due_at",
        (account_id, at, at + 7200)))


def _visitor(db, at):
    return db.write_now(lambda c: pb.create_visitor_on(c, at))


def _acquire(db, token, tier='plus', at=1_767_225_600):
    try:
        return db.write_now(lambda c: pb.acquire_on(c, token, tier, at,
                                                     queue_enabled=False))
    except Exception:
        return None


def _release(db, token, lease_id, at):
    db.write_now(lambda c: pb.release_on(c, token, lease_id, at))


def _active_count(db, account_id):
    return db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) FROM pb_leases"
        " WHERE account_id=? AND released_at IS NULL",
        (account_id,)).fetchone()[0])


# ---------------------------------------------------------------------------
# I1: occupancy never exceeds per-account cap
# ---------------------------------------------------------------------------

@settings(max_examples=200, deadline=10_000,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(n_visitors=st.integers(min_value=1, max_value=pb.SEATS_PER_ACCOUNT + 3))
def test_i1_occupancy_never_exceeds_cap(n_visitors):
    at = 1_767_225_600
    with tempfile.TemporaryDirectory() as td:
        db = _make_db(td)
        _add_account(db, 'acc-1', at=at)
        for _ in range(n_visitors):
            token = _visitor(db, at)
            _acquire(db, token, at=at)
        count = _active_count(db, 'acc-1')
        assert count <= pb.SEATS_PER_ACCOUNT, (
            f"I1 violated: {count} active leases > cap {pb.SEATS_PER_ACCOUNT}")
        db.close()


# ---------------------------------------------------------------------------
# I2: released lease_id never becomes active again
# ---------------------------------------------------------------------------

@settings(max_examples=200, deadline=10_000,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(n=st.integers(min_value=1, max_value=pb.SEATS_PER_ACCOUNT))
def test_i2_released_lease_never_reactivates(n):
    at = 1_767_225_600
    with tempfile.TemporaryDirectory() as td:
        db = _make_db(td)
        _add_account(db, 'acc-1', at=at)
        released = set()
        for i in range(n):
            token = _visitor(db, at)
            lease = _acquire(db, token, at=at)
            if lease:
                _release(db, token, lease.lease_id, at + i * 10)
                released.add(lease.lease_id)
                # re-acquire with a fresh visitor; must not resurrect same id
                token2 = _visitor(db, at + i * 10 + 1)
                _acquire(db, token2, at=at + i * 10 + 1)
        active_ids = set(r[0] for r in db.read_now(lambda c: c.execute(
            "SELECT lease_id FROM pb_leases WHERE released_at IS NULL").fetchall()))
        overlap = released & active_ids
        assert not overlap, f"I2 violated: released leases reappeared: {overlap}"
        db.close()


# ---------------------------------------------------------------------------
# I3: same visitor cannot hold two leases on same tier simultaneously
# ---------------------------------------------------------------------------

@settings(max_examples=200, deadline=10_000,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(n_attempts=st.integers(min_value=2, max_value=5))
def test_i3_one_seat_per_visitor_per_tier(n_attempts):
    at = 1_767_225_600
    with tempfile.TemporaryDirectory() as td:
        db = _make_db(td)
        _add_account(db, 'acc-1', at=at)
        token = _visitor(db, at)
        for _ in range(n_attempts):
            _acquire(db, token, 'plus', at=at)
        count = db.read_now(lambda c: c.execute(
            "SELECT COUNT(*) FROM pb_leases"
            " WHERE visitor_hash=? AND tier='plus' AND released_at IS NULL",
            (pb._digest(token),)).fetchone()[0])
        assert count <= 1, (
            f"I3 violated: visitor holds {count} concurrent plus leases")
        db.close()


# ---------------------------------------------------------------------------
# I4: capacity_on totals match sum of active leases
# ---------------------------------------------------------------------------

@settings(max_examples=200, deadline=15_000,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(ops=st.lists(st.booleans(), min_size=1, max_size=8))
def test_i4_capacity_totals_match_lease_table(ops):
    at = 1_767_225_600
    with tempfile.TemporaryDirectory() as td:
        db = _make_db(td)
        _add_account(db, 'acc-1', at=at)
        held = []
        for i, acquire in enumerate(ops):
            if acquire:
                token = _visitor(db, at + i)
                lease = _acquire(db, token, at=at + i)
                if lease:
                    held.append((token, lease.lease_id))
            elif held:
                token, lid = held.pop(0)
                _release(db, token, lid, at + i)
        cap = db.read_now(lambda c: pb.capacity_on(c, at + len(ops)))
        actual_occupied = _active_count(db, 'acc-1')
        plus_cap = cap.get('plus', {})
        reported_free = plus_cap.get('free', 0)
        reported_total = plus_cap.get('total', 0)
        assert reported_total - reported_free == actual_occupied, (
            f"I4 violated: capacity says {reported_total - reported_free}"
            f" occupied but pb_leases has {actual_occupied}")
        db.close()
