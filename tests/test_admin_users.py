"""W6-J · 用户管理 HTML 页（/admin/users）。

规格来源（断言全部由设计文档派生，不复述实现细节）：
  * docs/INTERFACE_DESIGN.md §4.6 用户管理 —— 列表（脱敏邮箱、注册时间、
    活跃套餐数、最近到期 7 天内标橙、操作）+ 详情（基本信息、席位列表、订单历史、
    使用统计、明确权益处置入口 / 封禁）
  * §4.0 信息架构与鉴权 —— 页面未登录 302 /admin/login；JSON 走
    require_admin_auth；写操作 CSRF + 审计；读路径只出 anon_id
  * §5.8 / §7 —— 页面绝不回显 token / 代理 URL / 凭据 / 邮箱原文
  * docs/IMPLEMENTATION_ROADMAP.md W6-J：现有 /admin/users 只有 JSON
    接口，HTML 占 /admin/users，JSON 让位到 /admin/api/users。封禁沿用
    既有 POST /admin/users/status，本项不重写。
"""

import asyncio
import json
import re
import time
from pathlib import Path
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException
from jinja2 import FileSystemLoader
from starlette.requests import Request

from app import templates
from gateway import admin, admin_users
from utils import audit, configs, store, user_csrf
from utils.antiban.concurrency import anon_id

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = PROJECT_ROOT / "templates"
ADMIN_PASSWORD = "test-admin-password"

REAL_REQUIRE_ADMIN_AUTH = admin.require_admin_auth
REAL_CSRF_VERIFY = user_csrf.verify

# 合成凭据：断言「它们不出现在页面里」，而不是断言真值。
FAKE_EMAIL = "alice.w6j@example.test"
FAKE_SEED = "w6j-seed-token-not-for-pages"
FAKE_ACCOUNT = "eyJhbGciOiJIUzI1NitestonlyW6Jacctok"
FAKE_PROXY_URL = "socks5h://w6j-user:w6j-secret-pass@203.0.113.88:1080"

USERS_TEMPLATE = "admin_users.html"
USERS_PATH = admin_users.USERS_PATH


# --------------------------------------------------------------------------- 夹具

@pytest.fixture(autouse=True)
def template_loader(monkeypatch):
    """conftest 把 cwd 换到了临时目录，模板加载器要显式指回项目里的 templates/。"""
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
    """JSON 写路径默认放行鉴权；页面走 _page_gate（cookie）。边界用例再换回真闸门。"""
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

def make_request(method="GET", *, query="", path=USERS_PATH, cookies=None, body=None,
                 content_type="application/x-www-form-urlencoded"):
    if body is None:
        raw = b""
    elif isinstance(body, (bytes, bytearray)):
        raw = bytes(body)
    elif isinstance(body, dict) and content_type == "application/json":
        raw = json.dumps(body).encode()
    elif isinstance(body, dict):
        raw = urlencode(body).encode()
    else:
        raw = str(body).encode()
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
    return call(admin_users.users_page(make_request(path=USERS_PATH, query=query, cookies=cookies)))


def html(*, query="", cookies=f"admin_auth={ADMIN_PASSWORD}"):
    return render(query=query, cookies=cookies).body.decode("utf-8")


def post(path, body, *, cookies=f"admin_auth={ADMIN_PASSWORD}; user_csrf=t"):
    return call(admin_users.WRITE_HANDLERS[path](
        make_request(method="POST", path=path, cookies=cookies, body=body)))


def make_user(email=FAKE_EMAIL, seed=FAKE_SEED, status="active", created_at=None):
    store.upsert_user_auth(email, password_hash="synthetic", seed=seed, status=status)
    store.upsert_user(seed, plan_type="plus", status="active", current_account=FAKE_ACCOUNT)
    if created_at is not None:
        with store._connect() as conn:
            conn.execute("UPDATE user_auth SET created_at=? WHERE email=?", (created_at, email))
    return email


def make_order(order_id="ord_w6j_1", *, email=FAKE_EMAIL, status="paid",
               tier="plus-solo-1m", expires_at=None, amount="99"):
    store.create_order(order_id, email, tier, amount, status=status,
                       payment_provider="epay", payment_method="alipay", currency="CNY")
    if expires_at is not None:
        with store._connect() as conn:
            conn.execute(
                "UPDATE orders SET expires_at=?, status=? WHERE order_id=?",
                (expires_at, status, order_id),
            )
    return store.get_order(order_id, strict=True)


def subject_of(email=FAKE_EMAIL):
    return audit.subject_id(email)


