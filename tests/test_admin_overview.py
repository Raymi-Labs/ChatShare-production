"""W6-A · 管理后台设计系统统一 + 系统总览（``/admin``）。

规格来源（断言全部由设计文档派生，不复述实现细节）：
  * ``docs/INTERFACE_DESIGN.md`` §4.0「信息架构与鉴权」——页面清单、鉴权沿用现有机制、
    左侧固定导航条、图标一律内联 SVG、写操作要求 CSRF 与审计
  * §4.1「系统总览」——四组计数（账号 / 节点 / 席位 / 请求）、告警条、
    三块面板（实时吞吐 / 拒绝原因分布 / 近期事件流）
  * §6.2「管理侧数据契约」——``/admin/api/system/summary`` /
    ``/admin/api/system/metrics?window=5min`` / ``/admin/api/events?limit=20``
  * §2.2「设计系统规格」——``_theme.css`` 是唯一设计系统，全部页面继承 base，
    关键路径零外网依赖（移除 Tailwind CDN / Chart.js CDN），内联 SVG 图标，
    禁用字符图标与渐变
  * §2.3「状态指示系统」——状态语义用「形状 + 文案」承载
  * §7「算法层需要暴露的接口」+ 匿名化约束——快照只给不可逆摘要
  * ``docs/IMPLEMENTATION_ROADMAP.md`` W6-A（总览页 + 统一 layout + 移除 CDN）
    与 W6-L（既有管理页迁移到新设计系统）
  * ``docs/BROWSER_ACCEPTANCE.md`` B1 / B2——登录后落地 ``/admin``；
    四组计数、告警区、三块看板与 ≤20 条事件流的验收判据

三条判据贯穿全文件，每条都对应一个可失败的断言：
  1. **同一套设计系统**：四张管理页共用 ``admin_base.html``，后者继承 ``base.html``；
     关键路径上没有 CDN、没有渐变、没有字符图标。
  2. **数字来自真实快照**：计数取自 ``utils/antiban/*`` / ``utils/store`` /
     ``utils/fleet_health`` 的既有只读接口；取不到必须是「不可用」，
     绝不用静态常量或 0 冒充。
  3. **不回显凭据**：页面与接口里不出现 token、代理 URL、代理凭据、上游原文；
     账号与节点只以不可逆摘要出现。

隔离：不发网络请求（节点快照是替身），不读真实 ``data/``（conftest 已 chdir 到临时目录）。
"""

import asyncio
import json
import logging
import re
import time
from pathlib import Path

import pytest
from test_memory_fixture_support import prepared_memory_off
from fastapi import HTTPException
from jinja2 import FileSystemLoader
from starlette.requests import Request

from app import templates
from gateway import admin
from utils import configs, globals as app_globals, store
from utils import proxy_health as ph
from utils import seed_lifecycle
from utils.antiban import circuit, cooldown, guard

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = PROJECT_ROOT / "templates"
ADMIN_PASSWORD = "test-admin-password"

# 真实闸门（autouse 的 ``authorized`` 会把它换掉，边界用例再换回来）。
REAL_REQUIRE_ADMIN_AUTH = admin.require_admin_auth

# 合成凭据：断言「它们不出现在页面/接口里」，而不是断言真值。
FAKE_TOKEN = "eyJhbGciOiJIUzI1NitestonlyW6A135790"
FAKE_PROXY_PASSWORD = "w6a-secret-pass"
FAKE_PROXY_URL = f"socks5h://w6a-user:{FAKE_PROXY_PASSWORD}@203.0.113.9:1080"
FAKE_PROXY_HOST = "203.0.113.9"

ADMIN_TEMPLATES = ("admin_base.html", "admin_overview.html", "admin_login.html",
                   "admin_orders.html", "admin_payments.html")


# --------------------------------------------------------------------------- 夹具

@pytest.fixture(autouse=True)
def template_loader(monkeypatch):
    """conftest 把 cwd 换到了临时目录，模板加载器要显式指回项目里的 templates/。"""
    monkeypatch.setattr(templates.env, "loader", FileSystemLoader(str(TEMPLATES_DIR)))


