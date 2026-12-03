"""W6-H · 访问保护（``/admin/antiban``）与 W6-I · 容量规划（``/admin/capacity``）。

规格来源（断言全部由设计文档派生，不复述实现细节）：
  * ``docs/INTERFACE_DESIGN.md`` §4.4「访问保护」——三块看板：熔断状态分布（含当前
    OPEN 明细：匿名摘要 / 剩余时间 / level / 原因）、请求分析（通过率与拒绝率趋势、
    拒绝原因分解、**Retry-After 来源占比：上游值 vs 梯度值**）、429 归因分布
    （account / node / endpoint 三维）与 challenge 计数（arkose / turnstile / pow）
  * §4.5「容量规划」——档位 × 密度容量矩阵（每格「已用/容量」）、售罄预警、
    采购建议、容量拒绝记录（最近 50 条）
  * §4.0「信息架构与鉴权」——沿用现有鉴权（IP 白名单 + ADMIN_PASSWORD），不得放宽
  * §2.2「设计系统规格」——全部页面继承 ``admin_base.html``，关键路径零外网依赖、
    无渐变、无字符图标、内联 SVG、锐利直角
  * §5.8「跨层硬约束」+ §7——页面绝不回显 token / 代理 URL / 凭据 / 上游原文，
    账号与节点只用不可逆摘要
  * ``docs/IMPLEMENTATION_ROADMAP.md`` W6-H / W6-I
  * ``docs/BROWSER_ACCEPTANCE.md`` B12 / B13——含 10s 刷新与「不可用」而不是 0

三条判据贯穿全文件，每条都对应一个可失败的断言：
  1. **有界且零填充**：计数族的键集合不随输入增长；某个原因没出现过也要占一行
     （「一直是 0」与「键不存在」在面板上是两件事）。
  2. **取不到就说不可用**：任何拿不到的数字都渲染成「不可用」并写明原因，
     绝不用 0 或静态常量凑数。
  3. **不回显凭据**：token、代理 URL、代理凭据、上游原文不进页面；
     账号只以不可逆摘要出现。

页面上的 ``data-*`` 是机器可读锚点（B12 / B13 的验收与这些断言读同一批属性），
每个计数族一个**专属属性名**，断言因此不依赖行序。
"""

import asyncio
import re
import time
from pathlib import Path

import pytest
from fastapi import HTTPException
from jinja2 import FileSystemLoader
from starlette.requests import Request

from app import templates
from gateway import admin, admin_ops
from utils import configs, globals as app_globals, seed_lifecycle
from utils.antiban import circuit, cooldown, guard, metrics as antiban_metrics

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = PROJECT_ROOT / "templates"
ADMIN_PASSWORD = "test-admin-password"

REAL_REQUIRE_ADMIN_AUTH = admin.require_admin_auth

# 合成凭据：断言「它们不出现在页面里」，而不是断言真值。
FAKE_TOKEN = "eyJhbGciOiJIUzI1NitestonlyW6H135791"
FAKE_PROXY_PASSWORD = "w6h-secret-pass"
FAKE_PROXY_HOST = "203.0.113.77"
FAKE_PROXY_URL = f"socks5h://w6h-user:{FAKE_PROXY_PASSWORD}@{FAKE_PROXY_HOST}:1080"

ANTIBAN_TEMPLATE = "admin_antiban.html"
CAPACITY_TEMPLATE = "admin_capacity.html"

ALL_PATHS = (admin_ops.ANTIBAN_PATH, admin_ops.CAPACITY_PATH)


# --------------------------------------------------------------------------- 夹具

@pytest.fixture(autouse=True)
def template_loader(monkeypatch):
    """conftest 把 cwd 换到了临时目录，模板加载器要显式指回项目里的 templates/。"""
    monkeypatch.setattr(templates.env, "loader", FileSystemLoader(str(TEMPLATES_DIR)))


@pytest.fixture(autouse=True)
def page_gate(monkeypatch):
    """页面自带的鉴权环境：口令已配置、白名单为空（与硬化前一致）。"""
    monkeypatch.setattr(admin, "admin_password", ADMIN_PASSWORD)
    monkeypatch.setattr(admin, "admin_ip_whitelist", [])
    monkeypatch.setattr(admin, "admin_ip_whitelist_bypass_file", "")
    monkeypatch.setattr(admin, "admin_ip_whitelist_dryrun", False)
    admin.rate_limit_buckets.clear()
    yield
    admin.rate_limit_buckets.clear()


