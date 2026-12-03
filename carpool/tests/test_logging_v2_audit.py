"""Logging v2 step 5 (public site): seat lifecycle and admin facts audited after commit."""
import pytest
from carpool.db import queue_audit

from carpool import auditlog, clock
from carpool import public_benefit as pb
from tests.conftest import add_public_account as add_account


def _rows(db):
    path = db.path.with_name("audit.sqlite3")
    if not path.exists():
        return [], None
    conn = auditlog.connect(path)
    try:
        return [dict(r) for r in conn.execute("SELECT action,object_id,detail FROM audit_log ORDER BY id")], auditlog.verify(conn)
    finally:
        conn.close()


def test_seat_assignment_and_release_are_audited(db, at):
    with clock.frozen(at):
        add_account(db, "acc-1")  # inside the frozen clock, as the public web tests do
        token = db.write_now(lambda c: pb.create_visitor_on(c, at))
        lease = db.write_now(lambda c: pb.acquire_on(c, token, "plus", at))
        assert db.write_now(lambda c: pb.release_on(c, token, lease.lease_id, at + 5))
    rows, check = _rows(db)
    assert [r["action"] for r in rows] == ["seat.assigned", "seat.released"]
    assert rows[0]["object_id"] == lease.lease_id and '"account_id":"acc-1"' in rows[0]["detail"]
    assert check["ok"]
    assert token not in str(rows)


def test_no_audit_row_when_transaction_rolls_back(db, at):
    with pytest.raises(RuntimeError):
        def job(c):
            queue_audit(c, actor="t", action="admin.action", object_type="x", object_id="y", at=at)
            raise RuntimeError("abort")
        db.write_now(job)
    assert _rows(db)[0] == []


def test_admin_account_state_change_is_audited(db, at):
    from carpool import admin
    add_account(db, "acc-2")
    db.write_now(lambda c: admin.set_account_state_on(c, "acc-2", "paused", "ops@example.test", at))
    rows, check = _rows(db)
    assert rows and rows[-1]["action"] == "admin.action" and '"state":"paused"' in rows[-1]["detail"]
    assert check["ok"]


def test_snapshot_tool_reports_counts_only(db, at, tmp_path):
    import json
    import subprocess
    import sys
    from pathlib import Path
    with clock.frozen(at):
        add_account(db, "acc-3")
        token = db.write_now(lambda c: pb.create_visitor_on(c, at))
        db.write_now(lambda c: pb.acquire_on(c, token, "plus", at))
    tool = Path(__file__).resolve().parents[1] / "tools" / "audit_snapshot.py"
    out = subprocess.run([sys.executable, str(tool), str(db.path.with_name("audit.sqlite3")), str(tmp_path / "s")],
                         capture_output=True, text=True, check=True)
    report = json.loads(out.stdout)
    assert report["status"] == "ok" and report["rows"] == 1