@pytest.fixture(autouse=True)
def authorized(monkeypatch):
    """默认放行管理鉴权；边界用例用 ``real_admin_gate`` 换回真闸门。"""
    monkeypatch.setattr(admin, "require_admin_auth", lambda request: None)


@pytest.fixture
def real_admin_gate(monkeypatch):
    monkeypatch.setattr(admin, "require_admin_auth", REAL_REQUIRE_ADMIN_AUTH)


@pytest.fixture
def real_login_gate(monkeypatch):
    """登录页/总览页自带鉴权（不走 ``require_admin_auth``），夹具只把环境摆干净。"""
    monkeypatch.setattr(admin, "admin_password", ADMIN_PASSWORD)
    monkeypatch.setattr(admin, "admin_ip_whitelist", [])
    monkeypatch.setattr(admin, "admin_ip_whitelist_bypass_file", "")
    admin.rate_limit_buckets.clear()
    yield
    admin.rate_limit_buckets.clear()


@pytest.fixture(autouse=True)
def clean_samples():
    """总览的请求采样环是进程内状态，每个用例一份干净起点。"""
    admin.reset_request_samples()
    yield
    admin.reset_request_samples()


@pytest.fixture(autouse=True)
def clean_antiban_state():
    """熔断表与死号登记也是进程内状态：不清掉的话上一个用例的账号会继续被数进去。"""
    circuit._account_circuits.clear()
    cooldown._account_next_available.clear()
    app_globals.token_list = []
    app_globals.antiban_dead_tokens.clear()
    yield
    circuit._account_circuits.clear()
    cooldown._account_next_available.clear()
    app_globals.antiban_dead_tokens.clear()


def make_request(method="GET", *, query="", path="/admin", cookies=None):
    state = {"sent": False}

    async def receive():
        if not state["sent"]:
            state["sent"] = True
            return {"type": "http.request", "body": b"", "more_body": False}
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


def call(coro):
    return asyncio.run(coro)


def payload(response):
    return json.loads(response.body)


def page_text(response) -> str:
    return response.body.decode("utf-8")


def summary_of():
    return payload(call(admin.routing_admin_system_summary(make_request())))


def events_of(limit=200):
    return payload(call(admin.routing_admin_events(
        make_request(query=f"limit={limit}", path="/admin/api/events"))))


def metrics_of(window="5min"):
    return payload(call(admin.routing_admin_system_metrics(
        make_request(query=f"window={window}", path="/admin/api/system/metrics"))))


def overview_html():
    """总览页走**真实**的 cookie 判定，只把 ``require_admin_auth`` 那一层夹具化。"""
    return page_text(call(admin.routing_admin_overview_page(
        make_request(path="/admin", cookies=f"admin_auth={ADMIN_PASSWORD}"))))


def patch_requests(monkeypatch, attempts, denied, *, by_category=None, by_reason=None):
    """把准入观测换成合成读数：采样环与拒绝分布共用同一个来源。"""
    def fake(active=True):
        return {
            "attempts": attempts, "denied": denied,
            "denial_rate": round(denied / attempts, 4) if attempts else 0.0,
            "by_reason": dict(by_reason or {"rate_limit": denied}),
            "by_category": dict(by_category or {"account_open": denied}),
            "rate_by_reason": {}, "rate_by_category": {},
            "category_first_seen": {}, "category_last_seen": {},
        }
    monkeypatch.setattr(guard, "get_admission_observability", fake)


def patch_nodes(monkeypatch, rows):
    monkeypatch.setattr(ph, "snapshot_all_nodes", lambda: list(rows))


def node_row(state, node_id="node-abc123", since=None):
    return {"node_id": node_id, "state": state, "account_count": 1,
            "probe_success_count": 10, "probe_failure_count": 2, "fail_streak": 2,
            "latency_ms": 120.0,
            "state_since": since if since is not None else time.time() - 480,
            "last_probe_ts": time.time()}


def seed_accounts(count=2, circuit_state=None, error_kind=""):
    """往号池登记若干账号；需要时把第一个推进熔断态。"""
    tokens = [f"{FAKE_TOKEN}-{index}" for index in range(count)]
    app_globals.token_list = list(tokens)
    cooldown._account_next_available.clear()
    if circuit_state is not None:
        circuit._open_account(tokens[0], error_kind or circuit.REASON_RATE_LIMIT, time.time())
    return tokens