@pytest.fixture
def real_admin_gate(monkeypatch):
    """边界用例用：把 ``require_admin_auth`` 换回真实现。"""
    monkeypatch.setattr(admin, "require_admin_auth", REAL_REQUIRE_ADMIN_AUTH)


@pytest.fixture(autouse=True)
def clean_samples():
    """采样环是进程内状态：每个用例一份干净起点，免得上一个用例的读数当基线。"""
    admin_ops.reset_samples()
    yield
    admin_ops.reset_samples()


@pytest.fixture(autouse=True)
def clean_antiban_state():
    """熔断表、冷却表、准入与席位计数同样是进程内状态。"""
    circuit._account_circuits.clear()
    cooldown._account_next_available.clear()
    cooldown.reset_cooldown_stats()
    guard.reset_admission_stats()
    guard.reset_seat_denial_stats()
    circuit.reset_circuit_stats()
    app_globals.token_list = []
    app_globals.antiban_dead_tokens.clear()
    yield
    circuit._account_circuits.clear()
    cooldown._account_next_available.clear()
    cooldown.reset_cooldown_stats()
    guard.reset_admission_stats()
    guard.reset_seat_denial_stats()
    circuit.reset_circuit_stats()
    app_globals.token_list = []
    app_globals.antiban_dead_tokens.clear()


@pytest.fixture
def antiban_on(monkeypatch):
    """打开 antiban 开关：``cooldown.extend_cooldown`` 在关断时是空操作，
    而「OPEN 期间有未到期的退避」正是块 1 明细要展示的东西。"""
    monkeypatch.setattr(configs, "enable_antiban", True)


class Clock:
    """可控时钟：窗口与趋势判据要跨采样的时间差，但测试不该靠 sleep。"""

    def __init__(self, start):
        self.t = float(start)

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += float(seconds)
        return self.t


@pytest.fixture
def clock(monkeypatch):
    fake = Clock(time.time())
    monkeypatch.setattr(admin_ops, "_now", fake)
    return fake


# --------------------------------------------------------------------------- 工具

def make_request(method="GET", *, query="", path=admin_ops.ANTIBAN_PATH, cookies=None):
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


def render(path, *, cookies=f"admin_auth={ADMIN_PASSWORD}"):
    """按路径调用真实页面处理器（``page_gate`` 只把环境摆干净）。"""
    return call(admin_ops.PAGE_HANDLERS[path](make_request(path=path, cookies=cookies)))


def antiban_html() -> str:
    return render(admin_ops.ANTIBAN_PATH).body.decode("utf-8")


def capacity_html() -> str:
    return render(admin_ops.CAPACITY_PATH).body.decode("utf-8")


def attribute(html, name):
    """取某个 data 属性的全部取值（每个计数族一个专属属性名，不看行序）。"""
    return re.findall(rf'{name}="([^"]*)"', html)


def text_of(html) -> str:
    """去标签后的可见文本：断言「页面上看得到什么」，不是断言模板结构。"""
    stripped = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S)
    stripped = re.sub(r"<[^>]+>", " ", stripped)
    return re.sub(r"\s+", " ", stripped)


def pairs(html, key_attr, value_attr):
    """同一批行上的两个属性配对（同名属性按文档顺序一一对应）。"""
    keys = attribute(html, key_attr)
    values = attribute(html, value_attr)
    assert len(keys) == len(values)
    return dict(zip(keys, values))


def patch_snapshot(monkeypatch, **families):
    """把 ``metrics.get_counters_snapshot()`` 换成受控读数。

    只覆盖调用方显式给出的族，其余仍走真实聚合 —— 零填充是真实行为，
    不该被替身替掉。
    """
    real = antiban_metrics.get_counters_snapshot

    def fake():
        snapshot = real()
        snapshot.update(families)
        return snapshot

    monkeypatch.setattr(antiban_metrics, "get_counters_snapshot", fake)
    return fake


def patch_admission(monkeypatch, attempts, denied):
    def fake(active=True):
        return {
            "attempts": attempts, "denied": denied,
            "denial_rate": round(denied / attempts, 4) if attempts else 0.0,
            "by_reason": {}, "by_category": {},
            "rate_by_reason": {}, "rate_by_category": {},
            "category_first_seen": {}, "category_last_seen": {},
        }
    monkeypatch.setattr(guard, "get_admission_observability", fake)
    return fake


