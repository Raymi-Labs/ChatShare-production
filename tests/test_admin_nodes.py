"""W6-F · 代理管理（``/admin/nodes``）：列表 / 导入 / 导出。

规格来源（断言全部由设计文档派生，不复述实现细节）：
  * ``docs/INTERFACE_DESIGN.md`` §4.3.1 代理模型（不可变短 ID、入口与出口分开建模）
  * §4.3.2 列表：12 个必需列 + 4 个可折叠进阶列；筛选（状态 / 类型 / 国家 / 分组 /
    标签 / **绑定账号数，含「绑定数为 0」**）；排序（延迟 / 成功率 / 绑定数 / 最后检测）
  * §4.3.3 导入：粘贴 / 文件 / 订阅 URL；默认协议；格式容错清单；去重键
    ``(scheme, host, port, username)``；四类计数；失败清单可下载；订阅增量差异报告 +
    「被移除但仍有绑定」进入待处理而非静默删除
  * §4.3.4 测速与健康：**失败必须显示 ``timeout``，不能显示 0 或空白**；
    降级的动作表现是「已停止分配新账号」标签，不是从列表消失
  * §4.3.5 双向可查：代理列表有「绑定账号数」列且可筛选
  * §4.3.6 删除：二次确认 + 先检查绑定 + 填原因 + 审计
  * §4.3.7 凭据脱敏：默认打码 ``user:••••``，点「显示」才展开，导出含凭据需单独
    权限并写审计
  * §5.1 导入五阶段与上限（代理：粘贴 500 行 / 文件 4 MiB；**超限明确拒绝，
    不得静默截断**）
  * §5.2 格式容错清单（全角分隔符 / CRLF / 首尾空格 / 无协议前缀 / IPv6 方括号 /
    行尾内联备注 / 空行与注释行）
  * §5.4 导出三档；§5.5 审计；§5.7 幂等键；§5.8 读操作匿名化
  * §6.2 数据契约 ``GET /admin/api/nodes``
  * ``docs/BROWSER_ACCEPTANCE.md`` B8 / B9 / D3（验收场景），以及 §1.6 的锚点
    （代理行内操作按钮名：测试 / 编辑 / 禁用 / 删除）

三处与验收文档的已知分歧，写在这里而不是悄悄绕过：
  1. **B9 的样例行 1 与行 10 不同 scheme**（``socks5://…`` vs ``http://…``），
     却被要求计入「跳过重复」。设计文档 §4.3.3 与 §5.3 把去重键钉死为
     ``(scheme, host, port, username)``，按该口径二者是**两条不同的代理**。
     本文件按设计文档实现，并把这一条单独断言（见
     ``test_the_same_host_under_a_different_scheme_is_a_different_node``）。
     「跳过重复」在同 scheme 的真重复行上单独测。
  2. **失败清单的「原文」按脱敏后输出**：清单是页面上的可下载产物（§5.8 读操作
     匿名化 / §7.2 只出现不可逆摘要），内嵌凭据的行不能原样回显。
  3. 页面上「12 个必需列」之外还有一张可折叠的进阶列表格；断言是包含关系（⊇），
     见 §1.7 第 2 条。

隔离：不发网络请求（订阅拉取与探针是替身），不读真实 ``data/``（conftest 已 chdir
到临时目录）。
"""

import asyncio
import io
import json
import re
import time
from pathlib import Path

import pytest
from fastapi import HTTPException
from jinja2 import FileSystemLoader
from starlette.datastructures import UploadFile
from starlette.requests import Request

from app import templates
from gateway import admin, admin_nodes
from utils import audit, globals as app_globals, store, user_csrf
from utils import node_probe
from utils import proxy_health as ph
from utils import proxy_probe
from utils import routing

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = PROJECT_ROOT / "templates"
ADMIN_TEMPLATE = TEMPLATES_DIR / "admin_nodes.html"
ADMIN_PASSWORD = "test-admin-password"

# 真实闸门（autouse 的 ``authorized`` 会把它换掉，边界用例再换回来）。
REAL_REQUIRE_ADMIN_AUTH = admin.require_admin_auth
# 真实 CSRF 校验（autouse 的 ``csrf_passes`` 会把它换掉）。
REAL_CSRF_VERIFY = user_csrf.verify

# 合成凭据：断言「它们不出现在页面/导出（脱敏档）里」，而不是断言真值。
FAKE_USER = "ba-user"
FAKE_PASS = "w6f-secret-pass"
FAKE_HOST = "10.0.0.9"
FAKE_PORT = 1080
FAKE_URL = f"socks5://{FAKE_USER}:{FAKE_PASS}@{FAKE_HOST}:{FAKE_PORT}"

# B9 的粘贴样本，逐字来自验收文档。
B9_SAMPLE = "\n".join([
    "socks5://ba_user:ba_pass@10.0.0.1:1080",
    "http://10.0.0.2:8080:ba_user:ba_pass",
    "10.0.0.3:8000",
    "10.0.0.4:8000:ba_user:ba_pass",
    "[2001:db8::1]:8000:ba_user:ba_pass",
    "2001:db8::2:8000",
    "http://ba_user:ba_pass@10.0.0.5:3128 {香港-住宅}",
    "http：//ba_user：ba_pass@10.0.0.6：8080",
    "  http://ba_user:ba_pass@10.0.0.7:3128  ",
    "http://ba_user:ba_pass@10.0.0.1:1080",
])

# 12 个必需列（§4.3.2 的表头顺序），归一化后比较。
REQUIRED_COLUMNS = ["ID", "别名", "类型", "协议", "入口", "国家", "状态",
                    "延迟", "成功率", "绑定账号数", "最后检测", "操作"]
ADVANCED_COLUMNS = ["最后使用时间", "检测次数", "备注", "供应商"]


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
    """页面自带鉴权（不走 ``require_admin_auth``），夹具只把环境摆干净。"""
    monkeypatch.setattr(admin, "admin_password", ADMIN_PASSWORD)
    monkeypatch.setattr(admin, "admin_ip_whitelist", [])
    monkeypatch.setattr(admin, "admin_ip_whitelist_bypass_file", "")
    admin.rate_limit_buckets.clear()
    yield
    admin.rate_limit_buckets.clear()


@pytest.fixture(autouse=True)
def csrf_passes(monkeypatch):
    """写操作的 CSRF 走真实 double-submit；除专门的 CSRF 用例外先放行。"""
    monkeypatch.setattr(user_csrf, "verify", lambda request, token: None)


@pytest.fixture(autouse=True)
def clean_node_state(monkeypatch):
    """节点状态、探针读数、路由配置与元数据都是进程内 / 共享态，每个用例一份干净起点。"""
    import gateway.admin_nodes as mod
    proxy_probe._nodes.clear()
    node_probe._measurements.clear()
    mod._previews.clear()
    mod._idempotency.clear()
    app_globals.routing_config = {
        "proxies": [], "groups": [], "bindings": {}, "account_meta": {}, "updated_at": None,
    }
    store.set_meta(admin_nodes.META_KEY, "{}")
    yield
    proxy_probe._nodes.clear()
    node_probe._measurements.clear()
    mod._previews.clear()
    mod._idempotency.clear()


# --------------------------------------------------------------------------- 替身

def make_request(method="GET", *, path="/admin/nodes", query="", cookies=None, body=b""):
    state = {"sent": False}

    async def receive():
        if not state["sent"]:
            state["sent"] = True
            return {"type": "http.request", "body": body, "more_body": False}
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


def page_html(path="/admin/nodes", query="legacy=1") -> str:
    """页面走**真实**的 cookie 判定，只把 ``require_admin_auth`` 那一层夹具化。"""
    response = call(admin_nodes.page(make_request(
        path=path, query=query, cookies=f"admin_auth={ADMIN_PASSWORD}")))
    return response.body.decode("utf-8")