def forget_dead(*tokens):
    for token in tokens:
        app_globals.antiban_dead_tokens.pop(token, None)


# ------------------------------------------------------------------- 鉴权边界

def test_the_overview_page_uses_the_existing_admin_gate(real_admin_gate, real_login_gate):
    """新增的管理页必须挂同一道闸门 —— 不许因为「只是看一眼」就放宽。"""
    anonymous = call(admin.routing_admin_overview_page(make_request(path="/admin")))
    assert anonymous.status_code == 302
    assert anonymous.headers["location"].endswith("/admin/login")

    admitted = call(admin.routing_admin_overview_page(
        make_request(path="/admin", cookies=f"admin_auth={ADMIN_PASSWORD}")))
    assert admitted.status_code == 200


def test_the_overview_page_is_refused_outside_the_ip_whitelist(real_admin_gate, real_login_gate,
                                                               monkeypatch):
    """白名单是入口级的：不在名单里的来源连总览页都看不到。"""
    monkeypatch.setattr(admin, "admin_ip_whitelist", ["10.0.0.0/8"])

    with pytest.raises(HTTPException) as excinfo:
        call(admin.routing_admin_overview_page(
            make_request(path="/admin", cookies=f"admin_auth={ADMIN_PASSWORD}")))
    assert excinfo.value.status_code == 403


def test_the_overview_page_is_disabled_without_an_admin_password(real_admin_gate, real_login_gate,
                                                                 monkeypatch):
    """未配置 ADMIN_PASSWORD 时后台接口一律 503，总览页不是例外。"""
    monkeypatch.setattr(admin, "admin_password", "")

    with pytest.raises(HTTPException) as excinfo:
        call(admin.routing_admin_overview_page(make_request(path="/admin")))
    assert excinfo.value.status_code == 503


@pytest.mark.parametrize("path,handler,query", [
    ("/admin/api/system/summary", "routing_admin_system_summary", ""),
    ("/admin/api/system/metrics", "routing_admin_system_metrics", "window=5min"),
    ("/admin/api/events", "routing_admin_events", "limit=20"),
])
def test_every_overview_api_is_behind_the_admin_boundary(path, handler, query, real_admin_gate):
    with pytest.raises(HTTPException) as excinfo:
        call(getattr(admin, handler)(make_request(query=query, path=path)))
    assert excinfo.value.status_code == 401


def test_the_overview_routes_are_mounted_at_the_documented_paths():
    """§4.0 / §6.2 的路径必须真的挂在 app 上（含 api_prefix 变体）。"""
    from app import app
    from utils.configs import api_prefix
    paths = {getattr(route, "path", "") for route in app.routes}
    for path in ("/admin", "/admin/api/system/summary", "/admin/api/system/metrics",
                 "/admin/api/events"):
        assert path in paths, path
        if api_prefix:
            assert f"/{api_prefix}{path}" in paths, path


# --------------------------------------------------------------- 四组计数：账号

def test_account_counters_come_from_the_circuit_snapshot():
    seed_accounts(count=3)
    accounts = summary_of()["accounts"]
    assert accounts["available"] is True
    assert accounts["total"] == 3
    assert accounts["normal"] == 3
    assert accounts["backoff"] == 0


def test_an_open_account_is_counted_as_backing_off():
    seed_accounts(count=2, circuit_state="OPEN", error_kind=circuit.REASON_RATE_LIMIT)
    accounts = summary_of()["accounts"]
    assert accounts["backoff"] == 1
    assert accounts["normal"] == 1
    assert accounts["challenge"] == 0


def test_a_challenge_account_is_counted_apart_from_a_plain_backoff():
    """§1.2 第 7 行：挑战退服是独立一档，不能混进「退避中」。"""
    seed_accounts(count=2, circuit_state="OPEN", error_kind=circuit.REASON_POW)
    accounts = summary_of()["accounts"]
    assert accounts["challenge"] == 1
    assert accounts["backoff"] == 0