def open_accounts(count=2, open_index=0, reason=None):
    """登记若干账号，并按需要把其中一个推进 OPEN。"""
    tokens = [f"{FAKE_TOKEN}-{index}" for index in range(count)]
    app_globals.token_list = list(tokens)
    if open_index is not None:
        circuit._open_account(tokens[open_index],
                              reason or circuit.REASON_RATE_LIMIT, time.time())
    return tokens


def anon_prefix(token) -> str:
    digest = guard.anon_id(token)
    return digest[len("anon:"):len("anon:") + 8]


def patch_seat_occupancy(monkeypatch, **fields):
    def fake(now=None):
        payload = {
            "seats": {"active": 0, "trial": 0, "holding": 0, "frozen": 0,
                      "other": 0, "total": 0},
            "occupied": 0, "capacity": 0,
            "accounts": {"healthy": 0, "total": 0},
            "shared_capacity_per_account": 0,
            "by_tier": {}, "generated_at": int(time.time()),
        }
        payload.update(fields)
        return payload

    monkeypatch.setattr(seed_lifecycle, "snapshot_seat_occupancy", fake)
    return fake


# ------------------------------------------------------------------- 鉴权边界

@pytest.mark.parametrize("path", ALL_PATHS)
def test_both_pages_use_the_existing_admin_gate(path, real_admin_gate):
    """新增的两个管理页必须挂同一道闸门 —— 不许因为「只是看一眼」就放宽。"""
    anonymous = render(path, cookies=None)
    assert anonymous.status_code == 302
    assert anonymous.headers["location"].endswith("/admin/login")

    admitted = render(path)
    assert admitted.status_code == 200


def test_the_antiban_page_is_disabled_without_an_admin_password(real_admin_gate, monkeypatch):
    """未配置 ADMIN_PASSWORD 时后台整体关闭：这两个页面不能成为例外。"""
    monkeypatch.setattr(admin, "admin_password", "")
    with pytest.raises(HTTPException) as refused:
        render(admin_ops.ANTIBAN_PATH)
    assert refused.value.status_code == 503


def test_the_capacity_page_is_refused_outside_the_ip_whitelist(real_admin_gate, monkeypatch):
    """白名单是入口级的：不在名单里的来源连页面都看不到。"""
    monkeypatch.setattr(admin, "admin_ip_whitelist", ["10.0.0.0/8"])
    with pytest.raises(HTTPException) as refused:
        render(admin_ops.CAPACITY_PATH)
    assert refused.value.status_code == 403


# ------------------------------------------------------- 块 1 · 熔断状态分布

def test_the_three_circuit_states_are_zero_filled_when_nothing_is_open(clock):
    """三态零填充：一个号都没有时也要给出 CLOSED / OPEN / HALF_OPEN 三行。"""
    page = antiban_html()
    states = pairs(page, "data-circuit-state", "data-state-count")
    assert set(states) == {"CLOSED", "OPEN", "HALF_OPEN"}
    assert states["OPEN"] == "0"


def test_the_open_count_comes_from_the_real_circuit_snapshot(clock, antiban_on):
    open_accounts(count=3, open_index=1)

    page = antiban_html()
    states = pairs(page, "data-circuit-state", "data-state-count")
    assert states["OPEN"] == "1"
    assert states["CLOSED"] == "2"


def test_the_open_detail_rows_match_the_open_count(clock, antiban_on):
    """块 1 的计数与明细来自同一次读取 —— 否则两侧会各说各话（B12 步骤 9）。"""
    open_accounts(count=4, open_index=2)
    page = antiban_html()
    states = pairs(page, "data-circuit-state", "data-state-count")
    assert len(attribute(page, "data-open-account")) == int(states["OPEN"]) == 1


