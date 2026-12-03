"""管理后台订单页：出问题时不再只靠翻日志与连数据库。

覆盖四件事：
  1. 列表可筛选、邮箱脱敏、状态原样来自订单表；
  2. 详情带上该单的完整审计链与当前权益判断；
  3. 补单 / 标记保留原流程；旧退款入口只说明如何进入明确权益预览流程；
  4. 所有入口都在管理鉴权之后 —— 未登录一律拒绝。
"""

import asyncio
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from fastapi import HTTPException
from jinja2 import FileSystemLoader
from starlette.requests import Request

from app import templates
from gateway import admin
from utils import audit, configs, entitlements, payment, store

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:  # pragma: no cover - 正常由 conftest 处理
    sys.path.insert(0, str(PROJECT_ROOT))

EMAIL = "buyer@example.com"
SSEED = "seed-admin-orders"


@pytest.fixture
def audit_db(tmp_path, monkeypatch):
    path = tmp_path / "audit.db"
    monkeypatch.setattr(configs, "audit_db_path", str(path))
    monkeypatch.setattr(audit, "_initialized_paths", set())
    return path


@pytest.fixture(autouse=True)
def template_loader(monkeypatch):
    """conftest 把 cwd 换到了临时目录，模板加载器要显式指回项目里的 templates/。"""
    monkeypatch.setattr(templates.env, "loader", FileSystemLoader(str(PROJECT_ROOT / "templates")))


@pytest.fixture
def authorized(monkeypatch):
    """放行管理鉴权；其余依赖（订单表、支付模块、审计）都走真实实现。"""
    monkeypatch.setattr(admin, "require_admin_auth", lambda request: None)


def make_request(method="GET", *, query="", body=None, path="/admin/orders/data", cookies=None):
    raw = b"" if body is None else json.dumps(body).encode()
    state = {"sent": False}

    async def receive():
        if not state["sent"]:
            state["sent"] = True
            return {"type": "http.request", "body": raw, "more_body": False}
        await asyncio.Future()

    headers = []
    if cookies:
        headers.append((b"cookie", cookies.encode()))
    scope = {
        "type": "http", "http_version": "1.1", "method": method,
        "path": path, "raw_path": path.encode(), "query_string": query.encode(),
        "headers": headers, "scheme": "http", "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
        "asgi": {"version": "3.0", "spec_version": "2.3"},
    }
    return Request(scope, receive)


def payload(response):
    return json.loads(response.body)


def make_user(email=EMAIL, seed=SSEED, status="active"):
    store.upsert_user_auth(email, password_hash="synthetic", seed=seed, status=status)
    store.upsert_user(seed, plan_type="plus", status="active", current_account="")


def make_order(order_id="ord_1", *, status="pending", email=EMAIL, amount="99",
               provider="epay", method="alipay", tier="plus-solo-1m", expires_at=None):
    store.create_order(order_id, email, tier, amount, status=status,
                       payment_provider=provider, payment_method=method, currency="CNY")
    if expires_at is not None:
        with store._connect() as conn:
            conn.execute("UPDATE orders SET expires_at=? WHERE order_id=?", (expires_at, order_id))
    return store.get_order(order_id, strict=True)


class Channel:
    name = "epay"
    is_mock = False

    def __init__(self, result=None, query=None):
        self.result = result or payment.ProviderRefund(payment.REFUND_SUCCEEDED, refund_id="re-1")
        self.query_result = query or payment.ProviderQuery(payment.QUERY_UNKNOWN)
        self.refunds = []

    def query(self, order):
        return self.query_result

    def refund(self, order, transaction_id, amount):
        self.refunds.append(order.get("order_id"))
        return self.result


# ------------------------------------------------------------------ 鉴权边界

def test_orders_page_redirects_anonymous_visitors_to_the_login_page():
    response = asyncio.run(admin.routing_admin_orders_page(make_request(path="/admin/orders")))
    assert response.status_code == 302
    assert response.headers["location"].endswith("/admin/login")


@pytest.mark.parametrize("call", [
    lambda: admin.routing_admin_orders_data(make_request()),
    lambda: admin.routing_admin_order_detail(make_request(query="order_id=ord_1")),
    lambda: admin.routing_admin_order_refund(make_request(method="POST", body={"order_id": "ord_1"})),
    lambda: admin.routing_admin_order_fulfil(make_request(method="POST", body={"order_id": "ord_1"})),
    lambda: admin.routing_admin_order_flag(make_request(method="POST",
                                                        body={"order_id": "ord_1", "code": "other"})),
    lambda: admin.routing_admin_order_reconcile(make_request(method="POST")),
])
def test_every_order_endpoint_is_behind_the_admin_boundary(call):
    """订单接口能改钱与权益 —— 未登录一个都不能进。"""
    with pytest.raises(HTTPException) as exc:
        asyncio.run(call())
    assert exc.value.status_code == 401