def test_a_dead_account_is_counted_once_in_its_own_bucket():
    tokens = seed_accounts(count=2)
    circuit.mark_dead(tokens[0], circuit.REASON_AUTH_INVALID)
    try:
        accounts = summary_of()["accounts"]
        assert accounts["dead"] == 1
        assert accounts["normal"] == 1
        # 死号同时出现在熔断表与死号登记里：两个桶不能把它数两遍
        assert (accounts["normal"] + accounts["backoff"] + accounts["challenge"]
                + accounts["half_open"] + accounts["dead"]) == accounts["total"]
    finally:
        forget_dead(*tokens)


def test_the_account_counters_are_anonymous():
    """§5.8 / §7：账号只以不可逆摘要出现，token 本身不进行任何响应。"""
    tokens = seed_accounts(count=1)
    circuit.mark_dead(tokens[0], circuit.REASON_AUTH_INVALID)
    try:
        blob = json.dumps(summary_of(), ensure_ascii=False)
        assert tokens[0] not in blob
        assert tokens[0][:32] not in blob, "token 前缀不是脱敏，不许出现"
    finally:
        forget_dead(*tokens)


# --------------------------------------------------------------- 四组计数：节点

def test_node_counters_come_from_the_node_snapshot(monkeypatch):
    patch_nodes(monkeypatch, [
        node_row("healthy", node_id="node-a"),
        node_row("healthy", node_id="node-b"),
        node_row("degraded", node_id="node-c"),
    ])
    nodes = summary_of()["nodes"]
    assert nodes["available"] is True
    assert nodes["total"] == 3
    assert nodes["healthy"] == 2
    assert nodes["degraded"] == 1
    assert nodes["unusable"] == 0


def test_a_degraded_node_raises_an_alert_with_its_real_age(monkeypatch):
    """§4.1 的告警条：`节点 node-3 已 degraded 8 分钟` —— 时间来自真实 state_since。"""
    patch_nodes(monkeypatch, [node_row("degraded", node_id="node-c", since=time.time() - 480)])
    summary = summary_of()
    assert summary["alerts"], "降级节点必须出现在告警里"
    text = " ".join(alert["text"] for alert in summary["alerts"])
    assert "node-c" in text
    assert "8" in text and "分钟" in text


# --------------------------------------------------------------- 四组计数：席位

def test_seat_counters_come_from_the_seat_snapshot(monkeypatch, db):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 5, raising=False)
    store.upsert_user("seed-a", plan_type="plus", status="active", current_account="")
    store.upsert_user("seed-b", plan_type="plus", status="holding", current_account="")
    store.upsert_user("seed-c", plan_type="plus", status="frozen", current_account="")
    store.upsert_account("acct-1", plan_type="plus", status="healthy")
    prepared_memory_off("acct-1")
    store.upsert_account("acct-2", plan_type="plus", status="unhealthy")

    seats = summary_of()["seats"]
    assert seats["available"] is True
    assert seats["occupied"] == 0, "未绑定任何账号的旧用户不虚构占位"
    assert seats["capacity"] == 0 and seats["idle"] == 1
    assert seats["vacant"] == 0


def test_an_unreadable_source_is_reported_unavailable_and_never_invented(monkeypatch, db):
    """取不到就写「不可用」：一个编造的容量数字比一句「不可用」危险得多。"""
    def boom(*args, **kwargs):
        raise store.StoreError("seat occupancy lookup unavailable")
    from utils import pool_inventory
    monkeypatch.setattr(pool_inventory, "snapshot", boom)

    body = summary_of()
    seats = body["seats"]
    assert seats["available"] is False
    assert seats["occupied"] is None and seats["capacity"] is None and seats["vacant"] is None
    assert seats["reason"]
    assert len(json.dumps(body)) > 0

    assert "不可用" in overview_html()


def test_an_unreadable_node_registry_is_reported_unavailable(monkeypatch):
    def boom():
        raise RuntimeError("node registry unavailable")
    monkeypatch.setattr(ph, "snapshot_all_nodes", boom)

    nodes = summary_of()["nodes"]
    assert nodes["available"] is False
    assert nodes["healthy"] is None and nodes["total"] is None


# ---------------------------------------------------------- 请求：通过率与拒绝率