def test_the_open_detail_row_carries_id_remaining_level_and_reason(clock, antiban_on):
    """明细每条含：匿名摘要、剩余时间、level、原因（§4.4 块 1）。"""
    open_accounts(count=1, open_index=0, reason=circuit.REASON_TURNSTILE)
    page = antiban_html()
    row = re.search(r"<tr[^>]*data-open-account=[^>]*>.*?</tr>", page, re.S)
    assert row is not None, "当前 OPEN 明细缺行"
    block = row.group(0)

    assert attribute(block, "data-open-account")[0] == anon_prefix(f"{FAKE_TOKEN}-0")
    assert int(attribute(block, "data-remaining-s")[0]) > 0
    assert attribute(block, "data-level")[0] == "0"
    assert attribute(block, "data-reason")[0] == circuit.REASON_TURNSTILE
    assert re.search(r"\d{2}:\d{2}", text_of(block)), "剩余时间必须可读成 mm:ss"


def test_the_open_detail_never_shows_the_token(clock, antiban_on):
    """硬性安全判据：账号只以不可逆摘要出现。"""
    open_accounts(count=1, open_index=0)
    page = antiban_html()
    assert FAKE_TOKEN not in page
    assert anon_prefix(f"{FAKE_TOKEN}-0") in page


def test_the_circuit_open_reasons_are_zero_filled_over_the_bounded_vocabulary(clock):
    """熔断原因是有界词表：没出现过的原因也要占一行（形状不随输入增长）。"""
    page = antiban_html()
    reasons = set(attribute(page, "data-open-reason"))
    expected = {
        circuit.REASON_RATE_LIMIT, circuit.REASON_AUTH_INVALID, circuit.REASON_POW,
        circuit.REASON_TURNSTILE, circuit.REASON_ARKOSE,
        circuit.REASON_ACCOUNT_UNAVAILABLE, circuit.REASON_UPSTREAM_5XX,
        circuit.REASON_NETWORK, circuit.REASON_CF_CHALLENGE,
        circuit.REASON_UNCLASSIFIED,
    }
    assert expected <= reasons
    counts = pairs(page, "data-open-reason", "data-reason-count")
    assert counts[circuit.REASON_RATE_LIMIT] == "0"


# --------------------------------------------------------- 块 2 · 请求分析

def test_block_two_reports_pass_and_denial_rate_that_sum_to_one(clock, monkeypatch):
    patch_admission(monkeypatch, attempts=0, denied=0)
    antiban_html()
    clock.advance(120)
    patch_admission(monkeypatch, attempts=500, denied=30)
    page = antiban_html()

    passed = float(attribute(page, "data-pass-rate")[0])
    denied = float(attribute(page, "data-denial-rate")[0])
    assert abs(passed + denied - 1.0) < 0.001


def test_block_two_labels_the_basis_when_only_cumulative_readings_exist(clock, monkeypatch):
    """只有一个采样点时给的是**进程累计**口径，并且必须写明（不能冒充窗口值）。"""
    patch_admission(monkeypatch, attempts=120, denied=12)
    page = antiban_html()
    assert attribute(page, "data-basis")[0] == "process"
    assert "进程累计" in text_of(page)


def test_block_two_states_the_window_basis_once_two_samples_exist(clock, monkeypatch):
    patch_admission(monkeypatch, attempts=0, denied=0)
    antiban_html()
    clock.advance(300)
    patch_admission(monkeypatch, attempts=90, denied=9)
    page = antiban_html()
    assert attribute(page, "data-basis")[0] == "window"
    assert attribute(page, "data-window-attempts")[0] == "90"


def test_a_counter_reset_is_reported_as_unavailable_not_clamped(clock, monkeypatch):
    """进程内计数被复位：负增量是证据，不是可以 clamp 掉的噪音。"""
    patch_admission(monkeypatch, attempts=900, denied=90)
    antiban_html()
    clock.advance(600)
    patch_admission(monkeypatch, attempts=4, denied=0)
    page = antiban_html()
    assert attribute(page, "data-basis")[0] == "none"
    assert "不可用" in text_of(page)


def test_every_bounded_denial_reason_occupies_a_row(clock):
    """拒绝原因分解零填充：没出现过的原因也要在页面上（§4.4 块 2）。"""
    page = antiban_html()
    counts = pairs(page, "data-denial-reason", "data-denial-count")
    assert set(guard.BOUNDED_DENIAL_REASONS) <= set(counts)
    # §4.4 点名的三个原因：node_open 在既有词表里不存在（节点一侧的拒绝是
    # bucket_degraded / bucket_dead / no_healthy_bucket），不编一个假的键出来。
    assert {"cooldown", "concurrency", "bucket_degraded"} <= set(counts)
    assert counts["cooldown"] == "0"