def test_orders_page_renders_for_a_logged_in_admin():
    """页面路由走的是真实鉴权（不再 monkeypatch）：带会话 cookie 才渲染得出来。"""
    response = asyncio.run(admin.routing_admin_orders_page(
        make_request(path="/admin/orders", cookies="admin_auth=test-admin-password")))
    assert response.status_code == 200
    assert "订单与支付" in response.body.decode("utf-8")


def test_order_routes_are_mounted_at_the_documented_paths():
    """页面与动作都必须真的挂在 /admin/orders* 上（含 api_prefix 变体）。"""
    from app import app
    from utils.configs import api_prefix
    paths = {getattr(route, "path", "") for route in app.routes}
    expected = ["/admin/orders", "/admin/orders/data", "/admin/orders/detail",
                "/admin/orders/refund", "/admin/orders/fulfil", "/admin/orders/flag",
                "/admin/orders/reconcile"]
    for path in expected:
        assert path in paths, path
        if api_prefix:
            assert f"/{api_prefix}{path}" in paths, path


def test_the_existing_admin_page_template_still_compiles(template_loader):
    """新增的导航入口不能把号池管理台整页写坏。"""
    assert templates.get_template("account_proxy_bindings.html") is not None


# ------------------------------------------------------- 页面内嵌脚本的语法

def _render_orders_page(api_prefix_value):
    """按页面路由的方式渲染订单页。显式传 None 走 Python 那侧的真值判断。"""
    return templates.get_template("admin_orders.html").render(
        request=make_request(path="/admin/orders"), api_prefix=api_prefix_value)


def _inline_script(html, marker="basePath"):
    """取出内嵌了 marker 的那个 <script> 块（外链脚本不算）。"""
    for match in re.finditer(r"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", html, re.S):
        if marker in match.group(1):
            return match.group(1)
    raise AssertionError(f"页面里没有找到内嵌 {marker} 的 <script> 块")


@pytest.mark.parametrize("api_prefix_value", ["", None, "chat", "nanapi-2026-a1"])
def test_orders_page_inline_script_is_well_formed_for_both_prefix_shapes(api_prefix_value):
    """api_prefix 为空时页面曾整段停在「加载中…」。

    模板把 `| safe` 只写在了 if 分支上，else 分支的引号被自动转义成 &#34;，
    浏览器抛 SyntaxError: Unexpected token '&'，整段脚本不执行 —— 订单、补单、
    退款、对账全部无从触发。两个分支都必须产出合法的 JS 字面量。
    """
    script = _inline_script(_render_orders_page(api_prefix_value))

    assert "&#34;" not in script, "HTML 实体被注进了 JS 字符串"
    expected = f"/{api_prefix_value}/admin" if api_prefix_value else "/admin"
    assert f"const basePath = {json.dumps(expected)};" in script


@pytest.mark.parametrize("api_prefix_value", ["", None, "chat"])
def test_orders_page_inline_script_parses_as_javascript(api_prefix_value, tmp_path):
    """用 node 的解析器把「浏览器为什么报错」钉成断言。"""
    node = shutil.which("node")
    if not node:  # pragma: no cover - 本机与 CI 都有 node
        pytest.skip("需要 node 才能对渲染出的 JS 做语法检查")

    target = tmp_path / "orders-inline.js"
    target.write_text(_inline_script(_render_orders_page(api_prefix_value)), encoding="utf-8")
    proc = subprocess.run([node, "--check", str(target)], capture_output=True, text=True)

    assert proc.returncode == 0, proc.stderr


@pytest.mark.parametrize("hostile", ['a"b', "a'b", "</script><script>alert(1)</script>"])
def test_orders_page_escapes_a_hostile_api_prefix(hostile):
    """嵌进 JS 的值靠 tojson 转义，不靠 `| safe` 放行。"""
    script = _inline_script(_render_orders_page(hostile))

    assert "</script>" not in script
    assert f'"{hostile}"' not in script


def test_orders_page_does_not_hand_escape_duty_to_safe(template_loader):
    """往 JS 里嵌值的写法不允许退回 `| safe` 的单边分支。"""
    source = (PROJECT_ROOT / "templates" / "admin_orders.html").read_text(encoding="utf-8")

    assert "| safe" not in source
    assert "| tojson" in source


