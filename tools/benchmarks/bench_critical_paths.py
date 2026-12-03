"""Benchmark critical paths against fixed time budgets.

Runs entirely on SQLite in-memory databases. No production connection needed.
Uses time.perf_counter because pytest-benchmark is not installed in this env.

Thresholds:
  acquire_on  < 50 ms   (zero-to-lease, single account)
  sweep_on    < 200 ms  (1 000 expired leases)
  serviceable_on < 10 ms (single account lookup)
"""
from __future__ import annotations

import os
import sys
import time

# Ensure carpool package is importable from this worktree.
_CARPOOL_ROOT = os.path.join(os.path.dirname(__file__), "..", "..", "carpool")
if _CARPOOL_ROOT not in sys.path:
    sys.path.insert(0, _CARPOOL_ROOT)

from carpool.db import Db  # noqa: E402
from carpool.offers import sync_on  # noqa: E402


# ---------------------------------------------------------------------------
# Shared fixture helpers (inlined to avoid cross-package conftest dependency)
# ---------------------------------------------------------------------------

def _make_db(tmp_path: str) -> Db:
    db = Db(os.path.join(tmp_path, "bench.db"))
    db.migrate()
    db.write_now(sync_on)
    return db


def _add_public_account(db: Db, account_id: str, tier: str, at: int) -> None:
    from carpool import accounts
    from carpool.identity import virtual_profile
    from carpool import slot_observability as snapshots

    def _setup(c):
        accounts.add_on(c, account_id, tier=tier, purpose="paid",
                        status="active", at=at)
        profile = virtual_profile(account_id, "UTC")
        c.execute("UPDATE accounts SET client_profile=? WHERE account_id=?",
                  (profile.as_json(), account_id))
        c.execute(
            "INSERT OR IGNORE INTO egress"
            "(egress_id,url,state,created_at,exit_ip,timezone) "
            "VALUES ('g-bench-slot','socks5h://proxy.test:1080','active',0,'192.0.2.1','UTC')"
        )
        c.execute(
            "UPDATE accounts SET slot_id='bench-vm',egress_id='g-bench-slot' "
            "WHERE account_id=?", (account_id,)
        )
        data = snapshots.normalize(
            {"id": "bench-vm", "status": "running", "schedulable": True,
             "timezone": "UTC"},
            proxy={"exit_ip": "192.0.2.1", "timezone": "UTC"},
        )
        snapshots.save_on(c, data, at, egress_id="g-bench-slot",
                          tiers=["free", "plus", "pro"], chrome_ready=True)
        c.execute(
            "UPDATE accounts SET slot_state='ready',client_egress_id=egress_id "
            "WHERE account_id=?", (account_id,)
        )
        accounts.put_credentials_on(c, account_id,
                                    session_token="bench-fixture-token")
        c.execute(
            "INSERT INTO account_health(account_id,state,checked_at,next_due_at) "
            "VALUES (?,'ok',?,?) ON CONFLICT(account_id) DO UPDATE SET "
            "state='ok',checked_at=excluded.checked_at,"
            "next_due_at=excluded.next_due_at",
            (account_id, at, at + 7200),
        )

    db.write_now(_setup)


def _assert_ms(elapsed_ms: float, threshold_ms: float, label: str) -> None:
    assert elapsed_ms < threshold_ms, (
        f"{label} exceeded {threshold_ms:.0f} ms: {elapsed_ms:.1f} ms"
    )


# ---------------------------------------------------------------------------
# Benchmarks
# ---------------------------------------------------------------------------

THRESHOLD_ACQUIRE_MS = 50.0
THRESHOLD_SWEEP_MS = 200.0
THRESHOLD_SERVICEABLE_MS = 10.0

AT = 1767225600  # 2026-01-01 00:00:00 UTC


def test_bench_acquire_on(tmp_path):
    """acquire_on: zero-to-lease for a single prepared account."""
    from carpool.public_benefit import acquire_on, create_visitor_on

    db = _make_db(str(tmp_path))
    _add_public_account(db, "bench-acc-1", "plus", AT)

    token = db.write_now(lambda c: create_visitor_on(c, AT))

    start = time.perf_counter()
    db.write_now(lambda c: acquire_on(c, token, "plus", AT))
    elapsed_ms = (time.perf_counter() - start) * 1000

    _assert_ms(elapsed_ms, THRESHOLD_ACQUIRE_MS, "acquire_on")


def test_bench_sweep_on(tmp_path):
    """sweep_on: expire 1 000 idle leases."""
    from carpool.public_benefit import sweep_on, IDLE_SECONDS

    db = _make_db(str(tmp_path))

    # Insert 1 000 already-expired leases directly (no account needed for sweep).
    expired_at = AT - IDLE_SECONDS - 1

    from carpool import accounts as _accounts

    # Create the stub account first (FK requirement), no profile/credentials needed.
    db.write_now(lambda c: _accounts.add_on(
        c, "bench-acc-sweep", tier="plus", purpose="paid", status="active", at=AT
    ))

    # Create a real visitor so the pb_owners FK on visitor_hash is satisfied.
    import hashlib
    import secrets as _sec

    def _seed(c):
        for i in range(1000):
            # Each lease needs a unique visitor hash to satisfy the
            # UNIQUE(visitor_hash, tier) WHERE released_at IS NULL index.
            raw = f"bench-sweep-visitor-{i}"
            vh = hashlib.sha256(raw.encode()).hexdigest()
            c.execute(
                "INSERT OR IGNORE INTO pb_visitors(visitor_hash,created_at) VALUES (?,?)",
                (vh, expired_at),
            )
            c.execute(
                "INSERT OR IGNORE INTO pb_owners(visitor_hash,account_id) VALUES (?,?)",
                (vh, "bench-acc-sweep"),
            )
            oid = c.execute(
                "SELECT id FROM pb_owners WHERE visitor_hash=?", (vh,)
            ).fetchone()[0]
            lid = _sec.token_urlsafe(18)
            c.execute(
                "INSERT INTO pb_leases(lease_id,owner_id,visitor_hash,"
                "account_id,tier,created_at,activity_at) "
                "VALUES (?,?,?,?,?,?,?)",
                (lid, oid, vh, "bench-acc-sweep",
                 "plus", expired_at, expired_at),
            )

    db.write_now(_seed)

    start = time.perf_counter()
    db.write_now(lambda c: sweep_on(c, AT))
    elapsed_ms = (time.perf_counter() - start) * 1000

    _assert_ms(elapsed_ms, THRESHOLD_SWEEP_MS, "sweep_on")


def test_bench_serviceable_on(tmp_path):
    """serviceable_on: single account query on a prepared DB."""
    from carpool.serviceability import serviceable_on

    db = _make_db(str(tmp_path))
    _add_public_account(db, "bench-svc-1", "plus", AT)

    start = time.perf_counter()
    db.write_now(lambda c: serviceable_on(c, "bench-svc-1"))
    elapsed_ms = (time.perf_counter() - start) * 1000

    _assert_ms(elapsed_ms, THRESHOLD_SERVICEABLE_MS, "serviceable_on")