def payload_of(awaitable):
    return json.loads(awaitable.body)


def seed_proxy(url=FAKE_URL, name=None, **extra):
    entry = {"id": f"proxy-{len(app_globals.routing_config['proxies']) + 1}",
             "name": name or f"{FAKE_HOST}:{FAKE_PORT}", "proxy_url": url}
    entry.update(extra)
    app_globals.routing_config["proxies"].append(entry)
    return entry


def seed_binding(proxy_url, token):
    app_globals.routing_config["bindings"][token] = {
        "group": "Group A", "proxy_name": "n", "proxy_url": proxy_url,
        "updated_at": "2026-09-15T00:00:00Z", "note": "",
    }


def patch_nodes(monkeypatch, rows):
    monkeypatch.setattr(ph, "snapshot_all_nodes", lambda: list(rows))


def node_row(state="healthy", digest="socks5://proxy:aaaa11112222", **over):
    row = {"node_id": digest, "state": state, "account_count": 0,
           "probe_success_count": 0, "probe_failure_count": 0, "fail_streak": 0,
           "latency_ms": None, "state_since": time.time() - 60,
           "last_probe_ts": None, "success_rate": None, "latency_ema": None}
    row.update(over)
    return row


def patch_measurement(monkeypatch, url, ok=True, latency_ms=120.0, ts=None):
    record = {"ok": ok, "tier": 2, "latency_ms": latency_ms, "ts": ts or time.time()}
    monkeypatch.setattr(node_probe, "last_measurement",
                        lambda proxy_url: dict(record) if str(proxy_url) == url else None)


def rows_of(filters=None, sort=None):
    return call(admin_nodes.collect_nodes(filters or {}, sort or {}))


def import_preview(content=B9_SAMPLE, default_scheme="socks5", **kw):
    return call(admin_nodes.import_nodes(
        make_request(method="POST"), phase="preview", content=content,
        default_scheme=default_scheme, csrf_token="t", **kw))


def import_commit(preview_id, content="", idempotency_key="k1", default_scheme="socks5", **kw):
    return call(admin_nodes.import_nodes(
        make_request(method="POST"), phase="commit", content=content, preview_id=preview_id,
        idempotency_key=idempotency_key, default_scheme=default_scheme, csrf_token="t", **kw))


def upload(name, text):
    return UploadFile(file=io.BytesIO(text.encode("utf-8")), filename=name, size=len(text))


# =========================================================================== 1 · 鉴权

def test_the_page_requires_the_admin_cookie(real_login_gate):
    """未登录访问页面 → 跳登录页，而不是渲染内容（§4.0 沿用现有鉴权）。"""
    response = call(admin_nodes.page(make_request(cookies="")))
    assert response.status_code == 302
    assert response.headers["location"] == admin.admin_login_path()


def test_the_page_is_refused_outside_the_ip_whitelist(real_login_gate, monkeypatch):
    monkeypatch.setattr(admin, "admin_ip_whitelist", ["203.0.113.7"])
    with pytest.raises(HTTPException) as exc:
        call(admin_nodes.page(make_request()))
    assert exc.value.status_code == 403


def test_the_page_is_disabled_without_an_admin_password(real_login_gate, monkeypatch):
    monkeypatch.setattr(admin, "admin_password", "")
    with pytest.raises(HTTPException) as exc:
        call(admin_nodes.page(make_request()))
    assert exc.value.status_code == 503


@pytest.mark.parametrize("handler,kwargs", [
    (admin_nodes.data, {}),
    (admin_nodes.import_nodes, {"phase": "preview", "content": ""}),
    (admin_nodes.import_report, {"preview_id": "pv-x"}),
    (admin_nodes.subscription_fetch, {"url": "http://127.0.0.1:1/list"}),
    (admin_nodes.test_node, {"node_id": "px-1"}),
    (admin_nodes.reveal_node, {"node_id": "px-1"}),
    (admin_nodes.edit_node, {"node_id": "px-1"}),
    (admin_nodes.set_disabled, {"node_id": "px-1", "disabled": "true"}),
    (admin_nodes.delete_node, {"node_id": "px-1", "reason": "r", "confirm": "px-1"}),
    (admin_nodes.export_masked, {}),
    (admin_nodes.export_credentials, {"password": ADMIN_PASSWORD, "count": "0"}),
])
def test_every_write_and_read_api_is_behind_the_admin_boundary(handler, kwargs, real_admin_gate):
    with pytest.raises(HTTPException) as exc:
        call(handler(make_request(method="POST"), **kwargs))
    assert exc.value.status_code == 401


def test_the_nodes_routes_are_mounted_at_the_documented_paths():
    """§6.2 的数据契约路径与 §4.0 的页面路径都要在路由表里。"""
    from app import app
    paths = {getattr(route, "path", "") for route in app.routes}
    assert "/admin/nodes" in paths
    assert "/admin/api/nodes" in paths
    assert "/admin/nodes/import" in paths
    assert "/admin/nodes/export" in paths
    assert "/admin/nodes/import/report" in paths


def test_the_page_is_served_uncached(real_login_gate):
    response = call(admin_nodes.page(make_request(cookies=f"admin_auth={ADMIN_PASSWORD}")))
    assert response.headers.get("cache-control") == "no-store"


# =========================================================================== 2 · 设计系统

def test_the_page_extends_the_shared_admin_layout():
    text = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    assert '{% extends "admin_base.html" %}' in text


def test_the_template_has_no_cdn_no_gradient_and_no_character_icon():
    text = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    for banned in ("http://cdn", "https://cdn", "unpkg", "jsdelivr", "cdnjs",
                   "googleapis", "gradient("):
        assert banned not in text, banned
    # §2.2：图标一律内联 SVG，字符图标（⌂ ▣ ⇅ ⇄ ◎ ¥ ☷）是明令禁止的反模式。
    for char in ("⌂", "▣", "⇅", "⇄", "◎", "¥", "☷"):
        assert char not in text, char


def test_the_page_defines_no_palette_of_its_own():
    text = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    assert "--gray-4" not in text
    assert not re.search(r"#[0-9a-fA-F]{6}", text), "颜色值应来自 _theme.css 的变量"


def test_the_page_renders_the_twelve_required_columns(monkeypatch):
    seed_proxy()
    html = page_html()
    header = html.split("</thead>")[0]
    for column in REQUIRED_COLUMNS:
        assert f">{column}<" in header or f">{column}</a>" in header, column


def test_the_advanced_columns_exist_in_a_collapsible_block(monkeypatch):
    """§4.3.2：进阶列（最后使用时间 / 检测次数 / 备注 / 供应商）以可折叠形式存在。"""
    seed_proxy()
    html = page_html()
    assert "<details" in html
    for column in ADVANCED_COLUMNS:
        assert column in html, column


def test_the_page_carries_the_documented_row_action_names():
    """§1.6 锚点：代理行内操作按钮用名词性可访问名 测试 / 编辑 / 禁用 / 删除。"""
    seed_proxy()
    html = page_html()
    row = html.split('class="node-row"', 1)[-1]
    for label in ("测试", "编辑", "禁用", "删除"):
        assert f">{label}<" in row, label


# =========================================================================== 3 · 列表数据

def test_the_row_identity_is_a_stable_short_id():
    """§4.3.1：id 是不可变短 ID，导入导出、批量更新、审计都以它对齐。"""
    seed_proxy()
    first = rows_of()["rows"][0]["id"]
    seed_proxy(url=f"socks5://user:pw@{FAKE_HOST}:{FAKE_PORT}")
    # 同一条代理（凭据不变）重复出现不会换 id
    assert rows_of()["rows"][0]["id"] == first
    assert re.fullmatch(r"px-[0-9a-f]{12}", first), first