def test_rates_fall_back_to_the_process_basis_until_two_samples_exist(monkeypatch):
    patch_requests(monkeypatch, 1000, 40)
    requests = summary_of()["requests"]
    assert requests["basis"] == "process"
    assert requests["available"] is True
    assert requests["pass_rate"] == pytest.approx(0.96)
    assert requests["denial_rate"] == pytest.approx(0.04)


def test_rates_use_the_delta_between_two_samples(monkeypatch):
    patch_requests(monkeypatch, 1000, 40)
    summary_of()
    patch_requests(monkeypatch, 1100, 45)
    requests = summary_of()["requests"]
    assert requests["basis"] == "window"
    assert requests["attempts"] == 100 and requests["denied"] == 5
    assert requests["pass_rate"] == pytest.approx(0.95)
    assert requests["denial_rate"] == pytest.approx(0.05)
    assert requests["window_s"] == admin.METRICS_WINDOW_S


def test_rates_say_unavailable_when_the_window_has_no_traffic(monkeypatch):
    patch_requests(monkeypatch, 1000, 40)
    summary_of()
    requests = summary_of()["requests"]
    assert requests["available"] is False
    assert requests["pass_rate"] is None
    assert requests["reason"]


def test_rates_say_unavailable_when_the_counters_were_reset(monkeypatch):
    """进程内计数器被重置（重启/复位）时，负增量必须被识别成「不可用」而不是负比率。"""
    patch_requests(monkeypatch, 1000, 40)
    summary_of()
    patch_requests(monkeypatch, 10, 1)
    requests = summary_of()["requests"]
    assert requests["available"] is False
    assert requests["pass_rate"] is None


def test_the_metrics_endpoint_rejects_an_unknown_window():
    with pytest.raises(HTTPException) as excinfo:
        metrics_of(window="42y")
    assert excinfo.value.status_code == 400


def test_the_metrics_endpoint_returns_the_rejection_distribution(monkeypatch):
    patch_requests(monkeypatch, 200, 20, by_category={"account_open": 12, "node_degraded": 8})
    body = metrics_of()
    assert body["window"] == "5min"
    assert body["window_s"] == admin.METRICS_WINDOW_S
    assert body["rejections"]["by_category"]["account_open"] == 12
    assert body["rejections"]["by_category"]["node_degraded"] == 8
    assert body["requests"]["denied"] == 20


def test_an_hour_window_is_actually_counted_as_an_hour(monkeypatch):
    """认领了哪个窗口就按哪个窗口算：响应里的 window_s 不能只是标签。"""
    body = metrics_of(window="1h")
    assert body["window"] == "1h"
    assert body["window_s"] == 3600
    assert body["requests"]["window_s"] == 3600


# ------------------------------------------------------------ 事件流（§4.1 第三块）

def test_the_event_stream_parses_the_documented_operational_kinds():
    """降级 / 熔断 / 迁移 / 拒绝 —— 四类都要能从运行日志的匿名行里读出来。"""
    logging.warning("[antiban] circuit OPEN anon:0123456789ab reason=rate_limit")
    logging.warning("[antiban] admission denied: account_open [account_open] -> 503 "
                    "(anon:0123456789ab)")
    logging.warning("[proxy][node] node-w6a1 degraded: 3 consecutive probe failures "
                    "(threshold 3); no new accounts will be assigned")
    logging.warning("[proxy][migrate] sweep: migrated=2 candidates=3 "
                    "reasons={'node_degraded': 2}")

    events = events_of()
    kinds = {event["kind"] for event in events["events"]}
    assert {"circuit_open", "denial", "node_degraded", "migration"} <= kinds
    for event in events["events"]:
        assert event["text"] and isinstance(event["ts"], (int, float))


def test_the_event_stream_keeps_only_digests_and_bounded_enums():
    """日志行只按**严格形状**解析，取出来的字段是摘要与枚举；其余一律丢弃。"""
    logging.warning("[antiban] circuit OPEN anon:deadbeefcafe reason=pow_challenge")
    logging.error("[proxy] probe failed for %s upstream said: boom", FAKE_PROXY_URL)

    events = events_of()["events"]
    blob = json.dumps(events, ensure_ascii=False)
    assert FAKE_PROXY_PASSWORD not in blob
    assert FAKE_PROXY_HOST not in blob
    assert "socks5h://" not in blob
    assert "upstream said" not in blob