# ---------------------------------------------------------------------- 列表

def test_order_list_filters_by_status_and_masks_emails(authorized, db):
    make_order("ord_pending")
    make_order("ord_paid", status="paid")

    body = payload(asyncio.run(admin.routing_admin_orders_data(make_request())))

    assert body["total"] == 2
    assert [row["order_id"] for row in body["orders"]] == ["ord_paid", "ord_pending"]
    assert "bu***@example.com" == body["orders"][0]["email"]
    assert EMAIL not in json.dumps(body, ensure_ascii=False)
    assert body["orders"][0]["status_label"] == "已支付"

    filtered = payload(asyncio.run(admin.routing_admin_orders_data(
        make_request(), status="pending")))
    assert [row["order_id"] for row in filtered["orders"]] == ["ord_pending"]


def test_order_list_keyword_matches_order_and_plan(authorized, db):
    make_order("ord_alpha")
    make_order("ord_beta", email="other@example.com")

    body = payload(asyncio.run(admin.routing_admin_orders_data(
        make_request(), q="alpha")))
    assert [row["order_id"] for row in body["orders"]] == ["ord_alpha"]


def test_order_list_renders_the_latest_anomaly_flag(authorized, db, audit_db):
    make_order("ord_1")
    audit.record("payment.order_flagged", subject=audit.subject_id(EMAIL),
                 detail={"order_id": "ord_1", "reason": "payment_lost"})

    body = payload(asyncio.run(admin.routing_admin_orders_data(make_request())))
    assert body["orders"][0]["flag"]["code"] == "payment_lost"


def test_order_list_reports_a_store_failure_instead_of_an_empty_list(authorized, db, monkeypatch):
    """「读不到订单」不能让运营者看到「没有订单」。"""
    def boom(**kwargs):
        raise store.StoreError("db down")

    monkeypatch.setattr(store, "list_orders", boom)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(admin.routing_admin_orders_data(make_request()))
    assert exc.value.status_code == 503


# ---------------------------------------------------------------------- 详情

def test_order_detail_carries_the_audit_trail_and_the_entitlement_state(authorized, db, audit_db):
    make_user()
    make_order(status="paid", expires_at=int(__import__("time").time()) + 86400)
    payment.record_settled_transaction("ord_1", payment.ProviderCallback(
        order_id="ord_1", transaction_id="txn-1", amount="99", currency="CNY",
        provider="epay", method="alipay"))
    audit.record("payment.settled", subject=audit.subject_id(EMAIL),
                 detail={"order_id": "ord_1", "amount": "99", "source": "provider_callback"})

    body = payload(asyncio.run(admin.routing_admin_order_detail(make_request(), order_id="ord_1")))
    order = body["order"]

    assert order["entitlement_active"] is True and order["tier_now"] == "plus"
    assert order["channel_transaction_known"] is True
    assert order["refundable"] is True and order["fulfillable"] is False
    assert [event["action"] for event in order["audit_trail"]] == ["payment.settled"]
    # 渠道流水号本身不回显，只回显「有没有」
    assert "txn-1" not in json.dumps(body, ensure_ascii=False)


def test_order_detail_distinguishes_missing_from_unreadable(authorized, db, monkeypatch):
    with pytest.raises(HTTPException) as exc:
        asyncio.run(admin.routing_admin_order_detail(make_request(), order_id="ord_missing"))
    assert exc.value.status_code == 404

    def boom(*args, **kwargs):
        raise store.StoreError("db down")

    monkeypatch.setattr(store, "get_order", boom)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(admin.routing_admin_order_detail(make_request(), order_id="ord_1"))
    assert exc.value.status_code == 503


# ------------------------------------------------------------------ 三个动作

def refund_request(body):
    return make_request(method="POST", path="/admin/orders/refund",
                        body={"csrf_token": "synthetic-csrf", **body},
                        cookies=configs.user_csrf_cookie + "=synthetic-csrf")


def refund_reply(body):
    try:
        response = asyncio.run(admin.routing_admin_order_refund(refund_request(body)))
    except HTTPException as exc:
        return exc.status_code, json.dumps(exc.detail, ensure_ascii=False)
    return response.status_code, response.body.decode()


