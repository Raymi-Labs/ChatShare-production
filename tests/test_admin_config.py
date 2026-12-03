"""W6-K · 参数配置（/admin/config）。

规格来源（断言全部由设计文档派生，不复述实现细节）：
  * docs/INTERFACE_DESIGN.md §4.9 参数配置 —— 分组展示全部算法参数（当前值），
    可在线修改；改动即生效需二次确认，展示「当前值 → 新值」对比；每次修改写
    审计（键 / 旧值 / 新值 / 时间）；只允许修改白名单内的参数；密钥类配置不在此页
  * docs/BROWSER_ACCEPTANCE.md B14 —— 分组含参数名、当前值、说明；抽查
    CIRCUIT_OPEN_THRESHOLD、NODE_PROBE_INTERVAL_S、retention_days_max；
    取消不生效、确认生效；密钥字段不出现；白名单外拒绝
  * §4.0 —— 页面未登录 302 /admin/login；写操作 CSRF + 审计
  * retention_days_max 是 seed_lifecycle.RETENTION_DAYS_MAX 常量，只读展示
  * overlay 用 store.get_meta/set_meta（学 utils/payment_settings.py）
"""

import asyncio
import json
import re
from pathlib import Path
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException
from jinja2 import FileSystemLoader
from starlette.requests import Request

from app import templates
from gateway import admin, admin_config
from utils import audit, configs, seed_lifecycle, store, user_csrf

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = PROJECT_ROOT / "templates"
ADMIN_PASSWORD = "test-admin-password"

REAL_REQUIRE_ADMIN_AUTH = admin.require_admin_auth
REAL_CSRF_VERIFY = user_csrf.verify

CONFIG_TEMPLATE = "admin_config.html"
CONFIG_PATH = admin_config.CONFIG_PATH

SECRET_MARKERS = ("epay_key", "stripe_secret_key", "stripe_webhook_secret")


# --------------------------------------------------------------------------- 夹具

@pytest.fixture(autouse=True)
def restore_runtime_config(monkeypatch):
    """Online writes are process-wide; each test must restore its starting values."""
    for attr in admin_config.CONFIG_ATTR.values():
        monkeypatch.setattr(configs, attr, getattr(configs, attr))


@pytest.fixture(autouse=True)
def template_loader(monkeypatch):
    monkeypatch.setattr(templates.env, "loader", FileSystemLoader(str(TEMPLATES_DIR)))


@pytest.fixture(autouse=True)
def page_gate(monkeypatch):
    monkeypatch.setattr(admin, "admin_password", ADMIN_PASSWORD)
    monkeypatch.setattr(admin, "admin_ip_whitelist", [])
    monkeypatch.setattr(admin, "admin_ip_whitelist_bypass_file", "")
    monkeypatch.setattr(admin, "admin_ip_whitelist_dryrun", False)
    admin.rate_limit_buckets.clear()
    yield
    admin.rate_limit_buckets.clear()


@pytest.fixture
def real_admin_gate(monkeypatch):
    monkeypatch.setattr(admin, "require_admin_auth", REAL_REQUIRE_ADMIN_AUTH)


@pytest.fixture(autouse=True)
def authorized(monkeypatch):
    monkeypatch.setattr(admin, "require_admin_auth", lambda request: None)
    monkeypatch.setattr(user_csrf, "verify", lambda request, token: None)


@pytest.fixture
def audit_db(tmp_path, monkeypatch):
    path = tmp_path / "audit.db"
    monkeypatch.setattr(configs, "audit_db_path", str(path))
    monkeypatch.setattr(audit, "_initialized_paths", set())
    return path


@pytest.fixture
def db(tmp_path, monkeypatch):
    db_file = tmp_path / "chat2api.db"
    monkeypatch.setattr(store, "_DB_PATH", str(db_file))
    monkeypatch.setattr(store, "_INITIALIZED", False)
    store.init_db()
    return store


# --------------------------------------------------------------------------- 工具

def make_request(method="GET", *, query="", path=CONFIG_PATH, cookies=None, body=None,
                 content_type="application/x-www-form-urlencoded"):
    if body is None:
        raw = b""
    elif isinstance(body, dict) and content_type == "application/json":
        raw = json.dumps(body).encode()
    elif isinstance(body, dict):
        raw = urlencode(body).encode()
    else:
        raw = str(body).encode() if body else b""
    state = {"sent": False}

    async def receive():
        if not state["sent"]:
            state["sent"] = True
            return {"type": "http.request", "body": raw, "more_body": False}
        await asyncio.Future()

    headers = []
    if cookies:
        headers.append((b"cookie", cookies.encode()))
    if method != "GET":
        headers.append((b"content-type", content_type.encode()))
        headers.append((b"content-length", str(len(raw)).encode()))
    scope = {
        "type": "http", "http_version": "1.1", "method": method,
        "path": path, "raw_path": path.encode(), "query_string": query.encode(),
        "headers": headers, "scheme": "http", "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
        "asgi": {"version": "3.0", "spec_version": "2.3"},
    }
    return Request(scope, receive)