def test_the_event_stream_does_not_copy_raw_log_text():
    """事件文本由模板拼装，不搬运原文 —— 原文里可能出现任何东西。"""
    logging.warning("[antiban] circuit OPEN anon:aaaaaaaaaaaa reason=rate_limit "
                    "extra=should-not-survive")
    events = events_of()["events"]
    assert all("extra=should-not-survive" not in event["text"] for event in events)


def test_the_event_stream_limit_is_bounded():
    body = events_of(limit=100000)
    assert body["limit"] <= admin.MAX_EVENT_LIMIT
    assert len(body["events"]) <= body["limit"]


# ------------------------------------------------------------- 不回显凭据（硬约束）

def test_the_overview_never_echoes_tokens_proxies_or_credentials(monkeypatch, db):
    tokens = seed_accounts(count=2)
    circuit.mark_dead(tokens[0], circuit.REASON_AUTH_INVALID)
    try:
        logging.warning("[antiban] circuit OPEN anon:0011223344ff reason=rate_limit")
        logging.error("[proxy] node probe failed: %s", FAKE_PROXY_URL)

        summary = json.dumps(summary_of(), ensure_ascii=False)
        events = json.dumps(events_of(), ensure_ascii=False)
        html = overview_html()
        for blob in (summary, events, html):
            assert FAKE_TOKEN not in blob
            assert FAKE_PROXY_PASSWORD not in blob
            assert FAKE_PROXY_HOST not in blob
            assert "socks5h://" not in blob
        for token in tokens:
            assert token not in summary and token not in html
    finally:
        forget_dead(*tokens)


def test_the_overview_page_never_renders_the_admin_password(real_admin_gate, real_login_gate):
    """页面不得回显管理员口令（口令就是 cookie 值）。"""
    html = page_text(call(admin.routing_admin_overview_page(
        make_request(path="/admin", cookies=f"admin_auth={ADMIN_PASSWORD}"))))
    assert ADMIN_PASSWORD not in html


# ------------------------------------------------------- 同一套设计系统（§2.2 / W6-L）

def test_every_admin_page_extends_the_one_base_layout():
    for name in ("admin_login.html", "admin_orders.html", "admin_payments.html",
                 "admin_overview.html"):
        source = (TEMPLATES_DIR / name).read_text(encoding="utf-8")
        assert '{% extends "admin_base.html" %}' in source, name
    base = (TEMPLATES_DIR / "admin_base.html").read_text(encoding="utf-8")
    assert '{% extends "base.html" %}' in base, "管理后台也必须继承唯一布局基类（§2.2）"


def test_the_admin_templates_carry_no_cdn_no_gradient_and_no_character_icons():
    """§2.2 硬约束：关键路径零外网依赖、无渐变、无字符图标、无彩色变量。"""
    for name in ADMIN_TEMPLATES:
        source = (TEMPLATES_DIR / name).read_text(encoding="utf-8")
        assert "cdn.tailwindcss.com" not in source, name
        assert "tailwindcss" not in source.lower(), name
        assert "chart.js" not in source.lower(), name
        assert "gradient" not in source.lower(), name
        for char_icon in "⌂▣⇅⇄◎¥☷":
            assert char_icon not in source, f"{name} 用了字符图标 {char_icon}"
        if name != "admin_login.html":  # 登录页的 Turnstile widget 是既有鉴权设施
            assert "cloudflare.com" not in source, name


def test_the_admin_templates_keep_a_compact_non_pill_corner_scale():
    """A 方案允许紧凑圆角；后台页面不能退化成大圆角卡片。"""
    for name in ADMIN_TEMPLATES:
        source = (TEMPLATES_DIR / name).read_text(encoding="utf-8")
        assert "--brand" not in source and "--panel" not in source, name
        for radius in re.findall(r"border-radius:\s*([^;]+);", source):
            value = radius.strip().lower()
            if value.endswith("px"):
                assert 0 <= float(value.removesuffix("px")) <= 10, f"{name}: {radius}"


def test_the_overview_uses_inline_svg_icons_and_shape_based_status():
    """§4.0 导航图标一律内联 SVG；§2.3 状态用「形状 + 文案」。"""
    html = overview_html()
    assert "<svg" in html
    assert "●" in html or "○" in html
    assert "<img" not in html