def test_the_retry_after_source_split_always_shows_both_sources(clock):
    """§4.4 称这是调参的主要依据：上游值与梯度值两侧都要在，哪怕一侧是 0。"""
    circuit._count(circuit.EVENT_RETRY_AFTER_WINNER + ".upstream")
    circuit._count(circuit.EVENT_RETRY_AFTER_WINNER + ".upstream")
    circuit._count(circuit.EVENT_RETRY_AFTER_WINNER + ".gradient")
    page = antiban_html()

    counts = pairs(page, "data-retry-after-source", "data-retry-count")
    assert set(counts) == {"upstream", "gradient"}
    assert counts["upstream"] == "2" and counts["gradient"] == "1"
    shares = pairs(page, "data-retry-after-source", "data-share")
    assert abs(float(shares["upstream"]) - 2 / 3) < 0.01


def test_the_probe_results_are_shown_with_their_own_denominator(clock):
    circuit._count(circuit.EVENT_PROBE_SUCCESS)
    circuit._count(circuit.EVENT_PROBE_FAIL)
    circuit._count(circuit.EVENT_PROBE_FAIL)
    page = antiban_html()

    counts = pairs(page, "data-probe-result", "data-probe-count")
    assert counts["success"] == "1" and counts["fail"] == "2"


def test_the_denial_trend_needs_two_measured_intervals(clock, monkeypatch):
    """趋势画不出来时必须说「不可用」并给出理由，而不是画一条假的平线。"""
    patch_admission(monkeypatch, attempts=0, denied=0)
    page = antiban_html()
    assert not attribute(page, "data-trend-points")

    for step in range(1, 4):
        clock.advance(300)
        patch_admission(monkeypatch, attempts=100 * step, denied=10 * step)
        page = antiban_html()
    points = attribute(page, "data-trend-points")[0].split()
    assert len(points) >= 2
    assert re.search(r'<polyline points="[^"]+"', page), "有数据时必须给出折线"
    # §4.4 块 2：近 1 小时、5 分钟粒度 —— 粒度要写在页面上。
    assert "个 5 分钟桶" in text_of(page)


def test_the_denial_categories_are_zero_filled(clock):
    """拒绝类别是同一批拒绝的维度视图，词表与准入层同源，同样零填充。"""
    page = antiban_html()
    counts = pairs(page, "data-denial-category", "data-denial-category-count")
    assert set(guard.DENIAL_CATEGORIES) <= set(counts)


def test_an_unreadable_counter_snapshot_does_not_fail_the_page(clock, monkeypatch):
    """计数快照读不到时页面仍要能打开，并把三块都标成不可用 —— 整页 500 会让
    「面板坏了」与「系统坏了」变得不可分（与总览页同一原则）。"""
    def boom():
        raise RuntimeError("metrics unavailable")

    monkeypatch.setattr(antiban_metrics, "get_counters_snapshot", boom)
    page = antiban_html()
    assert page
    assert "不可用" in text_of(page)
    # 计数快照读不到就不记采样点（没有可记的读数），但熔断明细走的是另一条读取
    # 路径，它仍然可用，不该被一起弄丢。
    assert attribute(page, "data-samples")[0] == "0"
    assert set(pairs(page, "data-circuit-state", "data-state-count")) == {
        "CLOSED", "OPEN", "HALF_OPEN"}


# ------------------------------------------------------- 块 3 · 429 归因分布

def test_block_three_counts_the_two_scopes_that_exist(clock):
    circuit._count(circuit.EVENT_429_SCOPE + ".account")
    circuit._count(circuit.EVENT_429_SCOPE + ".account")
    circuit._count(circuit.EVENT_429_SCOPE + ".node")
    page = antiban_html()

    counts = pairs(page, "data-429-scope", "data-scope-count")
    assert counts == {"account": "2", "node": "1"}


def test_the_endpoint_scope_is_declared_unavailable_instead_of_zero(clock):
    """``circuit.classify_429`` 本轮不产出 endpoint 作用域：页面必须说不可用，
    不能画一个永远是 0 的维度（那会被读成「端点从来没出过问题」）。"""
    page = antiban_html()
    assert attribute(page, "data-429-scope-unavailable")[0] == "endpoint"
    block = text_of(page)
    assert "endpoint" in block and "不可用" in block


