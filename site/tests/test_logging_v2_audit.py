"""Logging v2 step 5: append-only audit store with a verifiable hash chain."""
import json
import sqlite3

import pytest

from chatshare_site import auditlog as al

T0 = 1_900_000_000


@pytest.fixture
def conn(tmp_path):
    c = al.connect(tmp_path / "audit.sqlite3")
    yield c
    c.close()


def _fill(conn, n=3, start=T0):
    for i in range(n):
        al.append(conn, actor="user:u1", action="order.created", object_type="order", object_id=f"o{i}",
                  request_id="a" * 32, detail={"amount_cents": 100 + i}, at=start + i)


def test_chain_verifies_and_links(conn):
    _fill(conn)
    rows = conn.execute("SELECT prev_hash,row_hash FROM audit_log ORDER BY id").fetchall()
    assert rows[0]["prev_hash"] == al.GENESIS
    assert rows[1]["prev_hash"] == rows[0]["row_hash"] and rows[2]["prev_hash"] == rows[1]["row_hash"]
    assert al.verify(conn) == {"ok": True, "rows": 3, "first_bad_id": None}


def test_update_and_delete_are_rejected_by_triggers(conn):
    _fill(conn, 1)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE audit_log SET actor='mallory'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM audit_log")
    assert al.verify(conn)["ok"]


def test_tampering_that_bypasses_triggers_is_detected(conn):
    _fill(conn, 4)
    conn.execute("DROP TRIGGER audit_no_update")
    conn.execute("UPDATE audit_log SET detail='{\"amount_cents\":1}' WHERE id=2")
    result = al.verify(conn)
    assert result["ok"] is False and result["first_bad_id"] == 2


def test_removed_row_breaks_chain(conn):
    _fill(conn, 4)
    conn.execute("DROP TRIGGER audit_no_delete")
    conn.execute("DELETE FROM audit_log WHERE id=3")
    assert al.verify(conn) == {"ok": False, "rows": 3, "first_bad_id": 4}


def test_secrets_and_unknown_actions_refused(conn):
    with pytest.raises(al.AuditError):
        al.append(conn, actor="u", action="password.reset", object_type="user", object_id="u1", detail={"new_password": "x"})
    with pytest.raises(al.AuditError):
        al.append(conn, actor="u", action="login.succeeded", object_type="user", object_id="u1", detail={"session_token": "x"})
    with pytest.raises(al.AuditError):
        al.append(conn, actor="u", action="made.up", object_type="x", object_id="y")
    assert conn.execute("SELECT count(*) FROM audit_log").fetchone()[0] == 0


def test_rotate_year_archives_first_and_chain_still_verifies(conn, tmp_path):
    _fill(conn, 3, start=T0)
    _fill(conn, 2, start=T0 + al.YEAR + 100)
    moved = al.rotate_year(conn, tmp_path / "archive", now=T0 + al.YEAR + 200)
    assert moved == 3
    archive = next((tmp_path / "archive").glob("audit-archive-*.jsonl"))
    assert len(archive.read_text().splitlines()) == 3
    assert al.verify(conn) == {"ok": True, "rows": 2, "first_bad_id": None}
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("DELETE FROM audit_log")
    al.append(conn, actor="admin:a", action="admin.action", object_type="product", object_id="p1", at=T0 + al.YEAR + 300)
    assert al.verify(conn)["ok"] and al.verify(conn)["rows"] == 3


def test_rotate_on_empty_store_continues_from_epoch(conn, tmp_path):
    _fill(conn, 2, start=T0)
    assert al.rotate_year(conn, tmp_path / "a", now=T0 + al.YEAR + 10) == 2
    al.append(conn, actor="u", action="logout", object_type="user", object_id="u1", at=T0 + al.YEAR + 20)
    assert al.verify(conn)["ok"]


def test_snapshot_is_consistent_and_rotated(conn, tmp_path):
    _fill(conn, 2)
    for day in range(16):
        path = al.snapshot(conn, tmp_path / "snaps", keep=14, now=T0 + day * 86400)
    snaps = sorted((tmp_path / "snaps").glob("audit-*.sqlite3"))
    assert len(snaps) == 14 and snaps[-1] == path
    copy = sqlite3.connect(str(path))
    assert copy.execute("SELECT count(*) FROM audit_log").fetchone()[0] == 2
    assert copy.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    copy.close()


def test_detail_is_canonical_json(conn):
    al.append(conn, actor="u", action="seat.assigned", object_type="seat", object_id="pb-1",
              detail={"b": 2, "a": 1}, at=T0)
    assert json.loads(conn.execute("SELECT detail FROM audit_log").fetchone()[0]) == {"a": 1, "b": 2}
    assert conn.execute("SELECT detail FROM audit_log").fetchone()[0] == '{"a":1,"b":2}'


def test_audit_module_copies_are_identical():
    from pathlib import Path
    root = Path(__file__).resolve().parents[2]
    site = (root / "site/chatshare_site/auditlog.py").read_bytes()
    assert (root / "mirror/control/mirror_control/auditlog.py").read_bytes() == site