def test_the_admin_nav_links_only_to_pages_that_exist():
    """设计文档里的号池 / 节点 / 访问保护等页由 W6-B..K 建；现在只链接已存在的路径。"""
    from app import app
    from utils.configs import api_prefix
    registered = {getattr(route, "path", "") for route in app.routes}
    html = overview_html()
    links = set(re.findall(r'href="([^"#]*)"', html))
    admin_links = [link for link in links if "/admin" in link]
    assert admin_links, "总览页应当有后台导航"
    for link in admin_links:
        path = link.split("?")[0]
        if api_prefix and path.startswith(f"/{api_prefix}/"):
            path = path[len(api_prefix) + 1:]
        assert path in registered, f"导航链接指向不存在的路径：{link}"


def test_the_overview_page_is_served_uncached():
    """运营页读的是当前状态，不许被浏览器或中间层缓存。"""
    response = call(admin.routing_admin_overview_page(
        make_request(path="/admin", cookies=f"admin_auth={ADMIN_PASSWORD}")))
    assert response.status_code == 200
    assert response.headers.get("cache-control") == "no-store"


# ------------------------------------------------------------- 页面渲染：四块面板

def test_the_page_renders_the_four_counter_groups_and_the_three_panels(monkeypatch, db):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 5, raising=False)
    seed_accounts(count=2)
    store.upsert_account("acct-1", plan_type="plus", status="healthy")
    prepared_memory_off("acct-1")
    store.upsert_user("seed-a", plan_type="plus", status="active", current_account="")
    patch_nodes(monkeypatch, [node_row("healthy")])
    patch_requests(monkeypatch, 200, 10)

    html = overview_html()
    for label in ("账号", "节点", "席位", "请求", "通过率"):
        assert label in html, label
    for panel in ("实时吞吐", "拒绝原因分布", "近期事件"):
        assert panel in html, panel


def test_throughput_is_unavailable_until_there_are_enough_samples(monkeypatch):
    """§4.1 的折线靠采样：两个速率点才画得出线，只有一两次采样时只能写「不可用」。"""
    patch_requests(monkeypatch, 500, 10)
    assert "采样速率点不足" in overview_html()
    assert "采样速率点不足" in overview_html()

    patch_requests(monkeypatch, 560, 12)
    html = overview_html()
    assert "采样速率点不足" not in html
    assert "<polyline" in html
    assert "峰值" in html


def test_the_seat_row_reads_sold_over_capacity(monkeypatch, db):
    """B2 的判据：席位行是「已售 x/y + 空置」，不是两个各自为政的数字。"""
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 4, raising=False)
    store.upsert_user("seed-a", plan_type="plus", status="active", current_account="")
    store.upsert_account("acct-1", plan_type="plus", status="healthy")
    prepared_memory_off("acct-1")

    html = overview_html()
    assert "现有可售余位" in html and "空闲账号" in html
    assert "1/4" not in html, "空闲账号不能冒充已承诺车型"


def test_the_two_rates_add_up_to_one(monkeypatch):
    """B2 的判据：通过率与拒绝率之和约等于 100%（同一个值派生，不是各自取整）。"""
    patch_requests(monkeypatch, 1000, 37)
    requests = summary_of()["requests"]
    assert requests["pass_rate"] + requests["denial_rate"] == pytest.approx(1.0, abs=1e-4)


def test_the_alert_area_says_so_instead_of_rendering_nothing(monkeypatch, db):
    """空着的告警区与「这块还没接上」在页面上长得一样，所以无告警也要有一行。"""
    monkeypatch.setattr(configs, "enable_antiban", True)
    seed_accounts(count=1)
    store.upsert_account("available", plan_type="plus", status="healthy")
    prepared_memory_off("available")
    patch_nodes(monkeypatch, [node_row("healthy")])
    patch_requests(monkeypatch, 100, 1)

    html = overview_html()
    assert "当前无待处理告警" in html


