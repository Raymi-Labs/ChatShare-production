"""Logging v2 step 5 (control): seat/account audit rows land only after commit."""
import pytest

from mirror_control import auditlog, clock, commerce
from mirror_control.db import queue_audit


def _audit(db):
    path = db.path.with_name("audit.sqlite3")
    if not path.exists():
        return []
    conn = auditlog.connect(path)
    try:
        return [dict(r) for r in conn.execute("SELECT action,object_type,object_id,detail FROM audit_log ORDER BY id")]
    finally:
        conn.close()


def test_commercial_activation_is_audited_as_seat_assigned(db, at):
    from tests import test_compensation as tc
    with clock.frozen(at):
        g = tc.grant(db, at)
    rows = _audit(db)
    assigned = [r for r in rows if r["action"] == "seat.assigned"]
    assert len(assigned) == 1 and assigned[0]["object_id"] == g["grant_id"]
    assert '"account_id":"acc-1"' in assigned[0]["detail"] and '"seat":"pb-' in assigned[0]["detail"]
    conn = auditlog.connect(db.path.with_name("audit.sqlite3"))
    assert auditlog.verify(conn)["ok"]
    conn.close()


def test_rolled_back_transaction_writes_no_audit(db, at):
    with pytest.raises(RuntimeError):
        def job(c):
            queue_audit(c, actor="test", action="admin.action", object_type="x", object_id="y", at=at)
            raise RuntimeError("abort")
        db.write_now(job)
    assert _audit(db) == []


def test_queue_outside_transaction_is_ignored(db, at):
    conn = db._connect()
    queue_audit(conn, actor="test", action="admin.action", object_type="x", object_id="y", at=at)
    assert _audit(db) == []


def test_audit_failure_never_undoes_the_business_commit(db, at, monkeypatch):
    def broken(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(auditlog, "connect", broken)
    db.write_now(lambda c: (queue_audit(c, actor="t", action="admin.action", object_type="x", object_id="y", at=at),
                            c.execute("CREATE TABLE committed_marker(x)")))
    assert db.read_now(lambda c: c.execute("SELECT name FROM sqlite_master WHERE name='committed_marker'").fetchone())
