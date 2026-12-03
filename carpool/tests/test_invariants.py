from __future__ import annotations

import sys
import tempfile
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'mirror' / 'control'))

from carpool.db import Db
from carpool.errors import Denied, SoldOut
from carpool.offers import sync_on
from mirror_control import access as ctrl_access
from mirror_control import commerce as ctrl_commerce
from mirror_control.db import Db as ControlDb

from carpool import clock
from carpool import public_benefit as pb
from tests.conftest import add_public_account


def _make_db(tmp):
    db = Db(Path(tmp) / 't.db')
    db.migrate()
    db.write_now(sync_on)
    return db


def _make_control_db(tmp):
    db = ControlDb(Path(tmp) / 'mirror.sqlite3')
    db.migrate()
    return db


def _add_control_account(db, account_id='acc-1', pool_policy='shared_5', at=None):
    from mirror_control import accounts
    from mirror_control import clock as mclk
    from mirror_control import slot_observability as snapshots
    from mirror_control.identity import virtual_profile
    if at is None:
        at = mclk.now()

    db.write_now(lambda c: accounts.add_on(
        c, account_id, tier='plus', purpose='paid', status='active'))
    profile = virtual_profile(account_id, 'UTC')
    db.write_now(lambda c: c.execute(
        'UPDATE accounts SET client_profile=? WHERE account_id=?',
        (profile.as_json(), account_id)))
    db.write_now(lambda c: accounts.put_credentials_on(
        c, account_id, session_token='synthetic'))

    def _route(c):
        c.execute(
            "INSERT OR IGNORE INTO egress"
            "(egress_id,url,state,created_at,exit_ip,timezone)"
            " VALUES ('g-slot','socks5h://proxy.test:1080','active',0,'192.0.2.1','UTC')")
        c.execute(
            "UPDATE accounts SET slot_id='fixture-vm',egress_id='g-slot'"
            " WHERE account_id=?", (account_id,))
        data = snapshots.normalize(
            {'id': 'fixture-vm', 'status': 'running',
             'schedulable': True, 'timezone': 'UTC'},
            proxy={'exit_ip': '192.0.2.1', 'timezone': 'UTC'})
        snapshots.save_on(c, data, at, egress_id='g-slot',
                          tiers=['free', 'plus', 'pro'], chrome_ready=True)
        c.execute(
            "UPDATE accounts SET slot_state='ready',client_egress_id=egress_id"
            " WHERE account_id=?", (account_id,))

    db.write_now(_route)
    db.write_now(lambda c: ctrl_commerce.set_policy_on(
        c, account_id, pool_policy, at))


def _visitor(db, at):
    return db.write_now(lambda c: pb.create_visitor_on(c, at))


def _acquire(db, token, tier='plus', at=None):
    if at is None:
        at = clock.now()
    try:
        return db.write_now(lambda c: pb.acquire_on(
            c, token, tier, at, queue_enabled=False))
    except (SoldOut, Denied):
        return None


def _active_lease_count(db, account_id):
    return db.read_now(lambda c: c.execute(
        'SELECT COUNT(*) FROM pb_leases'
        ' WHERE account_id=? AND released_at IS NULL',
        (account_id,)).fetchone()[0])


# ---------------------------------------------------------------------------
# PB-I1: 任意账号未释放租约数 ≤ SEATS_PER_ACCOUNT
# ---------------------------------------------------------------------------