def test_the_entry_column_is_host_and_port_without_credentials():
    """§4.3.2：入口列为 ``host:port``；凭据默认打码（§4.3.7）。"""
    seed_proxy()
    row = rows_of()["rows"][0]
    assert row["entry"] == f"{FAKE_USER}:••••@{FAKE_HOST}:{FAKE_PORT}"
    assert FAKE_PASS not in json.dumps(row)


def test_the_protocol_column_is_parsed_from_the_url():
    seed_proxy(url="socks5h://user:pw@10.0.0.1:1080")
    row = rows_of()["rows"][0]
    assert row["scheme"] == "socks5h"
    assert row["host"] == "10.0.0.1"
    assert row["port"] == 1080


def test_bound_account_count_comes_from_the_binding_reverse_index():
    """§4.3.5：反向可查——代理列表的绑定账号数来自账号→代理的绑定关系。"""
    seed_proxy()
    seed_proxy(url="socks5://10.0.0.10:1080", name="other")
    seed_binding(FAKE_URL, "tok-a")
    seed_binding(FAKE_URL, "tok-b")
    seed_binding("socks5://10.0.0.10:1080", "tok-c")
    by_host = {row["host"]: row["bound_account_count"] for row in rows_of()["rows"]}
    assert by_host == {FAKE_HOST: 2, "10.0.0.10": 1}


def test_bindings_filter_includes_the_zero_case(monkeypatch):
    """§4.3.2：绑定账号数（含「绑定数为 0」）必须是可筛选项。"""
    seed_proxy()
    seed_proxy(url="socks5://10.0.0.10:1080", name="unbound")
    seed_binding(FAKE_URL, "tok-a")
    html = page_html()
    assert "绑定数为 0" in html
    zero = rows_of({"bindings": "zero"})["rows"]
    assert [row["host"] for row in zero] == ["10.0.0.10"]
    some = rows_of({"bindings": "some"})["rows"]
    assert [row["host"] for row in some] == [FAKE_HOST]


def test_a_failed_probe_shows_timeout_not_zero(monkeypatch):
    """§4.3.4 硬要求：失败必须显示 ``timeout``，不能显示 0 或空白。"""
    seed_proxy()
    digest = admin_nodes.digest_of(FAKE_URL)
    patch_nodes(monkeypatch, [node_row(digest=digest, latency_ms=None,
                                       probe_failure_count=3, fail_streak=3,
                                       last_probe_ts=time.time())])
    patch_measurement(monkeypatch, FAKE_URL, ok=False, latency_ms=60000.0)
    row = rows_of()["rows"][0]
    assert row["latency_display"] == "timeout"
    assert row["latency_state"] == "timeout"


def test_a_node_that_was_never_probed_says_unavailable_not_zero(monkeypatch):
    """夹具缺失 / 未探测：显示「不可用」，不编造一个 0 或空白延迟。"""
    seed_proxy()
    patch_nodes(monkeypatch, [])
    monkeypatch.setattr(node_probe, "last_measurement", lambda url: None)
    row = rows_of()["rows"][0]
    assert row["latency_display"] == "不可用"
    assert row["latency_state"] == "unknown"
    assert row["success_rate_display"] == "不可用"
    assert row["last_checked_display"] == "不可用"


def test_a_successful_probe_shows_the_latency(monkeypatch):
    seed_proxy()
    patch_nodes(monkeypatch, [node_row(digest=admin_nodes.digest_of(FAKE_URL),
                                       latency_ms=120.0, success_rate=0.93,
                                       probe_success_count=13, probe_failure_count=1,
                                       last_probe_ts=time.time())])
    patch_measurement(monkeypatch, FAKE_URL, ok=True, latency_ms=118.0)
    row = rows_of()["rows"][0]
    assert row["latency_display"] == "118 ms"
    assert row["latency_state"] == "ok"
    assert row["success_rate_display"] == "93%"
    assert row["check_count"] == 14


def test_the_state_column_only_carries_the_four_documented_values(monkeypatch):
    """§4.3.2：状态 ∈ {healthy, degraded, unusable, disabled}。"""
    seed_proxy()
    patch_nodes(monkeypatch, [node_row(digest=admin_nodes.digest_of(FAKE_URL))])
    assert rows_of()["rows"][0]["state"] == "healthy"
    for state in ("degraded", "unusable"):
        patch_nodes(monkeypatch, [node_row(state=state,
                                           digest=admin_nodes.digest_of(FAKE_URL))])
        assert rows_of()["rows"][0]["state"] == state


def test_a_degraded_node_stays_in_the_list_with_a_no_new_accounts_label(monkeypatch):
    """§4.3.4 / D3：降级的动作表现是标签，不是节点从列表消失。"""
    seed_proxy()
    patch_nodes(monkeypatch, [node_row(state="degraded",
                                       digest=admin_nodes.digest_of(FAKE_URL))])
    rows = rows_of()["rows"]
    assert len(rows) == 1
    assert rows[0]["state_label"] == "降级"
    assert rows[0]["assignable"] is False
    assert rows[0]["assignable_label"] == "已停止分配新账号"
    page = page_html()
    assert "已停止分配新账号" in page
    assert "10.0.0.9:1080" in page, "降级节点必须仍在列表里"


def test_manual_disable_is_distinguishable_from_upstream_unusable(monkeypatch):
    """§4.2.1 的第 2 条同构约束：disabled（我们关的）与 unusable（上游关的）不合并。"""
    seed_proxy()
    digest = admin_nodes.digest_of(FAKE_URL)
    patch_nodes(monkeypatch, [node_row(state="unusable", digest=digest)])
    upstream = rows_of()["rows"][0]
    call(admin_nodes.set_disabled(make_request(method="POST"), node_id=upstream["id"],
                                  disabled="true", csrf_token="t"))
    disabled = rows_of()["rows"][0]
    assert disabled["state"] == "disabled"
    assert disabled["state"] != upstream["state"]
    assert disabled["state_label"] != upstream["state_label"]
    assert disabled["state_shape"] != upstream["state_shape"]


def test_the_state_filter_selects_one_bucket(monkeypatch):
    seed_proxy()
    seed_proxy(url="socks5://10.0.0.11:1080", name="b")
    digest_a = admin_nodes.digest_of(FAKE_URL)
    digest_b = admin_nodes.digest_of("socks5://10.0.0.11:1080")
    patch_nodes(monkeypatch, [node_row(state="degraded", digest=digest_a),
                              node_row(state="healthy", digest=digest_b)])
    assert [r["host"] for r in rows_of({"state": "degraded"})["rows"]] == [FAKE_HOST]
    assert [r["host"] for r in rows_of({"state": "healthy"})["rows"]] == ["10.0.0.11"]