# ------------------------------------------------------------------- 鉴权边界

def test_the_users_page_redirects_anonymous_visitors_to_login(real_admin_gate):
    response = render(cookies=None)
    assert response.status_code == 302
    assert response.headers["location"].endswith("/admin/login")


def test_the_users_page_is_admitted_with_the_admin_cookie(real_admin_gate, db):
    response = render()
    assert response.status_code == 200
    assert "text/html" in response.headers.get("content-type", "")


def test_the_users_page_is_disabled_without_an_admin_password(real_admin_gate, monkeypatch):
    monkeypatch.setattr(admin, "admin_password", "")
    with pytest.raises(HTTPException) as refused:
        render()
    assert refused.value.status_code == 503


def test_json_list_moved_off_the_html_path(db, authorized):
    """HTML 占 /admin/users；JSON 列表让位到 /admin/api/users。"""
    page = render()
    assert page.status_code == 200
    assert b"<!DOCTYPE html" in page.body or b"<html" in page.body.lower()

    json_response = call(admin.routing_admin_users(
        make_request(path="/admin/api/users", cookies=f"admin_auth={ADMIN_PASSWORD}")))
    payload = json.loads(json_response.body)
    assert payload["status"] == "success"
    assert "users" in payload


def test_json_list_still_requires_admin_auth(real_admin_gate):
    with pytest.raises(HTTPException) as refused:
        call(admin.routing_admin_users(make_request(path="/admin/api/users", cookies=None)))
    assert refused.value.status_code == 401


def test_ban_still_lives_on_the_existing_status_route():
    """封禁已有 POST /admin/users/status，本项不得重写那条路由。"""
    assert "/admin/users/status" not in admin_users.WRITE_HANDLERS
    assert hasattr(admin, "routing_admin_user_status")


# ------------------------------------------------------------------- 列表

def test_the_list_masks_email_and_never_echoes_the_original(db):
    make_user()
    page = html()
    assert FAKE_EMAIL not in page
    assert "al***@example.test" in page
    assert "data-anon=" in page
    assert subject_of()[:8] in page or anon_id(FAKE_SEED) in page


def test_the_list_shows_plan_count_and_marks_expiry_within_seven_days(db):
    now = int(time.time())
    make_user()
    make_order("ord_soon", expires_at=now + 3 * 86400)
    make_order("ord_later", expires_at=now + 40 * 86400)
    page = html()
    assert 'data-plan-count="2"' in page or ">2<" in page
    assert "data-expiring-soon" in page


def test_the_list_links_to_detail_explicit_entitlement_operations_and_ban(db):
    make_user()
    page = html()
    assert "详情" in page
    assert "/admin/entitlement-ops" in page
    assert "封禁" in page
    assert "/admin/users/status" in page
    assert 'action="/admin/users/gift"' not in page
    assert 'action="/admin/users/unbind"' not in page


def test_the_page_extends_the_shared_admin_layout():
    source = (TEMPLATES_DIR / USERS_TEMPLATE).read_text(encoding="utf-8")
    assert 'extends "admin_base.html"' in source
    assert "cdn." not in source.lower()
    assert "gradient" not in source.lower()


def test_the_nav_lights_users_as_active(db):
    page = html()
    assert "用户管理" in page
    assert "is-active" in page


def test_read_paths_only_emit_anon_ids(db):
    make_user()
    page = html()
    assert FAKE_SEED not in page
    assert FAKE_ACCOUNT not in page
    assert FAKE_PROXY_URL not in page
    assert "w6j-secret-pass" not in page


# ------------------------------------------------------------------- 详情

def test_detail_shows_seats_orders_usage_and_actions(db):
    now = int(time.time())
    make_user()
    make_order("ord_detail", expires_at=now + 20 * 86400)
    store.add_usage_event(FAKE_SEED, FAKE_ACCOUNT, "chat")
    page = html(query=f"user={subject_of()}")
    assert "席位" in page
    assert "订单" in page
    assert "使用" in page
    assert "/admin/entitlement-ops" in page
    assert 'action="/admin/users/gift"' not in page
    assert 'action="/admin/users/unbind"' not in page
    assert "封禁" in page
    assert FAKE_EMAIL not in page
    assert FAKE_ACCOUNT not in page
    assert FAKE_SEED not in page
    assert "plus-solo-1m" in page or "Plus" in page or "plus" in page


def test_unknown_detail_subject_does_not_leak_and_stays_on_the_list(db):
    make_user()
    page = html(query="user=deadbeefdeadbeefdeadbeefdeadbeef")
    assert FAKE_EMAIL not in page
    assert "找不到" in page or "不存在" in page or "用户管理" in page