@settings(max_examples=100, deadline=15_000,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(n=st.integers(min_value=1, max_value=pb.SEATS_PER_ACCOUNT + 4))
def test_pb_i1_seat_count_never_exceeds_capacity(n):
    at = clock.now()
    with tempfile.TemporaryDirectory() as td:
        db = _make_db(td)
        add_public_account(db, 'acc-1', at=at)
        for i in range(n):
            token = _visitor(db, at + i)
            _acquire(db, token, at=at + i)
        count = _active_lease_count(db, 'acc-1')
        assert count <= pb.SEATS_PER_ACCOUNT, (
            f"PB-I1 violated: {count} active leases > cap {pb.SEATS_PER_ACCOUNT}")
        db.close()


# ---------------------------------------------------------------------------
# PB-I2: 同一访客同一档位最多持有一个未释放租约（pb_one_tier 约束）
# ---------------------------------------------------------------------------

@settings(max_examples=100, deadline=15_000,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(n=st.integers(min_value=2, max_value=6))
def test_pb_i2_one_active_lease_per_visitor_per_tier(n):
    at = clock.now()
    with tempfile.TemporaryDirectory() as td:
        db = _make_db(td)
        add_public_account(db, 'acc-1', at=at)
        token = _visitor(db, at)
        for i in range(n):
            _acquire(db, token, 'plus', at=at + i)
        digest = pb._digest(token)
        count = db.read_now(lambda c: c.execute(
            'SELECT COUNT(*) FROM pb_leases'
            ' WHERE visitor_hash=? AND tier=? AND released_at IS NULL',
            (digest, 'plus')).fetchone()[0])
        assert count <= 1, (
            f"PB-I2 violated: visitor holds {count} concurrent plus leases")
        db.close()


# ---------------------------------------------------------------------------
# PB-I3a: acquire_on 成功后 lease 数量恰好 +1
# PB-I3b: acquire_on 失败（SoldOut/Denied）时 lease 数量不变
# ---------------------------------------------------------------------------

@settings(max_examples=100, deadline=15_000,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(n=st.integers(min_value=1, max_value=pb.SEATS_PER_ACCOUNT))
def test_pb_i3a_success_increments_count_by_one(n):
    at = clock.now()
    with tempfile.TemporaryDirectory() as td:
        db = _make_db(td)
        add_public_account(db, 'acc-1', at=at)
        for i in range(n):
            token = _visitor(db, at + i)
            before = _active_lease_count(db, 'acc-1')
            lease = _acquire(db, token, at=at + i)
            after = _active_lease_count(db, 'acc-1')
            if lease is not None:
                assert after == before + 1, (
                    f"PB-I3a violated: success but count {before} -> {after}")
            else:
                assert after == before, (
                    f"PB-I3a violated: failure but count changed {before} -> {after}")
        db.close()


@settings(max_examples=100, deadline=15_000,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(overflow=st.integers(min_value=1, max_value=4))
def test_pb_i3b_failure_does_not_change_count(overflow):
    at = clock.now()
    with tempfile.TemporaryDirectory() as td:
        db = _make_db(td)
        add_public_account(db, 'acc-1', at=at)
        for i in range(pb.SEATS_PER_ACCOUNT):
            token = _visitor(db, at + i)
            _acquire(db, token, at=at + i)
        full_count = _active_lease_count(db, 'acc-1')
        assert full_count == pb.SEATS_PER_ACCOUNT, (
            f"PB-I3b precondition: expected {pb.SEATS_PER_ACCOUNT} leases, got {full_count}")
        base = at + pb.SEATS_PER_ACCOUNT
        for j in range(overflow):
            token = _visitor(db, base + j)
            before = _active_lease_count(db, 'acc-1')
            result = _acquire(db, token, at=base + j)
            after = _active_lease_count(db, 'acc-1')
            assert result is None, "PB-I3b: expected SoldOut after capacity"
            assert after == before, (
                f"PB-I3b violated: failed acquire changed count {before} -> {after}")
        db.close()


# ---------------------------------------------------------------------------
# CC-I4: reserve 后 active + reserved ≤ capacity (LIMITS[pool_policy])
# ---------------------------------------------------------------------------

@settings(max_examples=100, deadline=20_000,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(n=st.integers(min_value=1, max_value=4))
def test_cc_i4_reserve_active_plus_reserved_within_capacity(n):
    limit = ctrl_commerce.LIMITS['shared_5']
    from mirror_control import clock as mclk
    at = mclk.now()
    with tempfile.TemporaryDirectory() as td:
        db = _make_control_db(td)
        _add_control_account(db, 'acc-1', pool_policy='shared_5', at=at)
        for i in range(min(n, limit)):
            try:
                db.write_now(lambda c, i=i: ctrl_commerce.reserve_on(
                    c,
                    client_id='client-a',
                    subject_ref=f'user-{i}',
                    tier='plus',
                    pool_policy='shared_5',
                    duration_seconds=86400,
                    request_key=f'rk-{i}',
                    at=at))
            except (SoldOut, ValueError):
                pass
        occ = db.read_now(lambda c: ctrl_commerce.occupancy_on(c, 'acc-1', at))
        total = sum(occ.values())
        assert total <= limit, (
            f"CC-I4 violated: occupancy {total} > limit {limit}; breakdown={occ}")
        db.close()


# ---------------------------------------------------------------------------
# CC-I5: activate 后原 reserved 消失，active +1，总量不变
# ---------------------------------------------------------------------------

@settings(max_examples=100, deadline=20_000,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(subject=st.text(
    alphabet='abcdefghijklmnopqrstuvwxyz0123456789', min_size=4, max_size=20))
def test_cc_i5_activate_converts_reservation_to_active(subject):
    from mirror_control import clock as mclk
    at = mclk.now()
    with tempfile.TemporaryDirectory() as td:
        db = _make_control_db(td)
        _add_control_account(db, 'acc-1', pool_policy='shared_5', at=at)
        try:
            r = db.write_now(lambda c: ctrl_commerce.reserve_on(
                c,
                client_id='client-a',
                subject_ref=subject,
                tier='plus',
                pool_policy='shared_5',
                duration_seconds=86400,
                request_key=f'rk-{subject}',
                at=at))
        except (SoldOut, ValueError):
            return

        occ_before = db.read_now(
            lambda c: ctrl_commerce.occupancy_on(c, 'acc-1', at))
        total_before = sum(occ_before.values())
        reserved_before = occ_before.get('reserved', 0)
        assert reserved_before >= 1, "CC-I5 precondition: expected a reserved slot"

        try:
            db.write_now(lambda c: ctrl_commerce.activate_on(
                c,
                client_id='client-a',
                reservation_id=r['reservation_id'],
                request_key=f'ak-{subject}',
                at=at))
        except (SoldOut, ValueError):
            return

        occ_after = db.read_now(
            lambda c: ctrl_commerce.occupancy_on(c, 'acc-1', at))
        total_after = sum(occ_after.values())
        reserved_after = occ_after.get('reserved', 0)
        assert reserved_after == reserved_before - 1, (
            f"CC-I5 violated: reserved {reserved_before} -> {reserved_after}")
        assert total_after == total_before, (
            f"CC-I5 violated: total changed {total_before} -> {total_after}")
        db.close()


# ---------------------------------------------------------------------------
# CC-I6: 归还后 active 严格 -1，不出现负数
# ---------------------------------------------------------------------------

@settings(max_examples=100, deadline=20_000,
          suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(subject=st.text(
    alphabet='abcdefghijklmnopqrstuvwxyz0123456789', min_size=4, max_size=20))
def test_cc_i6_revoke_decrements_active_no_negative(subject):
    from mirror_control import clock as mclk
    at = mclk.now()
    with tempfile.TemporaryDirectory() as td:
        db = _make_control_db(td)
        _add_control_account(db, 'acc-1', pool_policy='shared_5', at=at)
        try:
            r = db.write_now(lambda c: ctrl_commerce.reserve_on(
                c,
                client_id='client-a',
                subject_ref=subject,
                tier='plus',
                pool_policy='shared_5',
                duration_seconds=86400,
                request_key=f'rk-{subject}',
                at=at))
            g = db.write_now(lambda c: ctrl_commerce.activate_on(
                c,
                client_id='client-a',
                reservation_id=r['reservation_id'],
                request_key=f'ak-{subject}',
                at=at))
        except (SoldOut, ValueError):
            return

        occ_before = db.read_now(
            lambda c: ctrl_commerce.occupancy_on(c, 'acc-1', at))
        active_before = occ_before.get('commercial_or_retained', 0)

        db.write_now(lambda c: ctrl_access.revoke_on(
            c, 'client-a', g['grant_id'], at + 1))

        occ_after = db.read_now(
            lambda c: ctrl_commerce.occupancy_on(c, 'acc-1', at + 2))
        active_after = occ_after.get('commercial_or_retained', 0)

        assert active_after >= 0, (
            f"CC-I6 violated: active count went negative: {active_after}")
        assert active_after == active_before - 1, (
            f"CC-I6 violated: active {active_before} -> {active_after} after revoke")
        db.close()
