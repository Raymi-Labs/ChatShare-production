"""W6-L · logs/audit pages inherit the admin layout."""
from pathlib import Path

import pytest
from jinja2 import FileSystemLoader
from starlette.requests import Request

from app import templates
from gateway import admin

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "templates"
ADMIN_PASSWORD = "test-admin-password"


@pytest.fixture(autouse=True)
def template_loader(monkeypatch):
    monkeypatch.setattr(templates.env, "loader", FileSystemLoader(str(TEMPLATES_DIR)))


def make_request(path):
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "GET", "scheme": "http", "path": path, "raw_path": path.encode(),
        "query_string": b"", "headers": [(b"host", b"testserver")],
        "client": ("127.0.0.1", 123), "server": ("testserver", 80),
    }
    return Request(scope)


@pytest.mark.asyncio
async def test_logs_and_audit_pages_redirect_anonymous(monkeypatch):
    monkeypatch.setattr(admin, "admin_password", ADMIN_PASSWORD)
    monkeypatch.setattr(admin, "admin_ip_whitelist", [])
    monkeypatch.setattr(admin, "admin_ip_whitelist_bypass_file", "")
    monkeypatch.setattr(admin, "admin_ip_whitelist_dryrun", False)
    monkeypatch.setattr(admin, "is_admin_authorized", lambda request: False)
    logs = await admin.routing_admin_logs_page(make_request("/admin/logs"))
    audit = await admin.routing_admin_audit_page(make_request("/admin/audit"))
    assert logs.status_code == 302
    assert logs.headers["location"].endswith("/admin/login")
    assert audit.status_code == 302


@pytest.mark.asyncio
async def test_logs_and_audit_pages_use_admin_base(monkeypatch):
    monkeypatch.setattr(admin, "admin_password", ADMIN_PASSWORD)
    monkeypatch.setattr(admin, "admin_ip_whitelist", [])
    monkeypatch.setattr(admin, "admin_ip_whitelist_bypass_file", "")
    monkeypatch.setattr(admin, "admin_ip_whitelist_dryrun", False)
    monkeypatch.setattr(admin, "is_admin_authorized", lambda request: True)
    logs = await admin.routing_admin_logs_page(make_request("/admin/logs"))
    audit = await admin.routing_admin_audit_page(make_request("/admin/audit"))
    assert logs.status_code == 200
    assert audit.status_code == 200
    assert b"admin-nav" in logs.body
    assert b"admin-nav" in audit.body
    assert "运行日志".encode("utf-8") in logs.body
    assert "操作审计".encode("utf-8") in audit.body


@pytest.mark.asyncio
async def test_export_audit_displays_scope_count_and_proxy_flag(monkeypatch):
    from gateway import admin_ops
    monkeypatch.setattr(admin_ops, "_page_gate", lambda request: None)
    monkeypatch.setattr(admin.audit, "recent", lambda limit: [{
        "at": 100, "action": "pool.export", "actor": "operator", "subject": "",
        "ok": True, "detail": {"source": "credentials", "count": "13",
                                "status": "filtered", "outcome": "with_proxy"},
    }])
    response = await admin.routing_admin_audit_page(make_request("/admin/audit"))
    html = response.body.decode()
    for text in ("credentials", "数量 13", "筛选结果", "含关联代理", "operator"):
        assert text in html