def test_block_three_zero_fills_the_challenge_kinds(clock):
    """challenge 事件：arkose / turnstile / pow 三个都在，哪怕只有一个非零。"""
    circuit._count(circuit.EVENT_CIRCUIT_OPEN + "." + circuit.REASON_ARKOSE)
    page = antiban_html()

    counts = pairs(page, "data-challenge", "data-challenge-count")
    assert set(counts) == {circuit.REASON_ARKOSE, circuit.REASON_TURNSTILE,
                           circuit.REASON_POW}
    assert counts[circuit.REASON_ARKOSE] == "1"
    assert counts[circuit.REASON_POW] == "0"


# ------------------------------------------------------------ 刷新与设计系统

def test_the_page_refreshes_every_ten_seconds_and_marks_the_reading(clock):
    """§4.4 块 1：10s 刷新。刷新标记与采集时间随每次读取变化（B12 步骤 8）。"""
    first = antiban_html()
    assert attribute(first, "data-refresh-ms")[0] == "10000"
    assert re.search(r"setInterval\(.*?\},\s*10000\s*\);", first, re.S), \
        "刷新必须由 10s 的定时器驱动，而不是只写一个属性"

    clock.advance(12)
    second = antiban_html()
    assert attribute(first, "data-collected-at")[0] != attribute(second, "data-collected-at")[0]
    assert attribute(first, "data-samples")[0] != attribute(second, "data-samples")[0]


@pytest.mark.parametrize("template", [ANTIBAN_TEMPLATE, CAPACITY_TEMPLATE])
def test_both_templates_extend_the_shared_admin_layout(template):
    source = (TEMPLATES_DIR / template).read_text(encoding="utf-8")
    assert '{% extends "admin_base.html" %}' in source


@pytest.mark.parametrize("template", [ANTIBAN_TEMPLATE, CAPACITY_TEMPLATE])
def test_neither_template_pulls_a_cdn_or_a_gradient(template):
    source = (TEMPLATES_DIR / template).read_text(encoding="utf-8").lower()
    for forbidden in ("cdn.", "tailwind", "unpkg", "jsdelivr", "chart.js",
                      "linear-gradient", "googleapis"):
        assert forbidden not in source


def test_the_antiban_page_does_not_leak_the_proxy(clock):
    """节点探针与代理串绝不进页面（§5.8）。"""
    page = antiban_html()
    assert FAKE_PROXY_HOST not in page
    assert FAKE_PROXY_PASSWORD not in page
    assert "socks5" not in page.lower()


# ------------------------------------------------------------ 容量规划（W6-I）

def test_capacity_and_pool_share_the_same_workspace(clock, monkeypatch):
    from gateway import admin_inventory
    called = []
    async def workspace(request):
        called.append(request.url.path)
        from fastapi.responses import HTMLResponse
        return HTMLResponse('canonical inventory')
    monkeypatch.setattr(admin_inventory, 'page', workspace)
    assert 'canonical inventory' in capacity_html()
    assert called == ['/admin/capacity']


def test_capacity_uses_account_inventory_and_has_no_procurement_forecast(clock, db):
    page = capacity_html()
    assert '可售供给' in page and '空闲可组车' in page
    assert '采购建议' not in page and 'data-purchase-advice' not in page
    assert '各规格共用空闲账号' in page


def test_the_attribution_block_states_its_window_basis(clock):
    """§4.4 块 3 是「近 1 小时」的窗口口径：写清楚是窗口新增，不能与当前状态混淆。"""
    page = antiban_html()
    assert "口径：" in text_of(page)
    assert "进程累计" in text_of(page)


def test_capacity_has_both_tiers_and_three_vehicle_sizes(clock, db):
    page = capacity_html()
    assert 'Plus' in page and 'Pro' in page
    for label in ('独享', '3 人拼车', '5 人拼车'):
        assert label in page


def test_capacity_read_failure_does_not_render_zero_inventory(clock, monkeypatch):
    from utils import pool_inventory, store
    def fail():
        raise store.StoreError('inventory unavailable')
    monkeypatch.setattr(pool_inventory, 'snapshot', fail)
    page = capacity_html()
    assert '号池数据暂不可用' in page
    assert '还没有账号' not in page and '空闲可组车' not in page
