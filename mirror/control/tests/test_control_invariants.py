"""控制面分配器不变量 — hypothesis 属性测试。

测试 capacity.category_view() 与底层 pool_leases 的一致性，
以及 select() 在候选集已满时正确拒绝分配。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'mirror/control'))

from mirror_control import capacity as seats
from mirror_control.db import Db

AT = 2_000_000_000   # 2033-05-18 — far enough in the future that leases don't expire


def _make_db(tmp_path):
    db = Db(Path(tmp_path) / 'c.db')
    db.migrate()
    return db


def _add_account(db, account_id='acc-1', tier='plus'):
    from mirror_control import accounts
    db.write_now(lambda c: accounts.add_on(
        c, account_id, tier=tier, purpose='paid', status='active'))
    from mirror_control.identity import virtual_profile
    profile = virtual_profile(account_id, 'UTC')
    db.write_now(lambda c: c.execute(
        'UPDATE accounts SET client_profile=? WHERE account_id=?',
        (profile.as_json(), account_id)))
    db.write_now(lambda c: accounts.put_credentials_on(
        c, account_id, session_token='synthetic'))
    db.write_now(lambda c: (
        c.execute("INSERT OR IGNORE INTO egress(egress_id,url,state,created_at,exit_ip,timezone)"
                  " VALUES ('g-fx','socks5h://proxy.test:1080','active',0,'1.2.3.4','UTC')"),
        c.execute("UPDATE accounts SET slot_id='fx-vm',egress_id='g-fx',"
                  "slot_state='ready',client_egress_id='g-fx' WHERE account_id=?", (account_id,)),
        c.execute("INSERT OR REPLACE INTO account_health(account_id,state,checked_at,next_due_at)"
                  " VALUES (?,'ok',?,?)", (account_id, AT, AT + 7200)),
    ))
    db.write_now(lambda c: c.execute(
        "INSERT OR IGNORE INTO commerce_policies(account_id,pool_policy,updated_at)"
        " VALUES (?,?,?)", (account_id, 'shared_5', AT)))


def _active_pool_count(db, account_id):
    return db.read_now(lambda c: c.execute(
        "SELECT COUNT(*) FROM pool_leases WHERE account_id=? AND released_at IS NULL",
        (account_id,)).fetchone()[0])


def _direct_occupy(db, account_id='acc-1', request_id='r1'):
    """Write a pool_lease row respecting the per-account capacity cap."""
    import secrets
    cap = seats.capacity_of('shared_5')
    if _active_pool_count(db, account_id) >= cap:
        return None
    lease_id = secrets.token_urlsafe(16)
    seat = f'p-{secrets.token_hex(4)}'
    try:
        db.write_now(lambda c: c.execute(
            "INSERT INTO pool_leases(lease_id,site,account_id,request_id,seat,created_at,expires_at)"
            " VALUES (?,?,?,?,?,?,?)",
            (lease_id, 'public', account_id, request_id, seat, AT, AT + 1800)))
        return lease_id
    except Exception:
        return None


def _release(db, lease_id):
    db.write_now(lambda c: c.execute(
        "UPDATE pool_leases SET released_at=? WHERE lease_id=? AND released_at IS NULL",
        (AT + 1, lease_id)))


def _store(c):
    from mirror_control import pool_store
    return pool_store.SqliteStore(c, include_public=True, now=lambda: AT)


# ---------------------------------------------------------------------------
# I1: category_view occupied matches pool_leases count after mixed ops
# ---------------------------------------------------------------------------

@settings(max_examples=200, deadline=15_000,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(ops=st.lists(st.booleans(), min_size=1, max_size=8))
def test_i1_category_view_matches_pool_leases(ops):
    """I1: category_view.occupied 与 pool_leases 实际活跃数一致。"""
    with tempfile.TemporaryDirectory() as td:
        db = _make_db(td)
        _add_account(db)
        held = []
        for i, acquire in enumerate(ops):
            if acquire:
                lid = _direct_occupy(db, request_id=f'r{i}')
                if lid:
                    held.append(lid)
            elif held:
                _release(db, held.pop(0))

        view = db.read_now(lambda c: seats.category_view(
            _store(c).accounts(), reserve=0))
        actual = _active_pool_count(db, 'acc-1')
        view_occupied = sum(v.occupied for v in view.values())
        assert view_occupied == actual, (
            f"I1 violated: category_view says {view_occupied} occupied, "
            f"pool_leases has {actual}")


# ---------------------------------------------------------------------------
# I2: select() returns None when all candidates are at capacity
# ---------------------------------------------------------------------------

@settings(max_examples=100, deadline=15_000,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(extra=st.integers(min_value=1, max_value=3))
def test_i2_select_returns_none_when_at_capacity(extra):
    """I2: capacity.select() 在账号满员时返回 None。"""
    cap = seats.capacity_of('shared_5')
    with tempfile.TemporaryDirectory() as td:
        db = _make_db(td)
        _add_account(db)
        for i in range(cap):
            _direct_occupy(db, request_id=f'fill{i}')
        candidates = db.read_now(lambda c: _store(c).accounts())
        result = seats.select(candidates, reserve=0)
        assert result is None, (
            f"I2 violated: select() returned {result!r} when all candidates at capacity")


# ---------------------------------------------------------------------------
# I3: released lease does not reappear in occupied count
# ---------------------------------------------------------------------------

@settings(max_examples=150, deadline=10_000,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(n=st.integers(min_value=1, max_value=3))
def test_i3_released_lease_not_in_occupied(n):
    """I3: 释放后的 lease 不计入 category_view.occupied。"""
    with tempfile.TemporaryDirectory() as td:
        db = _make_db(td)
        _add_account(db)
        lids = [_direct_occupy(db, request_id=f'r{i}') for i in range(n)]
        lids = [l for l in lids if l]
        for lid in lids:
            _release(db, lid)
        view = db.read_now(lambda c: seats.category_view(
            _store(c).accounts(), reserve=0))
        view_occupied = sum(v.occupied for v in view.values())
        assert view_occupied == 0, (
            f"I3 violated: after releasing {len(lids)} leases, "
            f"view still shows {view_occupied} occupied")