def test_legacy_refund_rejects_without_provider_call_or_order_mutation(authorized, db, audit_db, monkeypatch):
    make_user()
    make_order(status="paid", expires_at=int(__import__("time").time()) + 86400)
    channel = Channel()
    monkeypatch.setattr(payment, "get_provider", lambda name=None: channel)
    assert entitlements.effective_tier_for_email(EMAIL) == "plus"
    before = store.get_order("ord_1", strict=True)

    status, message = refund_reply({"order_id": "ord_1"})

    assert not channel.refunds
    assert store.get_order("ord_1", strict=True) == before
    assert status == 409
    assert "/admin/entitlement-ops?query=ord_1" in message
    assert "权益" in message and "预览" in message


def test_refund_endpoint_requires_an_order_id(authorized):
    with pytest.raises(HTTPException) as exc:
        asyncio.run(admin.routing_admin_order_refund(refund_request({})))
    assert exc.value.status_code == 400


def test_legacy_refund_rejection_is_audited_without_claiming_provider_rejection(authorized, db, audit_db, monkeypatch):
    make_user()
    make_order(status="paid")
    channel = Channel(result=payment.ProviderRefund(payment.REFUND_FAILED, reason="provider_rejected"))
    monkeypatch.setattr(payment, "get_provider", lambda name=None: channel)

    status, message = refund_reply({"order_id": "ord_1"})

    assert status == 409 and not channel.refunds
    assert "provider_rejected" not in message
    assert store.get_order("ord_1", strict=True)["status"] == "paid"
    events = [e for e in audit.recent() if e["action"] == "payment.refund_rejected"]
    assert events and not events[0]["ok"]
    assert events[0]["subject"] == audit.subject_id(EMAIL)
    assert events[0]["detail"]["order_id"] == "ord_1"
    assert EMAIL not in json.dumps(events[0])


def test_manual_fulfil_endpoint_needs_an_explicit_confirmation(authorized, db, audit_db):
    make_order()
    body = payload(asyncio.run(admin.routing_admin_order_fulfil(
        make_request(method="POST", body={"order_id": "ord_1"}))))
    assert body["result"]["status"] == "refused"
    assert body["result"]["reason"] == "confirmation_required"
    assert store.get_order("ord_1", strict=True)["status"] == "pending"


def test_manual_fulfil_endpoint_settles_an_operator_confirmed_order(authorized, db, audit_db, monkeypatch):
    make_order()
    monkeypatch.setattr(payment, "get_provider", lambda name=None: Channel())

    body = payload(asyncio.run(admin.routing_admin_order_fulfil(
        make_request(method="POST", body={"order_id": "ord_1", "confirm": True}))))

    assert body["result"]["status"] == "settled"
    assert store.get_order("ord_1", strict=True)["status"] == "paid"
    recorded = [e for e in audit.recent() if e["action"] == "payment.manual_fulfil"]
    assert recorded and recorded[0]["detail"]["source"] == "manual"


def test_flag_endpoint_rejects_unknown_reasons_and_records_known_ones(authorized, db, audit_db):
    make_order()
    with pytest.raises(HTTPException) as exc:
        asyncio.run(admin.routing_admin_order_flag(make_request(
            method="POST", body={"order_id": "ord_1", "code": "随便写的备注"})))
    assert exc.value.status_code == 400

    body = payload(asyncio.run(admin.routing_admin_order_flag(make_request(
        method="POST", body={"order_id": "ord_1", "code": "user_dispute"}))))
    assert body["flag"]["code"] == "user_dispute"
    events = [e for e in audit.recent() if e["action"] == "payment.order_flagged"]
    assert events and events[0]["detail"]["order_id"] == "ord_1"
    # 标记不改状态、不碰权益
    assert store.get_order("ord_1", strict=True)["status"] == "pending"


def test_flag_endpoint_rejects_unknown_orders(authorized, db, audit_db):
    with pytest.raises(HTTPException) as exc:
        asyncio.run(admin.routing_admin_order_flag(make_request(
            method="POST", body={"order_id": "ord_missing", "code": "other"})))
    assert exc.value.status_code == 404


def test_reconcile_endpoint_runs_a_round_and_returns_the_summary(authorized, db, audit_db, monkeypatch):
    from utils import payment_reconcile
    monkeypatch.setattr(payment_reconcile, "reconcile_pending_orders",
                        lambda *a, **kw: {"checked": 3, "settled": 1})

    body = payload(asyncio.run(admin.routing_admin_order_reconcile(make_request(method="POST"))))
    assert body["summary"] == {"checked": 3, "settled": 1}


def test_order_actions_reject_a_non_json_body(authorized, db, audit_db):
    with pytest.raises(HTTPException) as exc:
        asyncio.run(admin.routing_admin_order_refund(make_request(method="POST", body=None)))
    assert exc.value.status_code == 400