def test_the_overview_polls_without_any_third_party_script():
    """§8：本轮不做 SSE，轮询够用；但轮询不许拉第三方脚本进来。"""
    source = (TEMPLATES_DIR / "admin_overview.html").read_text(encoding="utf-8")
    assert "setInterval" in source
    assert "fetch(" in source or "location.reload" in source
    assert "http://" not in source and "https://" not in source


# ----------------------------------------------------------- 既有管理页迁移的回归

def test_admin_login_is_independent_of_user_turnstile(monkeypatch, real_login_gate):
    """用户侧启用人机校验也不应影响管理员密码登录。"""
    monkeypatch.setattr(configs, "turnstile_site_key", "")
    plain = page_text(call(admin.routing_admin_login_page(make_request(path="/admin/login"))))
    assert "cf-turnstile" not in plain
    assert "<svg" in plain, "登录页也要落在同一套设计系统上"

    monkeypatch.setattr(configs, "turnstile_site_key", "1x00000000000000000000AA")
    monkeypatch.setattr(configs, "turnstile_secret_key", "1x0000000000000000000000000000000AA")
    widget = page_text(call(admin.routing_admin_login_page(make_request(path="/admin/login"))))
    assert "cf-turnstile" not in widget
    assert "challenges.cloudflare.com" not in widget


def test_the_admin_login_page_still_posts_to_the_admin_login_route(real_login_gate):
    html = page_text(call(admin.routing_admin_login_page(make_request(path="/admin/login"))))
    assert 'name="password"' in html
    assert "/admin/login" in html


def test_login_lands_on_the_overview_through_real_http(real_login_gate):
    """B1 的判据：口令正确 → 302 落在 ``/admin``，并且这一页真的渲染得出来。

    走真实 HTTP（TestClient）而不是直接调函数：cookie 是否落地、重定向目标对不对、
    页面在真实 ``CsrfTemplates`` 下能不能渲染，三件事只有在一次完整请求里才同时成立。
    """
    from fastapi import FastAPI
    from fastapi.responses import HTMLResponse
    from fastapi.testclient import TestClient

    api = FastAPI()
    api.add_api_route("/admin/login", admin.routing_admin_login_page,
                      methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/admin/login", admin.routing_admin_login_submit, methods=["POST"])
    api.add_api_route("/admin", admin.routing_admin_overview_page,
                      methods=["GET"], response_class=HTMLResponse)
    with TestClient(api, follow_redirects=False) as client:
        assert client.get("/admin/login").status_code == 200
        response = client.post("/admin/login", data={"password": ADMIN_PASSWORD})
        assert response.status_code == 302
        assert response.headers["location"] == "/admin"
        assert response.cookies.get(admin.ADMIN_COOKIE_NAME) == ADMIN_PASSWORD

        page = client.get("/admin")
        assert page.status_code == 200
        assert "系统总览" in page.text
        assert "账号" in page.text and "节点" in page.text


def test_the_orders_page_still_renders_with_its_inline_script(monkeypatch):
    """W6-L 迁移后的订单页：整页可渲染，且 basePath 仍是合法 JS 字面量。"""
    monkeypatch.setattr(admin, "admin_password", ADMIN_PASSWORD)
    monkeypatch.setattr(admin, "admin_ip_whitelist", [])
    monkeypatch.setattr(admin, "admin_ip_whitelist_bypass_file", "")
    admin.rate_limit_buckets.clear()
    html = page_text(call(admin.routing_admin_orders_page(
        make_request(path="/admin/orders", cookies=f"admin_auth={ADMIN_PASSWORD}"))))
    assert "订单与支付" in html
    assert "const basePath = " in html
    assert "&#34;" not in html


def test_the_payments_page_still_renders_under_a_plain_template_engine(monkeypatch):
    """既有测试用 ``Jinja2Templates``（没有 CSRF 注入）渲染这一页，迁移后仍要能渲染。"""
    import app as app_module
    from fastapi.templating import Jinja2Templates
    from gateway import admin_payments
    monkeypatch.setattr(app_module, "templates",
                        Jinja2Templates(directory=str(TEMPLATES_DIR)))

    response = call(admin_payments.page(make_request(path="/admin/payments")))
    assert response.status_code == 200
    body = response.body.decode("utf-8")
    assert "支付设置" in body
    assert "cdn.tailwindcss.com" not in body