def test_the_four_sortable_columns_change_the_row_order(monkeypatch):
    """§4.3.2：排序（延迟 / 成功率 / 绑定数 / 最后检测时间）——服务端白名单排序。"""
    seed_proxy()
    seed_proxy(url="socks5://10.0.0.12:1080", name="b")
    seed_proxy(url="socks5://10.0.0.13:1080", name="c")
    patch_nodes(monkeypatch, [
        node_row(digest=admin_nodes.digest_of(FAKE_URL), latency_ms=300.0,
                 success_rate=0.5, last_probe_ts=3000.0),
        node_row(digest=admin_nodes.digest_of("socks5://10.0.0.12:1080"), latency_ms=50.0,
                 success_rate=0.99, last_probe_ts=1000.0),
        node_row(digest=admin_nodes.digest_of("socks5://10.0.0.13:1080"), latency_ms=900.0,
                 success_rate=0.8, last_probe_ts=2000.0),
    ])
    seed_binding("socks5://10.0.0.13:1080", "tok-a")
    by_latency = [r["host"] for r in rows_of(sort={"key": "latency", "dir": "asc"})["rows"]]
    assert by_latency == ["10.0.0.12", FAKE_HOST, "10.0.0.13"]
    by_rate = [r["host"] for r in rows_of(sort={"key": "success_rate", "dir": "desc"})["rows"]]
    assert by_rate == ["10.0.0.12", "10.0.0.13", FAKE_HOST]
    by_bindings = [r["host"] for r in rows_of(sort={"key": "bindings", "dir": "desc"})["rows"]]
    assert by_bindings[0] == "10.0.0.13"
    by_checked = [r["host"] for r in rows_of(sort={"key": "last_checked", "dir": "desc"})["rows"]]
    assert by_checked == [FAKE_HOST, "10.0.0.13", "10.0.0.12"]


def test_an_unknown_sort_key_falls_back_instead_of_erroring():
    seed_proxy()
    assert rows_of(sort={"key": "'; drop table", "dir": "asc"})["sort"]["key"] == "id"


def test_the_sortable_headers_link_to_the_server_side_sort():
    seed_proxy()
    header = page_html().split("</thead>")[0]
    for key in ("latency", "success_rate", "bindings", "last_checked"):
        assert f"sort={key}" in header, key


def test_the_metadata_columns_say_unavailable_when_there_is_no_source(monkeypatch):
    """取不到就写「不可用」，不编造（§7 匿名化 + 简报的取数约束）。"""
    seed_proxy()
    row = rows_of()["rows"][0]
    assert row["latency_display"] == "不可用"
    assert row["country"] == ""
    assert row["country_display"] == "不可用"
    assert row["proxy_type_display"] == "不可用"
    assert row["provider_display"] == "不可用"
    assert row["last_used_display"] == "不可用"


def test_an_unreadable_node_registry_degrades_to_unavailable(monkeypatch):
    seed_proxy()
    def boom():
        raise RuntimeError("registry down")
    monkeypatch.setattr(ph, "snapshot_all_nodes", boom)
    rows = rows_of()
    assert rows["rows"][0]["state"] == ""
    assert rows["rows"][0]["state_display"] == "不可用"
    assert rows["sources"]["nodes"] is False


def test_an_unparseable_entry_says_why_instead_of_only_unavailable():
    """车队里可能有历史遗留的、本模块解析不了的连接串：那也要说清楚，不是一片空白。"""
    app_globals.routing_config["proxies"].append(
        {"id": "proxy-9", "name": "legacy", "proxy_url": "这不是一条代理"})
    html = page_html()
    assert "连接串无法解析" in html
    assert rows_of()["rows"][0]["entry"] == "不可用"


def test_the_list_is_empty_state_aware():
    html = page_html()
    assert "还没有代理" in html or "尚未导入" in html


def test_the_page_never_renders_credentials(monkeypatch):
    """§2.2/§7.2：页面只出现打码值与不可逆摘要。"""
    seed_proxy()
    seed_binding(FAKE_URL, "tok-a")
    html = page_html()
    assert FAKE_PASS not in html
    assert FAKE_URL not in html
    assert "••••" in html
    assert admin_nodes.digest_of(FAKE_URL) in html


def test_the_json_list_contract_carries_no_credentials():
    """§6.2 ``GET /admin/api/nodes``：lite DTO，绝不含 token / 代理 URL / 凭据。"""
    seed_proxy()
    body = call(admin_nodes.data(make_request(path="/admin/api/nodes"),
                                 sort="", state="", ptype="", country="", group="",
                                 tag="", bindings="", q="", direction="")).body.decode()
    assert FAKE_PASS not in body
    assert FAKE_URL not in body
    assert "proxy_url" not in body


# =========================================================================== 4 · 解析器（B9 样本逐行）

def test_the_b9_sample_parses_with_one_format_failure():
    body = payload_of(import_preview())
    counts = body["counts"]
    assert counts["failed"] == 1
    assert counts["created"] == 9
    failures = body["errors"]
    assert [e["line"] for e in failures] == [6]
    assert "2001:db8::2:8000" in failures[0]["raw"]


def test_an_unbracketed_ipv6_fails_with_the_correct_shape_in_the_reason():
    """§5.2：IPv6 未加方括号 → 报错并提示正确写法 ``[host]:port``。"""
    body = payload_of(import_preview())
    message = body["errors"][0]["message"]
    assert "[host]:port" in message or "[host]:port:user:pass" in message


def test_a_full_width_colon_line_is_normalized_and_imported():
    """§5.2：全角分隔符归一化为半角——第 8 行必须成功，不是失败。"""
    body = payload_of(import_preview())
    ok_hosts = [item["host"] for item in body["items"] if item["action"] != "failed"]
    assert "10.0.0.6" in ok_hosts
    assert "10.0.0.6" not in [e["raw"] for e in body["errors"]]


def test_a_trailing_note_is_parsed_into_the_note_field():
    """§4.3.3：行尾备注 ``{备注}`` 解析为备注字段。"""
    body = payload_of(import_preview())
    item = next(i for i in body["items"] if i["host"] == "10.0.0.5")
    assert item["note"] == "香港-住宅"
    assert item["host"] == "10.0.0.5"


def test_a_non_standard_host_port_user_pass_line_is_accepted():
    """§4.3.3：``scheme://host:port:user:pass``（服务商导出的非标准格式）。"""
    body = payload_of(import_preview())
    item = next(i for i in body["items"] if i["host"] == "10.0.0.2")
    assert (item["scheme"], item["port"], item["username"]) == ("http", 8080, "ba_user")


def test_bracketed_ipv6_with_credentials_is_accepted():
    body = payload_of(import_preview())
    item = next(i for i in body["items"] if i["host"] == "2001:db8::1")
    assert item["port"] == 8000 and item["username"] == "ba_user"


def test_the_same_host_under_a_different_scheme_is_a_different_node():
    """去重键是 ``(scheme, host, port, username)``（§4.3.3 / §5.3）。

    B9 的第 8 步要求把样例行 10（``http://…``）计为第 1 行（``socks5://…``）的重复，
    但它自己的样本里两行 scheme 不同 —— 按设计文档的口径这是两条不同的代理。
    这里按设计文档断言，并把分歧记进报告。
    """
    body = payload_of(import_preview())
    created = [i for i in body["items"] if i["action"] == "created"]
    assert len(created) == 9
    assert body["counts"]["skipped"] == 0


def test_lines_with_the_same_identity_are_skipped_as_duplicates():
    content = "\n".join([
        "socks5://u:p@10.0.0.1:1080",
        "socks5://u:p@10.0.0.1:1080",   # 完全重复
        " socks5://u:p@10.0.0.1:1080 ",  # 前后空格
    ])
    body = payload_of(import_preview(content=content))
    assert body["counts"]["created"] == 1
    assert body["counts"]["skipped"] == 2
    assert body["counts"]["failed"] == 0


def test_a_line_without_a_scheme_uses_the_selected_default():
    body = payload_of(import_preview(content="10.0.0.3:8000", default_scheme="http"))
    assert body["items"][0]["scheme"] == "http"
    body = payload_of(import_preview(content="10.0.0.3:8000", default_scheme="socks5h"))
    assert body["items"][0]["scheme"] == "socks5h"


def test_an_unsupported_scheme_is_a_format_failure():
    body = payload_of(import_preview(content="ftp://u:p@10.0.0.1:21"))
    assert body["counts"]["failed"] == 1
    assert "ftp" in body["errors"][0]["message"]