def call(coro):
    return asyncio.run(coro)


def render(*, query="", cookies=f"admin_auth={ADMIN_PASSWORD}"):
    return call(admin_config.config_page(
        make_request(path=CONFIG_PATH, query=query, cookies=cookies)))


def html(*, query="", cookies=f"admin_auth={ADMIN_PASSWORD}"):
    return render(query=query, cookies=cookies).body.decode("utf-8")


def post(body, *, cookies=f"admin_auth={ADMIN_PASSWORD}; user_csrf=t", path=None):
    path = path or admin_config.SAVE_PATH
    return call(admin_config.save_config(
        make_request(method="POST", path=path, cookies=cookies, body=body)))


# ------------------------------------------------------------------- 鉴权边界

def test_the_config_page_redirects_anonymous_visitors_to_login(real_admin_gate):
    response = render(cookies=None)
    assert response.status_code == 302
    assert response.headers["location"].endswith("/admin/login")


def test_the_config_page_is_admitted_with_the_admin_cookie(real_admin_gate, db):
    response = render()
    assert response.status_code == 200
    assert "text/html" in response.headers.get("content-type", "")


def test_the_config_page_is_disabled_without_an_admin_password(real_admin_gate, monkeypatch):
    monkeypatch.setattr(admin, "admin_password", "")
    with pytest.raises(HTTPException) as refused:
        render()
    assert refused.value.status_code == 503


def test_json_save_requires_admin_auth(real_admin_gate, db):
    with pytest.raises(HTTPException) as refused:
        call(admin_config.save_config(make_request(
            method="POST", path=admin_config.SAVE_PATH, cookies=None,
            body={"key": "CIRCUIT_OPEN_THRESHOLD", "value": "4", "confirm": "1"},
        )))
    assert refused.value.status_code == 401


# ------------------------------------------------------------------- 页面内容（B14）

def test_parameters_are_grouped_with_name_value_and_help(db):
    page = html()
    assert "参数配置" in page
    assert "data-group=" in page
    assert "CIRCUIT_OPEN_THRESHOLD" in page
    assert "NODE_PROBE_INTERVAL_S" in page
    assert "retention_days_max" in page
    assert 'data-key="CIRCUIT_OPEN_THRESHOLD"' in page
    assert "data-current=" in page
    assert "当前值" in page
    assert "说明" in page or "data-help" in page


def test_retention_days_max_is_read_only_constant(db):
    page = html()
    expected = str(seed_lifecycle.RETENTION_DAYS_MAX)
    assert expected in page
    # 只读：没有可提交的 input/select 绑在这个键上
    assert 'name="retention_days_max"' not in page
    assert 'data-readonly="retention_days_max"' in page or 'data-readonly="1"' in page


def test_secret_fields_never_appear_on_the_page(db):
    page = html()
    lowered = page.lower()
    for marker in SECRET_MARKERS:
        assert marker not in lowered
    source = (TEMPLATES_DIR / CONFIG_TEMPLATE).read_text(encoding="utf-8")
    for marker in SECRET_MARKERS:
        assert marker not in source.lower()


def test_the_page_requires_current_to_new_confirmation(db):
    source = (TEMPLATES_DIR / CONFIG_TEMPLATE).read_text(encoding="utf-8")
    assert "当前值 → 新值" in source or "当前值 &rarr; 新值" in source
    assert "confirm" in source
    page = html()
    assert "当前值" in page
    assert "新值" in page


def test_the_page_extends_the_shared_admin_layout():
    source = (TEMPLATES_DIR / CONFIG_TEMPLATE).read_text(encoding="utf-8")
    assert 'extends "admin_base.html"' in source
    assert "cdn." not in source.lower()
    assert "gradient" not in source.lower()


def test_the_nav_lights_config_as_active(db):
    page = html()
    assert "参数配置" in page
    assert "is-active" in page


def test_write_forms_include_csrf():
    source = (TEMPLATES_DIR / CONFIG_TEMPLATE).read_text(encoding="utf-8")
    posts = re.findall(r"<form\b.*?</form>", source, re.I | re.S)
    assert posts
    for form in posts:
        assert "csrf_token" in form or "csrf_field()" in form


# ------------------------------------------------------------------- 写路径

def test_saving_without_confirm_does_not_change_the_value(db, audit_db):
    before = admin_config.current_value("CIRCUIT_OPEN_THRESHOLD")
    with pytest.raises(HTTPException) as refused:
        post({
            "key": "CIRCUIT_OPEN_THRESHOLD",
            "value": str(int(before) + 2),
            "csrf_token": "t",
        })
    assert refused.value.status_code == 400
    assert admin_config.current_value("CIRCUIT_OPEN_THRESHOLD") == before
    events = [e for e in audit.recent(20) if e["action"] == "config.changed"]
    assert not events


