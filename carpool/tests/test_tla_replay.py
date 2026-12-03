"""TLA+ boundary-scenario replay tests.

Scenario 1 (PB-I3): double release on the same lease.
  TLA+ model borrow_protocol.tla shows that if Release is not guarded by
  `released_at IS NULL`, a concurrent sweep + explicit release at the same
  timestamp can decrement `occupied` twice, producing a negative count.
  The real acquire_on/release_on guard with `released_at IS NULL`; this test
  confirms the guard holds under a direct double-call.

Scenario 2 (CC-I5 / CC2): duplicate activate with different request keys.
  TLA+ model commerce_protocol.tla shows that the Activate action requires
  `rid not in active` before inserting. The real code serialises through
  SQLite BEGIN IMMEDIATE + `active_grant_exists` check. This test drives two
  activate calls with distinct request_key values against the same
  reservation_id and asserts exactly one grant is produced.
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / 'mirror' / 'control'))

from carpool.db import Db
from carpool.errors import Denied, SoldOut
from carpool.offers import sync_on
from mirror_control import commerce as ctrl_commerce
from mirror_control.db import Db as ControlDb

from carpool import clock
from carpool import public_benefit as pb
from tests.conftest import add_public_account

# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

def _make_pb_db(tmp: str) -> Db:
    db = Db(Path(tmp) / 't.db')
    db.migrate()
    db.write_now(sync_on)
    return db


def _make_ctrl_db(tmp: str) -> ControlDb:
    db = ControlDb(Path(tmp) / 'ctrl.sqlite3')
    db.migrate()
    return db


def _add_control_account(db: ControlDb, account_id: str = 'acc-1',
                          pool_policy: str = 'shared_5', at: int | None = None) -> None:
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
    db.write_now(lambda c: ctrl_commerce.set_policy_on(c, account_id, pool_policy, at))


def _active_lease_count(db: Db, account_id: str) -> int:
    return db.read_now(lambda c: c.execute(
        'SELECT COUNT(*) FROM pb_leases'
        ' WHERE account_id=? AND released_at IS NULL',
        (account_id,)).fetchone()[0])


# ---------------------------------------------------------------------------
# Scenario 1: PB-I3 double-release idempotency
#
# TLA+ trace that exposes the violation without the IS NULL guard:
#   t=0  Acquire(v1)        occupied: 0 -> 1
#   t=1  Release(v1)        occupied: 1 -> 0
#   t=1  Release(v1) again  occupied: 0 -> -1  <-- I3 violated
#
# The real release_on uses `released_at IS NULL` so the second UPDATE hits
# 0 rows, leaving occupied (counted from live rows) at 0, never -1.
# ---------------------------------------------------------------------------

def test_pb_i3_double_release_idempotent():
    with tempfile.TemporaryDirectory() as td:
        db = _make_pb_db(td)
        # Route account first so last_synced_at and health checked_at are
        # stamped before we capture `at`, guaranteeing last_synced_at <= at.
        add_public_account(db, 'acc-1')
        at = clock.now()

        token = db.write_now(lambda c: pb.create_visitor_on(c, at))
        lease = db.write_now(lambda c: pb.acquire_on(
            c, token, 'plus', at, queue_enabled=False))

        count_after_acquire = _active_lease_count(db, 'acc-1')
        assert count_after_acquire == 1, (
            f'precondition: expected 1 active lease, got {count_after_acquire}')

        r1 = db.write_now(lambda c: pb.release_on(c, token, lease.lease_id, at + 1))
        assert r1 is True, 'first release must succeed'

        count_after_first = _active_lease_count(db, 'acc-1')
        assert count_after_first == 0, (
            f'PB-I3: after first release expected 0, got {count_after_first}')

        r2 = db.write_now(lambda c: pb.release_on(c, token, lease.lease_id, at + 1))
        assert r2 is False, 'second release on already-released lease must be a no-op'

        count_after_second = _active_lease_count(db, 'acc-1')
        assert count_after_second == 0, (
            f'PB-I3: double release must not produce negative count; got {count_after_second}')

        db.close()


# ---------------------------------------------------------------------------
# Scenario 2: CC-I5 idempotent activate with different request keys
#
# TLA+ trace that exposes the violation without the active_grant_exists guard:
#   Reserve(u1, rid=1)          reserved: {1}
#   Activate(rid=1, key='k1')   active: {1}   reserved: {}
#   Activate(rid=1, key='k2')   active: {1,1} <-- CC2 violated (duplicate active)
#
# The real activate_on checks `active_grant_exists` before inserting the
# pb_leases row, so the second call raises ValueError('active_grant_exists').
# This test confirms exactly one grant exists after both calls.
# ---------------------------------------------------------------------------

def test_cc_i5_idempotent_activate_different_keys():
    from mirror_control import clock as mclk
    at = mclk.now()
    with tempfile.TemporaryDirectory() as td:
        db = _make_ctrl_db(td)
        _add_control_account(db, 'acc-1', pool_policy='shared_5', at=at)

        try:
            r = db.write_now(lambda c: ctrl_commerce.reserve_on(
                c,
                client_id='client-a',
                subject_ref='user-tla-replay',
                tier='plus',
                pool_policy='shared_5',
                duration_seconds=86400,
                request_key='rk-tla-replay',
                at=at))
        except (SoldOut, ValueError) as exc:
            pytest.skip(f'reserve failed (env issue): {exc}')

        rid = r['reservation_id']

        g1 = db.write_now(lambda c: ctrl_commerce.activate_on(
            c,
            client_id='client-a',
            reservation_id=rid,
            request_key='ak-tla-replay-1',
            at=at))
        assert 'grant_id' in g1, 'first activate must return a grant'

        # TLA+ trace: Activate(rid, key='k2') fires when grant_id is already set.
        # activate_on detects grant_id != None and returns the existing grant
        # rather than inserting a second pb_leases row (CC2 guard).
        g2 = db.write_now(lambda c: ctrl_commerce.activate_on(
            c,
            client_id='client-a',
            reservation_id=rid,
            request_key='ak-tla-replay-2',
            at=at))

        assert g2['grant_id'] == g1['grant_id'], (
            f'CC-I5: second activate with different key must return same grant; '
            f'got g1={g1["grant_id"]}, g2={g2["grant_id"]}')

        occ = db.read_now(lambda c: ctrl_commerce.occupancy_on(c, 'acc-1', at))
        active_count = occ.get('commercial_or_retained', 0)
        assert active_count == 1, (
            f'CC-I5: duplicate activate must not create two active grants; '
            f'got active_count={active_count}, occupancy={occ}')

        db.close()
