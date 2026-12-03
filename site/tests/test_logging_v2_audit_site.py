"""Logging v2 step 5 (site): business facts produce verifiable audit rows."""
import json
import subprocess
import sys
from pathlib import Path

from chatshare_site import auditlog
from test_business_edges import env, post, register  # noqa: F401

ROOT = Path(__file__).resolve().parents[2]


def _rows(app):
    conn = auditlog.connect(app.state.service.audit_path)
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM audit_log ORDER BY id")], auditlog.verify(conn)
    finally:
        conn.close()


def test_login_success_failure_logout_and_reset_are_audited(env):  # noqa: F811
    c, m, app = env
    register(c, m)
    post(c, "/api/auth/logout", {})
    bad = post(c, "/api/auth/login", dict(email="a@example.test", password="wrong-password"))
    assert bad.status_code == 401
    ok = post(c, "/api/auth/login", dict(email="a@example.test", password="password123"))
    assert ok.status_code == 200
    post(c, "/api/auth/code", dict(email="a@example.test", purpose="reset"))
    post(c, "/api/auth/reset", dict(email="a@example.test", password="password456", code=m.values["a@example.test", "reset"]))
    rows, check = _rows(app)
    actions = [r["action"] for r in rows]
    assert actions == ["login.succeeded", "logout", "login.failed", "login.succeeded", "password.reset"]
    assert check["ok"]
    assert all(r["request_id"] and len(r["request_id"]) == 32 for r in rows)
    flat = json.dumps(rows)
    assert "password123" not in flat and "password456" not in flat and "wrong-password" not in flat


def test_audit_file_is_separate_and_private(env):  # noqa: F811
    c, m, app = env
    register(c, m)
    path = Path(app.state.service.audit_path)
    assert path.name == "audit.sqlite3" and path.exists()
    assert oct(path.stat().st_mode & 0o777) == "0o600"


def test_snapshot_tool_verifies_and_reports_counts_only(env, tmp_path):  # noqa: F811
    c, m, app = env
    register(c, m)
    out = subprocess.run([sys.executable, str(ROOT / "tools/logging_v2/audit_snapshot.py"),
                          app.state.service.audit_path, str(tmp_path / "snaps")],
                         capture_output=True, text=True, check=True)
    report = json.loads(out.stdout)
    assert report["status"] == "ok" and report["rows"] == 1 and report["snapshot"].startswith("audit-")
    assert "example.test" not in out.stdout