# ------------------------------------------------------------------- 写操作

def migration_reply(path, body):
    """HTTPException and explicit responses expose the same migration contract."""
    try:
        response = post(path, body)
    except HTTPException as exc:
        return exc.status_code, json.dumps(exc.detail, ensure_ascii=False)
    return response.status_code, response.body.decode()


def test_legacy_gift_is_refused_without_order_mutation_and_audited(db, audit_db):
    now = int(time.time())
    make_user()
    make_order("ord_gift", expires_at=now + 10 * 86400)
    before = store.get_order("ord_gift", strict=True)
    status, message = migration_reply(admin_users.GIFT_PATH, {
        "subject": subject_of(), "days": "5", "csrf_token": "t",
    })
    assert store.get_order("ord_gift", strict=True) == before
    assert status == 409 and "/admin/entitlement-ops" in message
    assert "权益" in message and "预览" in message
    events = [e for e in audit.recent(20) if e["action"] == "user.gift_days"]
    assert events and not events[0]["ok"]
    assert events[0]["subject"] == subject_of()
    assert FAKE_EMAIL not in json.dumps(events[0])


def test_legacy_unbind_is_refused_without_binding_mutation_and_audited(db, audit_db):
    make_user()
    before = store.get_user(FAKE_SEED)
    status, message = migration_reply(admin_users.UNBIND_PATH, {
        "subject": subject_of(), "csrf_token": "t",
    })
    assert store.get_user(FAKE_SEED) == before
    assert status == 409 and "/admin/entitlement-ops" in message
    assert "权益" in message and "预览" in message
    events = [e for e in audit.recent(20) if e["action"] == "user.force_unbind"]
    assert events and not events[0]["ok"]
    assert events[0]["subject"] == subject_of()
    dumped = json.dumps(events[0])
    assert FAKE_ACCOUNT not in dumped and FAKE_EMAIL not in dumped


def test_a_write_without_csrf_is_refused(db, monkeypatch):
    monkeypatch.setattr(user_csrf, "verify", REAL_CSRF_VERIFY)
    make_user()
    with pytest.raises(user_csrf.CsrfError):
        post(admin_users.GIFT_PATH, {"subject": subject_of(), "days": "1", "csrf_token": ""})


def test_gifting_rejects_an_unknown_subject(db):
    with pytest.raises(HTTPException) as refused:
        post(admin_users.GIFT_PATH, {"subject": "no-such-user", "days": "3", "csrf_token": "t"})
    assert refused.value.status_code == 404


def test_the_html_page_posts_csrf_on_every_write_form():
    source = (TEMPLATES_DIR / USERS_TEMPLATE).read_text(encoding="utf-8")
    posts = re.findall(r"<form\b.*?</form>", source, re.I | re.S)
    assert posts, "用户管理页保留封禁表单，权益变更走独立预览流程"
    for form in posts:
        assert "csrf_token" in form or "csrf_field()" in form


@pytest.mark.parametrize('status', ['banned', 'active'])
def test_status_form_resolves_anonymous_subject_and_redirects(db, audit_db, status):
    make_user(status='active' if status == 'banned' else 'banned')
    response = call(admin.routing_admin_user_status(make_request(
        method='POST', path='/admin/users/status',
        body={'subject': subject_of(), 'status': status, 'csrf_token': 't'})))
    assert response.status_code == 303
    assert store.get_user_auth(FAKE_EMAIL)['status'] == status
    assert FAKE_EMAIL not in response.headers['location']


def test_status_form_requires_csrf(db, monkeypatch):
    make_user()
    monkeypatch.setattr(user_csrf, 'verify', REAL_CSRF_VERIFY)
    with pytest.raises(user_csrf.CsrfError):
        call(admin.routing_admin_user_status(make_request(
            method='POST', path='/admin/users/status',
            body={'subject': subject_of(), 'status': 'banned'})))
    assert store.get_user_auth(FAKE_EMAIL)['status'] == 'active'


def test_prefixed_user_actions_keep_admin_cookie_scope(db, monkeypatch):
    make_user()
    monkeypatch.setattr(admin, 'api_prefix', 'ops-test')
    page = html(query=admin_users.DETAIL_PARAM + '=' + subject_of())
    assert 'action="/ops-test/admin/users/status"' in page
    assert 'href="/ops-test/admin/entitlement-ops' in page
    for suffix in ('gift', 'unbind'):
        assert f'action="/ops-test/admin/users/{suffix}"' not in page