def test_an_invalid_port_is_a_format_failure():
    body = payload_of(import_preview(content="10.0.0.1:99999"))
    assert body["counts"]["failed"] == 1
    assert "端口" in body["errors"][0]["message"]


def test_blank_and_comment_lines_are_skipped_without_counting_as_failures():
    """§5.2：空行 / 注释行跳过，不计入失败。"""
    content = "\r\n".join([
        "# 从服务商后台导出的清单",
        "",
        "10.0.0.1:8000",
        "   ",
        "# 第二批",
    ])
    body = payload_of(import_preview(content=content))
    assert body["counts"]["failed"] == 0
    assert body["counts"]["created"] == 1
    assert body["counts"]["comment"] == 2
    assert body["counts"]["blank"] == 2


def test_crlf_and_surrounding_spaces_are_tolerated():
    content = "  http://ba_user:ba_pass@10.0.0.7:3128  \r\n"
    body = payload_of(import_preview(content=content))
    assert body["counts"]["created"] == 1
    item = body["items"][0]
    assert item["username"] == "ba_user" and item["port"] == 3128
    # 入口列是 ``user:••••@host:port``（协议在单独一列，§4.3.2 / §4.3.7）
    assert item["entry"] == "ba_user:••••@10.0.0.7:3128"
    assert item["scheme"] == "http"


def test_credentials_with_extra_spaces_are_trimmed():
    body = payload_of(import_preview(content="socks5:// user : pass @10.0.0.1:1080"))
    item = body["items"][0]
    assert (item["username"], item["scheme"]) == ("user", "socks5")


def test_the_default_scheme_itself_is_validated():
    body = payload_of(import_preview(content="10.0.0.3:8000", default_scheme="ftp"))
    assert body["counts"]["failed"] == 1
    assert "默认协议" in body["errors"][0]["message"]


def test_a_parse_failure_never_echoes_a_credential():
    """失败行的「原文」按脱敏输出（§5.8 / §7.2）。"""
    body = payload_of(import_preview(content="ftp://ba_user:ba_pass@10.0.0.1:21"))
    dumped = json.dumps(body, ensure_ascii=False)
    assert "ba_pass" not in dumped
    assert "ba_user:••••" in dumped


def test_a_successful_preview_never_echoes_a_credential_either():
    """预览是页面上的读路径：逐条结果只给打码值与摘要（§5.8）。"""
    body = payload_of(import_preview(content="socks5://ba_user:ba_pass@10.0.0.1:1080"))
    dumped = json.dumps(body, ensure_ascii=False)
    assert "ba_pass" not in dumped
    assert "ba_user:••••" in dumped


# =========================================================================== 5 · 导入的执行

def test_preview_does_not_write_anything():
    """§5.1：预览（第 3 阶段）之后、用户确认之前，一条都不写。"""
    payload_of(import_preview())
    assert app_globals.routing_config["proxies"] == []
    assert admin_nodes.load_meta() == {}


def test_commit_writes_the_previewed_rows():
    body = payload_of(import_preview())
    result = payload_of(import_commit(body["preview_id"]))
    assert result["counts"]["created"] == 9
    stored = app_globals.routing_config["proxies"]
    assert len(stored) == 9
    assert "socks5://ba_user:ba_pass@10.0.0.1:1080" in [p["proxy_url"] for p in stored]


def test_commit_persists_the_parsed_note_as_metadata():
    body = payload_of(import_preview())
    payload_of(import_commit(body["preview_id"]))
    meta = admin_nodes.load_meta()
    entry = meta[admin_nodes.stable_id_of(admin_nodes.parse_proxy_line(
        "http://ba_user:ba_pass@10.0.0.5:3128", "socks5")[0])]
    assert entry["note"] == "香港-住宅"


def test_the_import_report_is_per_item_not_a_single_verdict():
    """§4.2.3 / §5.1：导入结果必须是逐条数组。"""
    body = payload_of(import_preview())
    assert len(body["items"]) == 10
    for item in body["items"]:
        assert set(["index", "line", "name", "action", "message"]) <= set(item)
        assert item["action"] in ("created", "updated", "skipped", "failed")


def test_the_four_count_buckets_are_always_present():
    """§5.1：新增 / 跳过重复 / 格式失败 / 已存在但有差异，四类计数齐全。"""
    body = payload_of(import_preview(content="10.0.0.1:8000"))
    assert set(body["counts"]) >= {"created", "skipped", "failed", "changed"}


def test_a_node_already_in_the_fleet_is_counted_as_changed_not_created():
    """§5.3：已存在但字段有差异 → 计入「有差异」，不静默新增。"""
    seed_proxy(url="socks5://10.0.0.1:8000", name="旧别名")
    body = payload_of(import_preview(content="socks5://10.0.0.1:8000 {香港}"))
    assert body["counts"]["created"] == 0
    assert body["counts"]["changed"] == 1
    payload_of(import_commit(body["preview_id"]))
    assert len(app_globals.routing_config["proxies"]) == 1
    assert admin_nodes.load_meta()[body["items"][0]["id"]]["note"] == "香港"


def test_the_failure_report_download_carries_line_number_raw_text_and_reason():
    """§5.1 第 5 阶段：失败清单可下载（带行号 + 原文 + 原因）。"""
    body = payload_of(import_preview())
    response = call(admin_nodes.import_report(make_request(), preview_id=body["preview_id"]))
    text = response.body.decode("utf-8")
    assert "6" in text.splitlines()[1]
    assert "2001:db8::2:8000" in text
    assert "方括号" in text
    assert "attachment" in response.headers["content-disposition"]


def test_the_report_download_refuses_an_unknown_id():
    with pytest.raises(HTTPException) as exc:
        call(admin_nodes.import_report(make_request(), preview_id="pv-nope"))
    assert exc.value.status_code == 404


def test_pasting_more_than_the_limit_is_refused_with_both_numbers():
    """§5.1：超限必须明确拒绝并告知实际条数与上限，绝不静默截断。"""
    content = "\n".join(f"10.0.0.{i % 250}.{i % 7}:8000" for i in range(501))
    with pytest.raises(HTTPException) as exc:
        import_preview(content=content)
    assert exc.value.status_code == 400
    assert "501" in exc.value.detail and "500" in exc.value.detail
    assert app_globals.routing_config["proxies"] == []


def test_exactly_the_limit_is_accepted():
    content = "\n".join(f"10.0.0.{i % 250}.{i % 7}:8000" for i in range(500))
    body = payload_of(import_preview(content=content))
    assert body["counts"]["failed"] == 0