def test_saving_with_confirm_persists_overlay_and_writes_audit(db, audit_db):
    before = admin_config.current_value("CIRCUIT_OPEN_THRESHOLD")
    new_value = str(int(before) + 2)
    response = post({
        "key": "CIRCUIT_OPEN_THRESHOLD",
        "value": new_value,
        "confirm": "1",
        "csrf_token": "t",
    })
    assert response.status_code in (200, 303)
    assert str(admin_config.current_value("CIRCUIT_OPEN_THRESHOLD")) == new_value
    page = html()
    assert new_value in page
    events = [e for e in audit.recent(20) if e["action"] == "config.changed"]
    assert events
    detail = events[0].get("detail") or {}
    blob = json.dumps(detail, ensure_ascii=False)
    assert "CIRCUIT_OPEN_THRESHOLD" in blob or events[0].get("subject")
    assert str(before) in blob
    assert new_value in blob


def test_saving_an_off_whitelist_key_is_rejected(db, audit_db):
    with pytest.raises(HTTPException) as refused:
        post({
            "key": "epay_key",
            "value": "sk-not-a-real-secret",
            "confirm": "1",
            "csrf_token": "t",
        })
    assert refused.value.status_code in (400, 403)
    events = [e for e in audit.recent(20) if e["action"] == "config.changed" and e.get("ok")]
    assert not events


def test_retention_days_max_cannot_be_written(db):
    with pytest.raises(HTTPException) as refused:
        post({
            "key": "retention_days_max",
            "value": "99",
            "confirm": "1",
            "csrf_token": "t",
        })
    assert refused.value.status_code in (400, 403)
    assert admin_config.current_value("retention_days_max") == seed_lifecycle.RETENTION_DAYS_MAX


def test_a_write_without_csrf_is_refused(db, monkeypatch):
    monkeypatch.setattr(user_csrf, "verify", REAL_CSRF_VERIFY)
    with pytest.raises(user_csrf.CsrfError):
        post({
            "key": "CIRCUIT_OPEN_THRESHOLD",
            "value": "9",
            "confirm": "1",
            "csrf_token": "",
        })


def test_overlay_survives_via_store_meta(db):
    """overlay 用 store.get_meta/set_meta，不是改 configs 模块常量。"""
    before = admin_config.current_value("NODE_PROBE_INTERVAL_S")
    post({
        "key": "NODE_PROBE_INTERVAL_S",
        "value": str(int(before) + 15),
        "confirm": "1",
        "csrf_token": "t",
    })
    raw = store.get_meta(admin_config.META_KEY)
    assert raw
    payload = json.loads(raw)
    values = payload.get("values") or payload
    assert str(values["NODE_PROBE_INTERVAL_S"]) == str(int(before) + 15)


def test_startup_reloads_saved_overlay_before_algorithm_initialization(db, monkeypatch):
    from api import chat2api
    from utils import trials
    store.set_meta(admin_config.META_KEY, json.dumps({'values': {'CIRCUIT_OPEN_THRESHOLD': 7}}))
    monkeypatch.setattr(configs, 'circuit_open_threshold', 3)
    monkeypatch.setattr(chat2api, 'initialize_from_env', lambda: None)
    monkeypatch.setattr(trials, 'recover_orphan_reservations', lambda: None)
    monkeypatch.setattr(seed_lifecycle, 'freeze_expired_seeds', lambda: None)
    monkeypatch.setattr(chat2api.scheduler, 'add_job', lambda **kw: None)
    class StartupObserved(Exception):
        pass
    async def inspect_init():
        assert configs.circuit_open_threshold == 7
        raise StartupObserved
    monkeypatch.setattr(chat2api.antiban, 'init', inspect_init)
    with pytest.raises(StartupObserved):
        asyncio.run(chat2api.app_start())


def test_config_write_failure_preserves_runtime_and_audit(db, audit_db):
    before = configs.circuit_open_threshold
    with store._connect() as conn:
        conn.execute("CREATE TRIGGER reject_config BEFORE INSERT ON meta WHEN NEW.key='admin:config:overlay:v1' BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END")
    with pytest.raises(HTTPException) as error:
        post({'key': 'CIRCUIT_OPEN_THRESHOLD', 'value': '9', 'confirm': '1', 'csrf_token': 't'})
    assert error.value.status_code == 503
    assert configs.circuit_open_threshold == before
    assert store.get_meta(admin_config.META_KEY) is None
    assert not [e for e in audit.recent(20) if e['action'] == 'config.changed' and e['ok']]


def test_prefixed_config_form_keeps_admin_cookie_scope(db, monkeypatch):
    monkeypatch.setattr(admin, 'api_prefix', 'ops-test')
    assert 'action="/ops-test/admin/config/save"' in html()