def test_an_oversized_file_is_refused():
    """§5.1：文件 4 MiB 上限，超限明确拒绝。"""
    blob = "10.0.0.1:8000\n" * ((4 * 1024 * 1024) // 12 + 200)
    with pytest.raises(HTTPException) as exc:
        call(admin_nodes.import_nodes(make_request(method="POST"), phase="preview",
                                      content="", default_scheme="socks5",
                                      file=upload("nodes.txt", blob), csrf_token="t"))
    assert exc.value.status_code == 413
    assert "4 MiB" in exc.value.detail or "4194304" in exc.value.detail


def test_a_file_upload_is_parsed_like_a_paste():
    response = call(admin_nodes.import_nodes(
        make_request(method="POST"), phase="preview", content="", default_scheme="socks5",
        file=upload("nodes.csv", "10.0.0.1:8000\n10.0.0.2:8000\n"), csrf_token="t"))
    body = payload_of(response)
    assert body["counts"]["created"] == 2
    assert body["source"] == "file:nodes.csv"


def test_an_excel_upload_is_explicitly_refused_with_the_reason():
    """设计文档要求 CSV/Excel；xlsx 需要 openpyxl，未安装时应显式拒绝而不是猜。"""
    with pytest.raises(HTTPException) as exc:
        call(admin_nodes.import_nodes(
            make_request(method="POST"), phase="preview", content="",
            default_scheme="socks5", file=upload("nodes.xlsx", "PK\x03\x04binary"),
            csrf_token="t"))
    assert exc.value.status_code == 400
    assert "Excel" in exc.value.detail or "xlsx" in exc.value.detail


def test_commit_without_an_idempotency_key_is_refused():
    """§5.7：所有建号 / 导入 / 批量写操作带幂等键。"""
    body = payload_of(import_preview(content="10.0.0.1:8000"))
    with pytest.raises(HTTPException) as exc:
        import_commit(body["preview_id"], idempotency_key="")
    assert exc.value.status_code == 400
    assert "幂等" in exc.value.detail


def test_the_same_idempotency_key_only_takes_effect_once():
    """§5.7：同一请求体重复提交只生效一次。"""
    preview = payload_of(import_preview(content="10.0.0.1:8000"))
    first = payload_of(import_commit(preview["preview_id"], idempotency_key="same-key"))
    assert first["counts"]["created"] == 1
    second = payload_of(import_commit(preview["preview_id"], idempotency_key="same-key"))
    assert second["idempotent_replay"] is True
    assert second["counts"]["created"] == 1
    assert len(app_globals.routing_config["proxies"]) == 1


def test_reusing_a_key_with_a_different_body_is_a_conflict():
    preview = payload_of(import_preview(content="10.0.0.1:8000"))
    import_commit(preview["preview_id"], idempotency_key="k")
    other = payload_of(import_preview(content="10.0.0.2:8000"))
    with pytest.raises(HTTPException) as exc:
        import_commit(other["preview_id"], idempotency_key="k")
    assert exc.value.status_code == 409


def test_an_expired_preview_cannot_be_committed():
    preview = payload_of(import_preview(content="10.0.0.1:8000"))
    admin_nodes._previews[preview["preview_id"]]["created_at"] = time.time() - 10_000
    with pytest.raises(HTTPException) as exc:
        import_commit(preview["preview_id"])
    assert exc.value.status_code == 410


def test_committing_an_unknown_preview_is_a_404():
    with pytest.raises(HTTPException) as exc:
        import_commit("pv-nope")
    assert exc.value.status_code == 404


def test_the_import_is_audited_without_credentials(db):
    preview = payload_of(import_preview(content="socks5://u:secret-pw@10.0.0.1:1080"))
    payload_of(import_commit(preview["preview_id"]))
    events = audit.recent(20)
    assert any(e["action"] == "node.imported" for e in events)
    dumped = json.dumps(events, ensure_ascii=False)
    assert "secret-pw" not in dumped
    assert FAKE_PASS not in dumped


def test_imported_names_stay_unique_and_the_write_actually_lands_in_sqlite():
    """``proxies.name`` 是主键：重名会让 save_proxies 整批失败，而失败只写日志。

    车队库因此会静默地与内存里的配置分叉，直到重启才暴露。B9 的样例会命中这个坑：
    第 1 行与第 10 行同 host:port、不同 scheme，默认别名都是 ``10.0.0.1:1080``。
    """
    preview = payload_of(import_preview())
    payload_of(import_commit(preview["preview_id"]))
    stored = app_globals.routing_config["proxies"]
    names = [entry["name"] for entry in stored]
    assert len(set(names)) == len(names) == 9
    persisted = store.list_proxies()
    assert len(persisted) == 9, "落库失败会静默分叉：内存 9 条、库里 %d 条" % len(persisted)
    assert {row["name"] for row in persisted} == set(names)


def test_the_import_preview_reports_the_documented_limits():
    body = payload_of(import_preview(content="10.0.0.1:8000"))
    assert body["limits"]["paste_lines"] == 500
    assert body["limits"]["file_bytes"] == 4 * 1024 * 1024


def test_an_uncovered_file_type_is_explicitly_refused():
    """未覆盖的形态一律显式拒绝并说明原因，不猜一种解析方式。"""
    with pytest.raises(HTTPException) as exc:
        call(admin_nodes.import_nodes(make_request(method="POST"), phase="preview",
                                      content="", default_scheme="socks5",
                                      file=upload("nodes.json", '["10.0.0.1:8000"]'),
                                      csrf_token="t"))
    assert exc.value.status_code == 400
    assert ".json" in exc.value.detail


def test_the_data_contract_exposes_the_column_set():
    """§6.2：数据契约里的列定义就是 §4.3.2 的 12 必需 + 4 进阶。"""
    seed_proxy()
    body = json.loads(call(admin_nodes.data(
        make_request(path="/admin/api/nodes"), sort="", state="", ptype="", country="",
        group="", tag="", bindings="", q="", direction="")).body.decode())
    labels = [column["label"] for column in body["columns"]]
    assert labels == REQUIRED_COLUMNS + ADVANCED_COLUMNS
    assert body["sortable"] == ["latency", "success_rate", "bindings", "last_checked"]


# =========================================================================== 6 · 导出

def test_the_masked_export_is_the_default_and_hides_credentials():
    seed_proxy()
    response = call(admin_nodes.export_masked(make_request(), mode="masked", fmt="csv"))
    text = response.body.decode("utf-8")
    assert FAKE_PASS not in text
    assert "••••" in text
    assert "attachment" in response.headers["content-disposition"]


def test_the_export_offers_csv_and_json():
    seed_proxy()
    csv_text = call(admin_nodes.export_masked(make_request(), mode="masked", fmt="csv")).body
    json_text = call(admin_nodes.export_masked(make_request(), mode="masked", fmt="json")).body
    assert json.loads(json_text)["nodes"][0]["entry"].endswith(f"{FAKE_HOST}:{FAKE_PORT}")
    assert FAKE_HOST.encode() in csv_text


def test_the_filtered_export_follows_the_current_filters():
    seed_proxy()
    seed_proxy(url="socks5://10.0.0.30:1080", name="b")
    response = call(admin_nodes.export_masked(make_request(), mode="filtered", fmt="csv",
                                              state="", ptype="", country="", group="",
                                              tag="", bindings="", q="10.0.0.30",
                                              sort="", direction=""))
    text = response.body.decode("utf-8")
    assert "10.0.0.30" in text and FAKE_HOST not in text


def test_an_unknown_export_mode_is_refused():
    with pytest.raises(HTTPException) as exc:
        call(admin_nodes.export_masked(make_request(), mode="everything", fmt="csv"))
    assert exc.value.status_code == 400


def test_exporting_credentials_requires_a_fresh_identity_check(real_login_gate):
    """§4.2.4 / §5.4：含凭据的导出必须走二次验证，未通过不能开始下载。

    §1.7 第 4 条：不作形式判据——判据是存在一次额外的身份再验证。
    """
    seed_proxy()
    with pytest.raises(HTTPException) as exc:
        call(admin_nodes.export_credentials(make_request(method="POST"), password="wrong",
                                            count="1", csrf_token="t"))
    assert exc.value.status_code == 403


def test_exporting_credentials_also_needs_the_typed_confirmation(real_login_gate):
    """§4.2.5：批量 / 导出含凭据 → 输入式强确认（要求输入数量）。"""
    seed_proxy()
    with pytest.raises(HTTPException) as exc:
        call(admin_nodes.export_credentials(make_request(method="POST"),
                                            password=ADMIN_PASSWORD, count="7",
                                            csrf_token="t"))
    assert exc.value.status_code == 400
    assert "1" in exc.value.detail


def test_a_confirmed_credentials_export_contains_the_real_url(real_login_gate):
    seed_proxy()
    response = call(admin_nodes.export_credentials(
        make_request(method="POST"), password=ADMIN_PASSWORD, count="1",
        fmt="json", csrf_token="t"))
    text = response.body.decode("utf-8")
    assert FAKE_URL in text
    assert "attachment" in response.headers["content-disposition"]


def test_a_credentials_export_is_audited(real_login_gate, db):
    seed_proxy()
    call(admin_nodes.export_credentials(
        make_request(method="POST"), password=ADMIN_PASSWORD, count="1",
        fmt="csv", csrf_token="t"))
    events = audit.recent(20)
    assert any(e["action"] == "node.exported_credentials" for e in events)
    dumped = json.dumps(events, ensure_ascii=False)
    assert FAKE_PASS not in dumped


def test_the_masked_export_is_audited_too(db):
    seed_proxy()
    call(admin_nodes.export_masked(make_request(), mode="masked", fmt="csv"))
    assert any(e["action"] == "node.exported" for e in audit.recent(20))


# =========================================================================== 7 · 单条明文（reveal，独立动作）

def test_reveal_is_a_separate_audited_action_and_the_list_stays_masked(db):
    """§4.2.4：单独的 reveal 端点 + 独立审计事件；列表永远只渲染打码值。"""
    seed_proxy()
    row = rows_of()["rows"][0]
    response = call(admin_nodes.reveal_node(make_request(method="POST"), node_id=row["id"],
                                            csrf_token="t"))
    body = json.loads(response.body)
    assert body["proxy_url"] == FAKE_URL
    assert any(e["action"] == "node.revealed" for e in audit.recent(20))
    assert FAKE_PASS not in page_html()


def test_reveal_refuses_an_unknown_id():
    with pytest.raises(HTTPException) as exc:
        call(admin_nodes.reveal_node(make_request(method="POST"), node_id="px-000000000000",
                                     csrf_token="t"))
    assert exc.value.status_code == 404


# =========================================================================== 8 · 编辑 / 禁用 / 删除

def test_editing_metadata_keeps_the_credential_untouched():
    """§4.3.6：编辑别名 / 备注 / 国家 / 标签 / 禁用；凭据本体不走这条路径。"""
    seed_proxy()
    row = rows_of()["rows"][0]
    call(admin_nodes.edit_node(make_request(method="POST"), node_id=row["id"],
                               alias="香港-住宅", note="主用", country="HK",
                               ptype="住宅", provider="brightdata", tags="prod,hk",
                               group="A", csrf_token="t"))
    updated = rows_of()["rows"][0]
    assert updated["alias"] == "香港-住宅"
    assert updated["country"] == "HK"
    assert updated["proxy_type"] == "住宅"
    assert updated["tags"] == ["prod", "hk"]
    assert app_globals.routing_config["proxies"][0]["proxy_url"] == FAKE_URL


def test_a_blank_metadata_field_clears_it_but_the_alias_resets_to_the_entry():
    seed_proxy()
    row = rows_of()["rows"][0]
    call(admin_nodes.edit_node(make_request(method="POST"), node_id=row["id"], alias="X",
                               note="", country="", ptype="", provider="", tags="",
                               group="", csrf_token="t"))
    updated = rows_of()["rows"][0]
    assert updated["alias"] == "X"
    assert updated["country"] == ""


def test_editing_is_audited_without_the_credential(db):
    seed_proxy()
    row = rows_of()["rows"][0]
    call(admin_nodes.edit_node(make_request(method="POST"), node_id=row["id"], alias="A",
                               note="", country="", ptype="", provider="", tags="",
                               group="", csrf_token="t"))
    assert any(e["action"] == "node.edited" for e in audit.recent(20))
    assert FAKE_PASS not in json.dumps(audit.recent(20), ensure_ascii=False)


def test_disabling_a_node_is_persisted_metadata():
    """disabled 是 operator 控制、持久的开关（§4.2.1 第 2 条的节点版）。"""
    seed_proxy()
    row = rows_of()["rows"][0]
    call(admin_nodes.set_disabled(make_request(method="POST"), node_id=row["id"],
                                  disabled="true", csrf_token="t"))
    assert admin_nodes.load_meta()[row["id"]]["disabled"] is True
    call(admin_nodes.set_disabled(make_request(method="POST"), node_id=row["id"],
                                  disabled="false", csrf_token="t"))
    assert rows_of()["rows"][0]["state"] != "disabled"


def test_deleting_a_bound_node_is_refused_with_the_impact_count():
    """§4.3.6：删除先检查绑定——有绑定账号则拒绝并给出影响面。"""
    seed_proxy()
    seed_binding(FAKE_URL, "tok-a")
    seed_binding(FAKE_URL, "tok-b")
    row = rows_of()["rows"][0]
    with pytest.raises(HTTPException) as exc:
        call(admin_nodes.delete_node(make_request(method="POST"), node_id=row["id"],
                                     reason="清理", confirm=row["id"], csrf_token="t"))
    assert exc.value.status_code == 409
    assert "2" in exc.value.detail
    assert len(app_globals.routing_config["proxies"]) == 1


def test_deleting_an_unbound_node_requires_the_typed_confirmation_and_a_reason():
    seed_proxy()
    row = rows_of()["rows"][0]
    with pytest.raises(HTTPException) as exc:
        call(admin_nodes.delete_node(make_request(method="POST"), node_id=row["id"],
                                     reason="", confirm=row["id"], csrf_token="t"))
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        call(admin_nodes.delete_node(make_request(method="POST"), node_id=row["id"],
                                     reason="清理", confirm="不对", csrf_token="t"))
    assert exc.value.status_code == 400
    body = json.loads(call(admin_nodes.delete_node(
        make_request(method="POST"), node_id=row["id"], reason="清理", confirm=row["id"],
        csrf_token="t")).body)
    assert body["ok"] is True
    assert app_globals.routing_config["proxies"] == []


def test_deleting_a_node_writes_the_reason_into_the_audit(db):
    seed_proxy()
    row = rows_of()["rows"][0]
    call(admin_nodes.delete_node(make_request(method="POST"), node_id=row["id"],
                                 reason="供应商下线", confirm=row["id"], csrf_token="t"))
    events = [e for e in audit.recent(20) if e["action"] == "node.deleted"]
    assert events and events[0]["detail"].get("reason") == "供应商下线"


# =========================================================================== 9 · 订阅式增量更新

def test_the_subscription_fetch_produces_an_added_removed_changed_report(monkeypatch):
    """§4.3.3：每次拉取产出差异报告——新增 X / 移除 Y / 变更 Z，不静默覆盖。"""
    seed_proxy(url="socks5://10.0.0.1:8000", name="旧名")
    seed_proxy(url="socks5://10.0.0.2:8000", name="要移除")
    feed = "socks5://10.0.0.1:8000\nsocks5://10.0.0.3:8000\n"
    monkeypatch.setattr(admin_nodes, "_fetch_subscription",
                        lambda url: _async(feed))
    body = payload_of(call(admin_nodes.subscription_fetch(
        make_request(method="POST"), url="http://127.0.0.1:8099/list",
        default_scheme="socks5", csrf_token="t")))
    assert body["counts"]["created"] == 1
    assert body["counts"]["removed"] == 1
    assert [row["host"] for row in body["created"]] == ["10.0.0.3"]
    assert [row["host"] for row in body["removed"]] == ["10.0.0.2"]


def test_a_removed_node_with_bound_accounts_goes_to_pending_not_deleted(monkeypatch):
    """§4.3.3 / B9 第 11 步：被移除但仍有绑定账号的节点进入「待处理」，不静默删除。"""
    seed_proxy(url="socks5://10.0.0.2:8000", name="有绑定")
    seed_binding("socks5://10.0.0.2:8000", "tok-a")
    monkeypatch.setattr(admin_nodes, "_fetch_subscription",
                        lambda url: _async("socks5://10.0.0.1:8000\n"))
    body = payload_of(call(admin_nodes.subscription_fetch(
        make_request(method="POST"), url="http://127.0.0.1:8099/list",
        default_scheme="socks5", csrf_token="t")))
    assert body["counts"]["removed"] == 0
    assert body["counts"]["pending"] == 1
    assert [row["host"] for row in body["pending"]] == ["10.0.0.2"]
    rows = {row["host"]: row for row in rows_of()["rows"]}
    assert "10.0.0.2" in rows, "被移除但仍有绑定的节点必须留在列表里"
    assert rows["10.0.0.2"]["pending_removal"] is True
    html = page_html()
    assert "待处理" in html


def test_a_node_that_returns_to_the_feed_loses_the_pending_flag(monkeypatch):
    """「待处理」是**当下**的事实，不是永久标签：节点回到订阅源就该撤销。"""
    seed_proxy(url="socks5://10.0.0.2:8000", name="有绑定")
    seed_binding("socks5://10.0.0.2:8000", "tok-a")
    monkeypatch.setattr(admin_nodes, "_fetch_subscription", lambda url: _async(""))
    payload_of(call(admin_nodes.subscription_fetch(
        make_request(method="POST"), url="http://127.0.0.1:8099/list",
        default_scheme="socks5", csrf_token="t")))
    assert rows_of()["rows"][0]["pending_removal"] is True
    monkeypatch.setattr(admin_nodes, "_fetch_subscription",
                        lambda url: _async("socks5://10.0.0.2:8000\n"))
    body = payload_of(call(admin_nodes.subscription_fetch(
        make_request(method="POST"), url="http://127.0.0.1:8099/list",
        default_scheme="socks5", csrf_token="t")))
    assert body["counts"]["restored"] == 1
    assert rows_of()["rows"][0]["pending_removal"] is False


def test_a_changed_alias_is_reported_and_applied(monkeypatch):
    seed_proxy(url="socks5://10.0.0.1:8000", name="旧名")
    monkeypatch.setattr(admin_nodes, "_fetch_subscription",
                        lambda url: _async("socks5://10.0.0.1:8000 {新名}\n"))
    body = payload_of(call(admin_nodes.subscription_fetch(
        make_request(method="POST"), url="http://127.0.0.1:8099/list",
        default_scheme="socks5", csrf_token="t")))
    assert body["counts"]["changed"] == 1
    assert rows_of()["rows"][0]["alias"] == "新名"


def test_a_subscription_that_removes_everything_does_not_wipe_metadata(monkeypatch):
    seed_proxy(url="socks5://10.0.0.1:8000")
    monkeypatch.setattr(admin_nodes, "_fetch_subscription", lambda url: _async(""))
    call(admin_nodes.subscription_fetch(make_request(method="POST"),
                                        url="http://127.0.0.1:8099/list",
                                        default_scheme="socks5", csrf_token="t"))
    assert app_globals.routing_config["proxies"] == []


def test_a_non_http_subscription_url_is_refused():
    """§5.2 的显式拒绝：未覆盖的形态一律拒绝并说明原因。"""
    with pytest.raises(HTTPException) as exc:
        call(admin_nodes.subscription_fetch(make_request(method="POST"),
                                            url="file:///etc/passwd",
                                            default_scheme="socks5", csrf_token="t"))
    assert exc.value.status_code == 400
    assert "http" in exc.value.detail


def test_a_failing_subscription_fetch_is_reported_not_swallowed(monkeypatch):
    def boom(url):
        raise RuntimeError("connect refused")

    monkeypatch.setattr(admin_nodes, "_fetch_subscription", boom)
    with pytest.raises(HTTPException) as exc:
        call(admin_nodes.subscription_fetch(make_request(method="POST"),
                                            url="http://127.0.0.1:8099/list",
                                            default_scheme="socks5", csrf_token="t"))
    assert exc.value.status_code == 502


# =========================================================================== 10 · 测速入口（B8 第 4 步）

def test_a_manual_test_runs_the_real_probe_and_reports_timeout(monkeypatch):
    """§4.3.4：单条测速立即执行，失败展示 ``timeout``。"""
    seed_proxy()
    row = rows_of()["rows"][0]
    seen = {}

    async def fake_probe(proxy_url):
        seen["url"] = proxy_url
        return False

    monkeypatch.setattr(node_probe, "probe_node", fake_probe)
    body = json.loads(call(admin_nodes.test_node(make_request(method="POST"),
                                                 node_id=row["id"], csrf_token="t")).body)
    assert seen["url"] == FAKE_URL
    assert body["latency_display"] == "timeout"
    assert body["latency_state"] == "timeout"


def test_a_manual_test_records_a_successful_latency(monkeypatch):
    seed_proxy()
    row = rows_of()["rows"][0]

    async def fake_probe(proxy_url):
        return True

    monkeypatch.setattr(node_probe, "probe_node", fake_probe)
    body = json.loads(call(admin_nodes.test_node(make_request(method="POST"),
                                                 node_id=row["id"], csrf_token="t")).body)
    assert body["latency_state"] == "ok"
    assert body["latency_display"].endswith("ms")


def test_a_probe_exception_is_a_failed_probe_not_a_500(monkeypatch):
    seed_proxy()
    row = rows_of()["rows"][0]

    async def boom(proxy_url):
        raise RuntimeError("proxy user:pass@host leaked")

    monkeypatch.setattr(node_probe, "probe_node", boom)
    body = json.loads(call(admin_nodes.test_node(make_request(method="POST"),
                                                 node_id=row["id"], csrf_token="t")).body)
    assert body["latency_state"] == "timeout"
    assert "pass@" not in json.dumps(body)


# =========================================================================== 11 · CSRF（写操作的真实校验）

def test_a_write_without_the_csrf_token_is_refused(monkeypatch):
    """§4.0：所有写操作要求 CSRF。"""
    monkeypatch.setattr(user_csrf, "verify", REAL_CSRF_VERIFY)
    with pytest.raises(user_csrf.CsrfError):
        call(admin_nodes.import_nodes(make_request(method="POST"), phase="preview",
                                      content="10.0.0.1:8000", default_scheme="socks5",
                                      csrf_token=""))


def test_a_write_with_a_mismatched_csrf_token_is_refused(monkeypatch):
    monkeypatch.setattr(user_csrf, "verify", REAL_CSRF_VERIFY)
    request = make_request(method="POST", cookies="user_csrf=cookie-value")
    with pytest.raises(user_csrf.CsrfError):
        call(admin_nodes.import_nodes(request, phase="preview", content="10.0.0.1:8000",
                                      default_scheme="socks5", csrf_token="form-value"))


def test_a_write_with_the_matching_csrf_token_passes(monkeypatch):
    monkeypatch.setattr(user_csrf, "verify", REAL_CSRF_VERIFY)
    request = make_request(method="POST", cookies="user_csrf=same-value")
    body = payload_of(call(admin_nodes.import_nodes(
        request, phase="preview", content="10.0.0.1:8000", default_scheme="socks5",
        csrf_token="same-value")))
    assert body["counts"]["created"] == 1


def test_the_page_renders_a_csrf_field_for_every_post_form():
    """写操作的表单必须带 CSRF 字段（仓库级扫描测试同款判据）。"""
    seed_proxy()
    html = page_html()
    forms = re.findall(r"<form\b.*?</form>", html, re.S)
    posts = [f for f in forms if 'method="post"' in f.lower()]
    assert posts
    for form in posts:
        assert "csrf_token" in form or "csrf_field()" in form


# --------------------------------------------------------------------------- 工具

def _async(value):
    async def inner():
        return value
    return inner()
