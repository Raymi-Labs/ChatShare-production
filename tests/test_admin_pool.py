"""W6-B · 号池管理 ``/admin/pool``：列表 + 单条详情 + 筛选 / 搜索 / 排序 / 分页。

规格来源（断言全部由设计文档派生，不复述实现细节）：
  * ``INTERFACE_DESIGN.md`` §4.2.2「列表」——12 个必需列、7 类筛选、搜索范围
    （备注 + 分组 + 账号摘要 + 档位，不只搜名字）、服务端排序白名单、分页 20/50/100
  * §4.2.2 的四条做法——列显隐 + **版本化迁移**、lite DTO + ETag/304、
    跨页两级全选（筛选一变即清空）、按筛选批量（本项交付选择模型）
  * §4.2.8「详情抽屉」——身份 / 验证状态 / 健康 / 席位清单 / 绑定代理 / 变更历史
  * §4.2.5「编辑」——元数据可改，**凭据本体不可编辑**
  * §5.8 / §7「读操作的匿名化」——列表与快照只返回 ``anon_id`` 摘要
  * §2.2 / §2.3——单一设计系统、零外部依赖、状态用「形状 + 文案」
  * ``BROWSER_ACCEPTANCE.md`` B3（列表验收步骤逐条）与 D2（管理侧同步可见）

三条判据贯穿全文件，每条都对应一个可失败的断言：
  1. **列与交互齐全**：B3 的 12 列、7 类筛选、两级全选、列显隐、分页档位、
     自动刷新档位一个不少。
  2. **不回显凭据**：页面、JSON、详情三处都不得出现 token、代理 URL、代理凭据、
     上游原文；账号与节点只以不可逆摘要出现。
  3. **取不到就写「不可用」**：读失败必须是「不可用」+ 原因，绝不用 0 或空串冒充。

隔离：不发网络请求，不读真实 ``data/``（conftest 已 chdir 到临时目录）；数据源
（账号表 / 用户表 / 熔断表 / 节点登记处）在本文件里全部换成合成读数。
"""

import asyncio
import hashlib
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
from gateway import admin, admin_pool
from utils import fleet_health, store
from utils.antiban import bucket as antiban_bucket
from utils.antiban import circuit as antiban_circuit
from utils.antiban.concurrency import anon_id

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = PROJECT_ROOT / "templates"
ADMIN_PASSWORD = "test-admin-password"

# 真实闸门（autouse 的 ``authorized`` 会把它换掉，边界用例再换回来）。
REAL_REQUIRE_ADMIN_AUTH = admin.require_admin_auth

# 合成凭据：断言「它们不出现在页面/接口里」，而不是断言真值。
FAKE_TOKEN = "eyJhbGciOiJIUzI1NipoolW6B135790"
FAKE_TOKEN_2 = "sess-pool-w6b-0002"
FAKE_TOKEN_3 = "rt_" + "W6bTest0" * 8
FAKE_PROXY_PASSWORD = "w6b-secret-pass"
FAKE_PROXY_URL = f"socks5h://w6b-user:{FAKE_PROXY_PASSWORD}@203.0.113.77:1080"
FAKE_PROXY_HOST = "203.0.113.77"

POOL_HTML = "admin_pool.html"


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
def clean_admin_state():
    admin.rate_limit_buckets.clear()
    yield
    admin.rate_limit_buckets.clear()


@pytest.fixture(autouse=True)
def admin_session(monkeypatch, clean_admin_state):
    """管理页自带鉴权（不走 ``require_admin_auth``），夹具只把环境摆干净并带上 cookie。

    ``admin_password`` 换成测试口令、白名单置空、限流桶清空：边界用例再逐项改回去。
    """
    monkeypatch.setattr(admin, "admin_password", ADMIN_PASSWORD)
    monkeypatch.setattr(admin, "admin_ip_whitelist", [])
    monkeypatch.setattr(admin, "admin_ip_whitelist_bypass_file", "")


@pytest.fixture(autouse=True)
def clean_sources(monkeypatch):
    """数据源默认接在「空号池 + 无熔断 + 无节点 + 无席位」上。

    每个用例再由 helper 换成自己需要的读数；这样任何用例都不会意外读到别的
    用例留下的进程内状态。
    """
    monkeypatch.setattr(store, "list_accounts", lambda: [])
    monkeypatch.setattr(store, "list_users", lambda: [])
    monkeypatch.setattr(store, "list_user_auth", lambda: [])
    monkeypatch.setattr(store, "list_orders", lambda *args, **kwargs: [])
    monkeypatch.setattr(store, "get_meta", lambda key, **kwargs: "1")
    monkeypatch.setattr(antiban_circuit, "snapshot_circuit_state",
                        lambda token: {"state": "CLOSED", "backoff_level": 0,
                                       "next_available": 0.0, "last_error_kind": ""})
    monkeypatch.setattr(antiban_circuit, "is_token_dead", lambda token: False)
    monkeypatch.setattr(antiban_bucket, "get_bucket_proxy", lambda token: None)
    monkeypatch.setattr(antiban_bucket, "node_health", lambda bucket_id, **kwargs: "healthy")
    monkeypatch.setattr(antiban_bucket, "account_location", lambda token: {"current": None})
    monkeypatch.setattr(fleet_health, "get_last_verdict", lambda token: {})
    monkeypatch.setattr(fleet_health, "get_last_dimensions", lambda token: {})
    yield


# --------------------------------------------------------------------- 请求助手

def make_request(method="GET", *, query="", path="/admin/pool", cookies=None, headers=None,
                 form=None):
    """一个最小可用的 ASGI 请求。``form`` 会编码成真正的 urlencoded 请求体，
    这样 ``await request.form()`` 走的是 Starlette 的正常路径，而不是替身属性。"""
    body = urlencode(form or {}).encode("utf-8")
    state = {"sent": False}

    async def receive():
        if not state["sent"]:
            state["sent"] = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.Future()

    raw_headers = []
    for key, value in (headers or {}).items():
        raw_headers.append((key.lower().encode(), str(value).encode()))
    if form is not None:
        raw_headers.append((b"content-type", b"application/x-www-form-urlencoded"))
    if cookies:
        raw_headers.append((b"cookie", cookies.encode()))
    scope = {
        "type": "http", "http_version": "1.1", "method": method,
        "path": path, "raw_path": path.encode(), "query_string": query.encode(),
        "headers": raw_headers, "scheme": "http", "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
        "asgi": {"version": "3.0", "spec_version": "2.3"},
    }
    return Request(scope, receive)


def call(coro):
    return asyncio.run(coro)


def page_html(query="", cookies=f"admin_auth={ADMIN_PASSWORD}", **kwargs):
    """页面默认带管理 cookie —— 页面走的是**真实**的 cookie 判定。"""
    return call(admin_pool.routing_admin_pool_page(
        make_request(query=query, path="/admin/pool", cookies=cookies, **kwargs))).body.decode("utf-8")


def data_response(query="", headers=None):
    return call(admin_pool.routing_admin_pool_data(
        make_request(query=query, path="/admin/pool/data", headers=headers)))


def data_of(query=""):
    return json.loads(data_response(query).body)


class _Params:
    """把 ``"a=1&b=2"`` 变成 query_params 的样子（与 Request 的行为一致）。"""

    def __init__(self, raw):
        self._data = {}
        for chunk in (raw or "").split("&"):
            if not chunk:
                continue
            key, _, value = chunk.partition("=")
            self._data.setdefault(key, []).append(value)

    def get(self, key, default=None):
        values = self._data.get(key)
        return values[0] if values else default


# --------------------------------------------------------------------- 合成数据

def account_row(token, *, plan="plus", group="", note="", nickname="", status="healthy",
                last_check=0, created=None, updated=None):
    return {
        "token": token, "token_type": "", "plan_type": plan, "real_email": "",
        "nickname": nickname, "status": status, "proxy_name": "", "proxy_url": "",
        "group_name": group, "impersonate": "", "user_agent": "", "note": note,
        "refresh_info": "", "fingerprint": "",
        "last_health_check": last_check,
        "created_at": created if created is not None else int(time.time()) - 86400,
        "updated_at": updated if updated is not None else int(time.time()) - 3600,
    }


def user_row(seed, account, *, plan="plus", status="active"):
    return {"seed": seed, "plan_type": plan, "current_account": account,
            "status": status, "created_at": 0, "updated_at": 0}


def instal(monkeypatch, accounts=(), users=(), circuits=None, proxies=None, verdicts=None):
    """把四个数据源换成合成读数。``circuits`` / ``proxies`` / ``verdicts`` 按 token 索引。"""
    monkeypatch.setattr(store, "list_accounts", lambda: [dict(row) for row in accounts])
    monkeypatch.setattr(store, "list_users", lambda: [dict(row) for row in users])
    circuits = circuits or {}
    proxies = proxies or {}
    verdicts = verdicts or {}
    monkeypatch.setattr(
        antiban_circuit, "snapshot_circuit_state",
        lambda token: dict(circuits.get(token, {
            "state": "CLOSED", "backoff_level": 0,
            "next_available": 0.0, "last_error_kind": ""})))
    monkeypatch.setattr(antiban_bucket, "get_bucket_proxy", lambda token: proxies.get(token))
    monkeypatch.setattr(fleet_health, "get_last_verdict", lambda token: dict(verdicts.get(token, {})))


def header_cells(html):
    """表头单元格文本（去空白与「/」「·」），B3 步骤 1 的归一化口径。"""
    thead = html.split("<thead>", 1)[1].split("</thead>", 1)[0]
    cells = re.findall(r"<th\b[^>]*>(.*?)</th>", thead, re.S)
    return [re.sub(r"[\s/·]+", "", re.sub(r"<[^>]+>", "", cell)) for cell in cells]


def visible_headers(html):
    thead = html.split("<thead>", 1)[1].split("</thead>", 1)[0]
    out = []
    for match in re.finditer(r"<th\b([^>]*)>(.*?)</th>", thead, re.S):
        if "hidden" in match.group(1):
            continue
        out.append(re.sub(r"[\s/·]+", "", re.sub(r"<[^>]+>", "", match.group(2))))
    return out


def row_anons(html):
    body = html.split("<tbody", 1)[1].split("</tbody>", 1)[0]
    return re.findall(r'<tr data-anon="([^"]*)"', body)


# ------------------------------------------------------------------------ 鉴权

def test_the_pool_page_uses_the_existing_admin_gate(real_admin_gate, clean_admin_state,
                                                    monkeypatch):
    """新增的管理页必须挂同一道闸门 —— 不许因为「只是看一眼」就放宽。"""
    monkeypatch.setattr(admin, "admin_password", ADMIN_PASSWORD)
    monkeypatch.setattr(admin, "admin_ip_whitelist", [])
    monkeypatch.setattr(admin, "admin_ip_whitelist_bypass_file", "")

    anonymous = call(admin_pool.routing_admin_pool_page(make_request(path="/admin/pool")))
    assert anonymous.status_code == 302
    assert anonymous.headers["location"].endswith("/admin/login")

    admitted = call(admin_pool.routing_admin_pool_page(
        make_request(path="/admin/pool", cookies=f"admin_auth={ADMIN_PASSWORD}")))
    assert admitted.status_code == 200


def test_the_pool_page_is_refused_outside_the_ip_whitelist(real_admin_gate, clean_admin_state,
                                                           monkeypatch):
    monkeypatch.setattr(admin, "admin_password", ADMIN_PASSWORD)
    monkeypatch.setattr(admin, "admin_ip_whitelist", ["10.0.0.0/8"])
    monkeypatch.setattr(admin, "admin_ip_whitelist_bypass_file", "")

    with pytest.raises(HTTPException) as excinfo:
        call(admin_pool.routing_admin_pool_page(
            make_request(path="/admin/pool", cookies=f"admin_auth={ADMIN_PASSWORD}")))
    assert excinfo.value.status_code == 403


def test_the_pool_page_is_disabled_without_an_admin_password(real_admin_gate, clean_admin_state,
                                                             monkeypatch):
    monkeypatch.setattr(admin, "admin_password", "")
    monkeypatch.setattr(admin, "admin_ip_whitelist", [])
    monkeypatch.setattr(admin, "admin_ip_whitelist_bypass_file", "")

    with pytest.raises(HTTPException) as excinfo:
        call(admin_pool.routing_admin_pool_page(make_request(path="/admin/pool")))
    assert excinfo.value.status_code == 503


def test_the_data_and_edit_endpoints_are_behind_the_admin_boundary(real_admin_gate,
                                                                   clean_admin_state,
                                                                   monkeypatch):
    """列表接口与写接口都不能只靠「页面挡住了」——它们各自也要过闸门。"""
    monkeypatch.setattr(admin, "admin_password", ADMIN_PASSWORD)
    monkeypatch.setattr(admin, "admin_ip_whitelist", [])
    monkeypatch.setattr(admin, "admin_ip_whitelist_bypass_file", "")

    with pytest.raises(HTTPException) as data_exc:
        call(admin_pool.routing_admin_pool_data(make_request(path="/admin/pool/data")))
    assert data_exc.value.status_code == 401

    with pytest.raises(HTTPException) as edit_exc:
        call(admin_pool.routing_admin_pool_edit(
            make_request(method="POST", path="/admin/pool/accounts/anon:x/edit"), "anon:x"))
    assert edit_exc.value.status_code == 401


def test_the_pool_routes_are_mounted_at_the_documented_paths():
    """§4.0 的 ``/admin/pool`` 必须真的挂在 app 上（含 api_prefix 变体）。"""
    from app import app
    from utils.configs import api_prefix
    paths = {getattr(route, "path", "") for route in app.routes}
    for path in ("/admin/pool", "/admin/pool/data", "/admin/pool/accounts/{anon_id}/edit"):
        assert path in paths, path
        if api_prefix:
            assert f"/{api_prefix}{path}" in paths, path


# ------------------------------------------------------------------------ 列

def test_the_list_carries_the_required_formal_trial_and_credential_columns(monkeypatch):
    """号池同时呈现正式席位、试用负载和不泄密的凭据状态。"""
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    headers = set(header_cells(page_html()))
    for required in ("账号", "档位", "熔断状态", "正式席位", "试用挂载", "试用在途",
                     "凭据状态", "退避剩余", "当前节点", "分组", "标签", "最近错误",
                     "最后验证", "操作"):
        assert required in headers, required
    assert len(admin_pool.REQUIRED_COLUMNS) == 14


def test_the_heavy_columns_are_hidden_by_default_but_switchable(monkeypatch):
    """Swiss：保留核心扫描列，诊断列默认收起，所有列仍可打开。"""
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    html = page_html()
    hidden = set(admin_pool.DEFAULT_HIDDEN_COLUMNS)
    assert hidden, "至少要有可开关的列，否则「列显隐」是个空控件"
    assert not (hidden & {"account", "plan", "circuit", "seats", "trial_inflight", "last_error", "actions"})
    assert {"credential", "backoff", "node", "last_check"} <= hidden
    for header in visible_headers(html):
        assert header not in {"备注", "加入时间", "退避级别"}, header
    for key in hidden:
        assert f'data-col-toggle="{key}"' in html, key


def test_the_column_preferences_persist_under_versioned_keys(monkeypatch):
    """§4.2.2 第 1 条：带版本号的持久化键 + 默认值变更时强制迁移。"""
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    html = page_html()
    assert admin_pool.HIDDEN_VERSION_KEY == admin_pool.HIDDEN_STORAGE_KEY + "-version"
    assert f'"{admin_pool.HIDDEN_STORAGE_KEY}"' in html
    assert f'"{admin_pool.HIDDEN_VERSION_KEY}"' in html
    assert "localStorage" in html
    assert "COLUMN_VERSION" in html
    assert "removeItem" in html or "serverDefaults" in html, \
        "版本不匹配时必须回到默认，否则新默认对老用户不生效"


def test_the_first_visit_keeps_the_server_side_defaults():
    """默认隐藏的列不能被「首次访问」的脚本放出来。

    这是一次真实缺陷：脚本原先在首访时返回空集合，于是默认隐藏的列全部冒出来，
    「重列默认隐藏」当场失效。默认值只能有一份 —— 服务端渲染出来的那一份。
    """
    source = (TEMPLATES_DIR / POOL_HTML).read_text(encoding="utf-8")
    assert "serverDefaults" in source
    assert re.search(r'querySelectorAll\("thead th\[data-col\]\[hidden\]"\)', source)
    assert re.search(r"if \(version !== COLUMN_VERSION\)[\s\S]{0,240}?serverDefaults\(\)", source), \
        "版本不匹配的分支必须回到服务端默认，而不是空集合"


def test_the_column_toggle_actually_hides_the_column():
    """列显隐是页内行为：控件、目标列、持久化三者必须在同一份模板里接上。"""
    source = (TEMPLATES_DIR / POOL_HTML).read_text(encoding="utf-8")
    assert "data-col-toggle" in source
    assert "data-col=" in source or "data-col " in source
    assert "node.hidden = state.hidden.has" in source


# --------------------------------------------------------------- 不回显凭据

def test_the_pool_never_echoes_tokens_or_proxies(monkeypatch):
    """B3 步骤 3 是硬性安全判据：页面与接口都不得出现明文凭据。"""
    instal(monkeypatch, [
        account_row(FAKE_TOKEN, note="primary", group="g-a"),
        account_row(FAKE_TOKEN_2),
        account_row(FAKE_TOKEN_3),
    ], circuits={FAKE_TOKEN: {"state": "OPEN", "backoff_level": 1,
                              "next_available": time.time() + 900,
                              "last_error_kind": "rate_limit"}},
       proxies={FAKE_TOKEN: FAKE_PROXY_URL})

    blobs = [page_html(), json.dumps(data_of(), ensure_ascii=False)]
    for token in (FAKE_TOKEN, FAKE_TOKEN_2, FAKE_TOKEN_3):
        for blob in blobs:
            assert token not in blob
            assert token[:32] not in blob, "token 前缀不是脱敏"
    for blob in blobs:
        assert FAKE_PROXY_PASSWORD not in blob
        assert FAKE_PROXY_HOST not in blob
        assert "socks5h://" not in blob
        assert "w6b-user" not in blob


def test_the_cells_match_the_acceptance_credential_patterns(monkeypatch):
    """B3 步骤 3 的硬性安全判据（逐字照抄）：全部单元格文本不得匹配

    ``eyJ`` / ``sess-`` / ``rt_`` / ``sk-`` / ``Bearer `` / 长度 ≥ 32 的十六进制串。
    """
    instal(monkeypatch, [
        account_row(FAKE_TOKEN, note="note-a", group="g-a"),
        account_row(FAKE_TOKEN_2),
        account_row(FAKE_TOKEN_3),
    ], proxies={FAKE_TOKEN: FAKE_PROXY_URL}, users=[user_row("seed-a", FAKE_TOKEN)])

    body = page_html().split("<tbody", 1)[1].split("</tbody>", 1)[0]
    texts = [re.sub(r"<[^>]+>", "", cell)
             for cell in re.findall(r"<td\b[^>]*>(.*?)</td>", body, re.S)]
    assert texts, "没有读到单元格，判据就没被执行"
    for pattern in (r"eyJ", r"sess-", r"rt_", r"sk-", r"Bearer ", r"\b[0-9a-fA-F]{32,}\b"):
        for text in texts:
            assert not re.search(pattern, text), (pattern, text)


def test_the_rows_are_keyed_by_an_irreversible_digest(monkeypatch):
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    body = data_of()
    row = body["rows"][0]
    expected = "anon:" + hashlib.sha256(FAKE_TOKEN.encode("utf-8")).hexdigest()[:12]
    assert row["anon_id"] == expected
    assert "token" not in row, "内部定位键不得进 lite DTO"
    assert set(row) <= {
        "anon_id", "plan", "credential", "circuit", "backoff_level", "backoff_s",
        "backoff_mmss", "seats_used", "seats_capacity", "node", "group", "note",
        "nickname", "enabled", "status", "bound", "last_error", "last_check",
        "created", "cells", "tags", "trial_bound", "trial_inflight", "credential_presence",
    }
    presence = row.get("credential_presence")
    if presence is not None:
        assert set(presence) <= {"access_token", "session_token", "refresh_token"}
        assert all(value in (True, False, None) for value in presence.values())


def test_the_node_column_is_a_digest_not_a_url(monkeypatch):
    instal(monkeypatch, [account_row(FAKE_TOKEN)], proxies={FAKE_TOKEN: FAKE_PROXY_URL})
    row = data_of()["rows"][0]
    assert row["node"] == anon_id(FAKE_PROXY_URL)
    assert "203.0.113.77" not in json.dumps(row, ensure_ascii=False)


# ---------------------------------------------------------------- 筛选控件

def test_the_seven_filter_controls_exist(monkeypatch):
    """B3 步骤 4：档位 / 熔断状态 / 退避级别 / 分组 / 标签 / 启用状态 / 是否有绑定席位。"""
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    html = page_html()
    for name in ("plan", "circuit", "backoff", "group", "tag", "status", "bound"):
        assert f'name="{name}"' in html, name


@pytest.mark.parametrize("query,expected", [
    ("plan=plus", [FAKE_TOKEN, FAKE_TOKEN_3]),
    ("plan=pro", [FAKE_TOKEN_2]),
    ("circuit=OPEN", [FAKE_TOKEN_3]),
    ("backoff=1", [FAKE_TOKEN_3]),
    ("group=g-a", [FAKE_TOKEN]),
    ("status=disabled", [FAKE_TOKEN_2]),
    ("bound=bound", [FAKE_TOKEN]),
    ("bound=unbound", [FAKE_TOKEN_2, FAKE_TOKEN_3]),
])
def test_each_filter_narrows_the_set(query, expected, monkeypatch):
    """7 类筛选逐条生效；``tag`` 无后端字段，单独在下一个用例里处理。"""
    instal(monkeypatch, [
        account_row(FAKE_TOKEN, group="g-a", plan="plus"),
        account_row(FAKE_TOKEN_2, plan="pro", status="disabled"),
        account_row(FAKE_TOKEN_3, plan="plus", group="g-b"),
    ], users=[user_row("seed-a", FAKE_TOKEN, status="active")],
       circuits={FAKE_TOKEN_3: {"state": "OPEN", "backoff_level": 1,
                                "next_available": time.time() + 600,
                                "last_error_kind": "rate_limit"}})
    got = {row["anon_id"] for row in data_of(query)["rows"]}
    assert got == {anon_id(token) for token in expected}


def test_the_tag_filter_refuses_instead_of_silently_ignoring(monkeypatch):
    """标签没有后端字段：筛它就返回空集并说明，不许悄悄忽略条件。

    静默忽略会让运营者以为「筛过了」，而看到的是全量 —— 那比筛不出来危险。
    """
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    assert data_of("tag=anything")["rows"] == []
    assert "标签" in page_html() and "不可用" in page_html()


# ------------------------------------------------------------------ 搜索范围

def test_search_reaches_the_note_not_only_the_name(monkeypatch):
    """B3 步骤 7：搜索范围含备注（参考实现的「只搜名字」被调研标为弱点）。"""
    instal(monkeypatch, [
        account_row(FAKE_TOKEN, note="ba-remark-777"),
        account_row(FAKE_TOKEN_2, note="other"),
    ])
    rows = data_of("q=ba-remark-777")["rows"]
    assert [row["anon_id"] for row in rows] == [anon_id(FAKE_TOKEN)]


def test_search_reaches_the_group(monkeypatch):
    """B3 步骤 8。"""
    instal(monkeypatch, [
        account_row(FAKE_TOKEN, group="ba-group-777"),
        account_row(FAKE_TOKEN_2, group="elsewhere"),
    ])
    rows = data_of("q=ba-group-777")["rows"]
    assert [row["anon_id"] for row in rows] == [anon_id(FAKE_TOKEN)]


def test_search_reaches_the_plan(monkeypatch):
    """B3 步骤 9：搜 ``plus`` 时每一行的档位都是 Plus。"""
    instal(monkeypatch, [
        account_row(FAKE_TOKEN, plan="plus"),
        account_row(FAKE_TOKEN_2, plan="plus"),
        account_row(FAKE_TOKEN_3, plan="pro"),
    ])
    rows = data_of("q=plus")["rows"]
    assert rows, "搜 plus 不该是空集"
    assert {row["plan"] for row in rows} == {"plus"}


def test_search_reaches_the_account_digest(monkeypatch):
    instal(monkeypatch, [account_row(FAKE_TOKEN), account_row(FAKE_TOKEN_2)])
    digest = anon_id(FAKE_TOKEN)
    rows = data_of(f"q={digest}")["rows"]
    assert [row["anon_id"] for row in rows] == [digest]


# -------------------------------------------------------------------- 排序

def test_sorting_by_last_check_flips_direction(monkeypatch):
    """B3 步骤 10：点列头排序 → 行序变化；再点一次 → 反向。"""
    now = int(time.time())
    instal(monkeypatch, [
        account_row(FAKE_TOKEN, last_check=now - 30),
        account_row(FAKE_TOKEN_2, last_check=now - 9000),
        account_row(FAKE_TOKEN_3, last_check=now - 300),
    ])
    asc = [row["anon_id"] for row in data_of("sort=last_check&dir=asc")["rows"]]
    desc = [row["anon_id"] for row in data_of("sort=last_check&dir=desc")["rows"]]
    assert asc == [anon_id(FAKE_TOKEN_2), anon_id(FAKE_TOKEN_3), anon_id(FAKE_TOKEN)]
    assert desc == list(reversed(asc))


def test_clicking_the_same_header_twice_reverses_the_link(monkeypatch):
    """B3 步骤 10：点列头 → 排序；再点一次 → 反向。

    「反向」是链接自己的契约：第二次点击必须给出与当前方向相反的地址，
    否则点两下等于点一下。
    """
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    first = admin_pool.parse_query(_Params(""))
    assert admin_pool._next_direction("last_check", first) == admin_pool.SORT_KEYS["last_check"]

    second = admin_pool.parse_query(_Params("sort=last_check&dir=desc"))
    assert admin_pool._next_direction("last_check", second) == "asc"

    third = admin_pool.parse_query(_Params("sort=last_check&dir=asc"))
    assert admin_pool._next_direction("last_check", third) == "desc"

    html = page_html("sort=last_check&dir=desc")
    assert "dir=asc" in html, "当前是 desc 时，列头链接必须指向 asc"


def test_sorting_by_seats_and_created(monkeypatch):
    now = int(time.time())
    instal(monkeypatch, [
        account_row(FAKE_TOKEN, created=now - 100),
        account_row(FAKE_TOKEN_2, created=now - 10),
    ], users=[user_row("seed-a", FAKE_TOKEN),
              user_row("seed-b", FAKE_TOKEN),
              user_row("seed-c", FAKE_TOKEN_2)])
    by_seats = [row["anon_id"] for row in data_of("sort=seats&dir=desc")["rows"]]
    assert by_seats == [anon_id(FAKE_TOKEN), anon_id(FAKE_TOKEN_2)]
    by_age = [row["anon_id"] for row in data_of("sort=created&dir=asc")["rows"]]
    assert by_age == [anon_id(FAKE_TOKEN), anon_id(FAKE_TOKEN_2)]


def test_an_unknown_sort_key_falls_back_to_the_whitelist(monkeypatch):
    """§4.2.2：服务端排序走白名单 —— 任意字段名不许直接进排序实现。"""
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    assert admin_pool.parse_query(_Params("sort=token;DROP&dir=asc"))["sort"] == \
        admin_pool.DEFAULT_SORT_KEY
    assert admin_pool.sort_key_for("token") == admin_pool.DEFAULT_SORT_KEY


def test_rows_without_a_reading_do_not_take_the_top_of_the_list(monkeypatch):
    """没验证过的行不该在「最后验证」排序里排到最前 —— 那是把「没有数据」当最新。"""
    now = int(time.time())
    instal(monkeypatch, [
        account_row(FAKE_TOKEN, last_check=0),
        account_row(FAKE_TOKEN_2, last_check=now - 60),
    ])
    rows = data_of("sort=last_check&dir=desc")["rows"]
    assert [row["anon_id"] for row in rows] == [anon_id(FAKE_TOKEN_2), anon_id(FAKE_TOKEN)]


# -------------------------------------------------------------------- 分页

def test_the_page_sizes_are_20_50_100_and_the_total_does_not_move(monkeypatch):
    """B3 步骤 11：切分页档位不改总数。"""
    accounts = [account_row(f"tok-{index:03d}") for index in range(45)]
    instal(monkeypatch, accounts)
    assert admin_pool.PAGE_SIZES == (20, 50, 100)

    totals = set()
    for size in admin_pool.PAGE_SIZES:
        body = data_of(f"size={size}")
        totals.add(body["total"])
        assert len(body["rows"]) <= size
        assert body["page_size"] == size
    assert totals == {45}
    assert len(data_of("size=20")["rows"]) == 20
    assert len(data_of("size=50")["rows"]) == 45


def test_an_out_of_range_page_is_clamped_instead_of_failing(monkeypatch):
    """页码越界不报错，也不给一张空白表：归一化到最后一页。"""
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    body = data_of("page=99&size=20")
    assert body["page"] == 1
    assert len(body["rows"]) == 1
    assert admin_pool.paginate([1, 2, 3], 99, 20) == ([1, 2, 3], 1, 1)
    assert admin_pool.paginate([1, 2, 3], "x", 20) == ([1, 2, 3], 1, 1)


def test_an_invalid_page_size_falls_back_to_the_default(monkeypatch):
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    assert data_of("size=9999")["page_size"] == admin_pool.DEFAULT_PAGE_SIZE


def test_the_second_page_continues_the_first(monkeypatch):
    accounts = [account_row(f"tok-{index:03d}", created=1000 + index) for index in range(25)]
    instal(monkeypatch, accounts)
    first = [row["anon_id"] for row in data_of("size=20&page=1&sort=created&dir=asc")["rows"]]
    second = [row["anon_id"] for row in data_of("size=20&page=2&sort=created&dir=asc")["rows"]]
    assert len(first) == 20 and len(second) == 5
    assert not (set(first) & set(second)), "分页之间不许重复"


# ------------------------------------------------------------ 两级全选与清空

def test_the_two_level_select_all_exists(monkeypatch):
    """§4.2.2 第 3 条：本页全选 + 全选筛选结果（跨页）。"""
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    html = page_html()
    assert 'id="pool-select-page"' in html
    assert 'id="pool-select-all"' in html
    assert "全选筛选结果" in html


def test_the_filtered_id_set_follows_the_filter(monkeypatch):
    """「全选筛选结果」抓的是**当前筛选**的全部 ID，不是本页。"""
    instal(monkeypatch, [account_row(f"tok-{index:03d}", plan="plus" if index < 30 else "pro")
                         for index in range(40)])
    body = data_of("size=20&plan=plus")
    assert len(body["all_ids"]) == 30, "跨页全选必须抓到筛选结果的全部 ID"
    assert len(body["rows"]) == 20


def test_a_filter_change_clears_the_selection():
    """§4.2.2 第 3 条：筛选或搜索一变即清空选择（不清空必然导致错选）。"""
    source = (TEMPLATES_DIR / POOL_HTML).read_text(encoding="utf-8")
    assert "clearSelection" in source
    assert re.search(r'addEventListener\("(change|submit|input)", clearSelection\)', source)
    for event in ("change", "submit"):
        assert f'"{event}", clearSelection' in source, event


# ---------------------------------------------------------- 自动刷新与静默窗

def test_the_refresh_tiers_and_the_quiet_window(monkeypatch):
    """§4.2.2 第 2 条：自动刷新档位 5/10/15/30s，行内操作后 15 秒静默窗。"""
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    html = page_html()
    assert admin_pool.REFRESH_OPTIONS == (5, 10, 15, 30)
    assert admin_pool.QUIET_WINDOW_S == 15
    for value in admin_pool.REFRESH_OPTIONS:
        assert f'value="{value}"' in html, value
    assert "quietUntil" in (TEMPLATES_DIR / POOL_HTML).read_text(encoding="utf-8")


# ------------------------------------------------------------ ETag / 304

def test_the_data_endpoint_serves_an_etag_and_answers_304(monkeypatch):
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    first = data_response()
    etag = first.headers.get("etag")
    assert etag, "lite DTO 必须带 ETag"
    assert first.status_code == 200

    second = data_response(headers={"if-none-match": etag})
    assert second.status_code == 304
    assert second.body == b"", "304 不带响应体"
    assert second.headers.get("etag") == etag


def test_the_etag_changes_when_the_rows_change(monkeypatch):
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    before = data_response().headers.get("etag")
    instal(monkeypatch, [account_row(FAKE_TOKEN), account_row(FAKE_TOKEN_2)])
    assert data_response().headers.get("etag") != before


def test_a_stale_etag_is_not_treated_as_a_match(monkeypatch):
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    response = data_response(headers={"if-none-match": 'W/"deadbeef"'})
    assert response.status_code == 200


def test_two_samples_at_the_same_instant_share_one_fingerprint(monkeypatch):
    """指纹不含采样时刻，且退避剩余取整到秒 —— 否则 304 永远命中不了，
    条件请求就退化成一个摆设。"""
    instal(monkeypatch, [account_row(FAKE_TOKEN)],
           circuits={FAKE_TOKEN: {"state": "OPEN", "backoff_level": 1,
                                  "next_available": time.time() + 522,
                                  "last_error_kind": "rate_limit"}})
    now = time.time()
    first, _ = admin_pool.pool_view(admin_pool.parse_query(_Params("")), now=now)
    second, _ = admin_pool.pool_view(admin_pool.parse_query(_Params("")), now=now)
    assert isinstance(first["rows"][0]["backoff_s"], int)
    assert admin_pool._etag_for(first) == admin_pool._etag_for(second)


# ---------------------------------------------------------------- 详情抽屉

def test_the_detail_panel_has_the_six_blocks(monkeypatch):
    """§4.2.8：身份 / 验证状态 / 健康 / 席位清单 / 绑定代理 / 变更历史。"""
    instal(monkeypatch, [account_row(FAKE_TOKEN, note="detail-note", group="g-a")],
           users=[user_row("seed-a", FAKE_TOKEN, plan="plus")],
           proxies={FAKE_TOKEN: FAKE_PROXY_URL},
           verdicts={FAKE_TOKEN: {"status": "healthy", "reason": "ok",
                                  "checked_at": int(time.time())}})
    assert admin_pool.DETAIL_BLOCKS == ("身份", "验证状态", "健康", "席位清单",
                                       "绑定代理", "变更历史")
    html = page_html(f"account={anon_id(FAKE_TOKEN)}")
    for block in admin_pool.DETAIL_BLOCKS:
        assert block in html, block
    assert "detail-note" in html
    assert FAKE_PROXY_PASSWORD not in html
    assert FAKE_PROXY_HOST not in html


def test_the_detail_panel_says_unavailable_where_there_is_no_source(monkeypatch):
    """变更历史今天没有记录源：写「不可用」，不拿别的东西顶替。"""
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    html = page_html(f"account={anon_id(FAKE_TOKEN)}")
    assert "暂无变更记录源" in html
    assert anon_id(FAKE_TOKEN) in html


def test_the_detail_panel_is_absent_until_an_account_is_picked(monkeypatch):
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    html = page_html()
    assert "从左侧列表点任一行的「编辑」打开单条详情" in html


def test_an_empty_pool_says_so_instead_of_rendering_a_blank_table():
    """§3.11 空状态：空白表格与「还没导入」是两件事。"""
    html = page_html()
    assert "号池是空的" in html
    assert row_anons(html) == []


def test_a_filter_that_matches_nothing_is_not_reported_as_an_empty_pool(monkeypatch):
    """筛没了 ≠ 号池空了：两种空状态的下一步动作不同。"""
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    html = page_html("q=zzz-nothing-matches")
    assert "没有命中" in html
    assert "号池是空的" not in html


def test_the_detail_panel_ignores_an_unknown_digest(monkeypatch):
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    detail = admin_pool.account_detail("anon:000000000000")
    assert detail is None
    assert admin_pool.account_detail("") is None


# ----------------------------------------------------- 取不到就写「不可用」

def test_an_unreadable_account_store_is_reported_not_shown_as_empty(monkeypatch):
    """「一个号都没有」与「读不出来」必须可分（§3.11 的查询失败态）。"""
    instal(monkeypatch, [account_row(FAKE_TOKEN)])

    def boom(key, **kwargs):
        raise store.StoreError("account store unavailable")
    monkeypatch.setattr(store, "get_meta", boom)

    body = data_of()
    assert body["available"] is False
    assert body["rows"] == []
    assert body["reason"]
    html = page_html()
    assert "不可用" in html and "账号列表不可用" in html


def test_an_unreadable_circuit_table_marks_the_column_unavailable(monkeypatch):
    instal(monkeypatch, [account_row(FAKE_TOKEN)])

    def boom(token):
        raise RuntimeError("circuit table unavailable")
    monkeypatch.setattr(antiban_circuit, "snapshot_circuit_state", boom)

    body = data_of()
    assert body["sources"]["circuit"]["available"] is False
    assert body["rows"], "一个源坏掉不该让整张表消失"


def test_the_seat_column_never_invents_a_capacity(monkeypatch):
    """容量未配置（0）时写「不可用」，不写 0 —— 0 会被读成「卖满了」。"""
    monkeypatch.setattr(admin_pool.configs, "max_shared_seeds_per_account", 0)
    instal(monkeypatch, [account_row(FAKE_TOKEN)], users=[user_row("seed-a", FAKE_TOKEN)])
    row = data_of()["rows"][0]
    assert row["seats_used"] == 1
    assert row["seats_capacity"] == 0
    cell = next(cell for cell in row["cells"] if cell["key"] == "seats")
    assert "不可用" in cell["text"]


def test_the_seat_count_only_counts_seats_that_occupy_capacity(monkeypatch):
    """保留期内的席位占容量（POOL §5.1 不变量 2），已释放的不占。"""
    monkeypatch.setattr(admin_pool.configs, "max_shared_seeds_per_account", 5)
    instal(monkeypatch, [account_row(FAKE_TOKEN)], users=[
        user_row("seed-a", FAKE_TOKEN, status="active"),
        user_row("seed-b", FAKE_TOKEN, status="holding"),
        user_row("seed-c", FAKE_TOKEN, status="frozen"),
    ])
    row = data_of()["rows"][0]
    assert row["seats_used"] == 2
    cell = next(cell for cell in row["cells"] if cell["key"] == "seats")
    assert cell["text"] == "2 / 5  ■◧□□□"


# -------------------------------------------------------------------- 编辑

def _edit_form(monkeypatch, **fields):
    captured = {}

    def annotate(token, **kwargs):
        captured["token"] = token
        captured["fields"] = kwargs
        return True
    monkeypatch.setattr(store, "annotate_account", annotate)
    recorded = []
    monkeypatch.setattr(admin_pool.audit, "record",
                        lambda action, **kwargs: recorded.append((action, kwargs)) or True)
    return captured, recorded


def test_editing_updates_the_note_and_group_and_writes_audit(monkeypatch):
    """B3 步骤 6：行内「编辑」设置备注与分组；§5.5：写操作必写审计。"""
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    captured, recorded = _edit_form(monkeypatch)
    anon = anon_id(FAKE_TOKEN)
    monkeypatch.setattr(admin_pool.user_csrf, "verify", lambda request, token: None)

    response = call(admin_pool.routing_admin_pool_edit(
        make_request(method="POST", path=f"/admin/pool/accounts/{anon}/edit",
                     form={"note": "ba-remark-1", "group_name": "ba-group-1"}),
        anon))

    assert response.status_code == 303
    assert captured["token"] == FAKE_TOKEN
    assert captured["fields"] == {"note": "ba-remark-1", "group_name": "ba-group-1"}
    assert recorded and recorded[0][0] == "pool.account.edit"
    assert FAKE_TOKEN not in json.dumps(recorded[0][1]), "审计里不许出现凭据"


def test_an_edit_cannot_touch_the_credential_body(monkeypatch):
    """§4.2.5：凭据本体不可编辑；多给的键一律丢弃。"""
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    captured, _recorded = _edit_form(monkeypatch)
    anon = anon_id(FAKE_TOKEN)
    monkeypatch.setattr(admin_pool.user_csrf, "verify", lambda request, token: None)

    call(admin_pool.routing_admin_pool_edit(
        make_request(method="POST", path=f"/admin/pool/accounts/{anon}/edit",
                     form={"token": "eyJhbGciOiJINJECTED", "refresh_info": "rt_injected",
                           "note": "ok"}),
        anon))
    assert captured["fields"] == {"note": "ok"}
    assert "token" not in captured["fields"]
    assert "refresh_info" not in captured["fields"]


def test_an_edit_without_csrf_is_refused(monkeypatch):
    """§4.0：所有写操作要求 CSRF。校验用的是真实现（双提交 cookie）。"""
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    captured, _recorded = _edit_form(monkeypatch)
    anon = anon_id(FAKE_TOKEN)
    request = make_request(method="POST", path=f"/admin/pool/accounts/{anon}/edit")

    with pytest.raises(HTTPException) as excinfo:
        call(admin_pool.routing_admin_pool_edit(request, anon))
    assert excinfo.value.status_code == 403
    assert captured == {}, "CSRF 没过之前不许写库"


def test_editing_an_unknown_account_is_a_404(monkeypatch):
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    monkeypatch.setattr(admin_pool.user_csrf, "verify", lambda request, token: None)
    with pytest.raises(HTTPException) as excinfo:
        call(admin_pool.routing_admin_pool_edit(
            make_request(method="POST", path="/admin/pool/accounts/anon:ffffffffffff/edit"),
            "anon:ffffffffffff"))
    assert excinfo.value.status_code == 404


def test_the_edit_form_only_offers_metadata_fields(monkeypatch):
    """编辑表单里不许出现凭据输入框。"""
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    html = page_html(f"account={anon_id(FAKE_TOKEN)}")
    form = html.split('name="return_to"', 1)[1].split("</form>", 1)[0]
    for name in ("note", "group_name"):
        assert f'name="{name}"' in form, name
    for forbidden in ("token", "access_token", "refresh_token", "proxy_url", "cookie"):
        assert f'name="{forbidden}"' not in form, forbidden


# ---------------------------------------------------------------- 行内操作

def test_the_row_actions_use_the_anchored_noun_names(monkeypatch):
    """``BROWSER_ACCEPTANCE.md`` §1.6：行操作列用名词性可访问名。"""
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    html = page_html()
    actions = html.split('<td data-col="actions"', 1)[1].split("</td>", 1)[0]
    for label in ("测试", "刷新", "编辑", "删除"):
        assert f">{label}<" in actions, label
    assert "disabled" not in actions
    for action in ("test", "refresh", "delete"):
        assert f'data-action="{action}"' in actions


def test_the_edit_action_links_to_the_detail_panel(monkeypatch):
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    html = page_html()
    assert f'?account={anon_id(FAKE_TOKEN)}' in html


# ------------------------------------------------------------ 设计与工程约束

def test_the_pool_template_extends_the_shared_admin_layout():
    source = (TEMPLATES_DIR / POOL_HTML).read_text(encoding="utf-8")
    assert '{% extends "admin_base.html" %}' in source


def test_the_pool_styles_do_not_replace_the_admin_shell_styles():
    """``extra_css`` 覆盖父模板时必须 ``{{ super() }}``。

    这是一次真实缺陷：直接覆盖会把 ``admin_base`` 的整段运营外壳样式（左侧导航、
    隐藏用户导航、列表密度）一起丢掉，页面退化成「导航横在标题上方」的裸 HTML。
    """
    source = (TEMPLATES_DIR / POOL_HTML).read_text(encoding="utf-8")
    assert "{% block extra_css %}" in source
    head = source.split("{% block extra_css %}", 1)[1][:200]
    assert "{{ super() }}" in head


def test_the_rendered_page_keeps_the_admin_shell(monkeypatch):
    """外壳样式真的进了页面，且后台不混入消费者导航。"""
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    html = page_html()
    assert ".admin-shell {" in html, "运营外壳样式被覆盖掉了"
    assert '<nav class="admin-nav"' in html, "管理导航没有渲染"
    assert '<nav class="nav"' not in html, "后台不应渲染消费者导航"
    assert ".pool-table" in html, "页面自己的样式没进去"


def test_the_pool_template_carries_no_cdn_no_gradient_and_no_character_icons():
    """§2.2 硬约束：关键路径零外网依赖、无渐变、无字符图标、无彩色变量。"""
    source = (TEMPLATES_DIR / POOL_HTML).read_text(encoding="utf-8")
    assert "cdn.tailwindcss.com" not in source
    assert "tailwindcss" not in source.lower()
    assert "chart.js" not in source.lower()
    assert "gradient" not in source.lower()
    assert "http://" not in source and "https://" not in source
    for char_icon in "⌂▣⇅⇄◎¥☷":
        assert char_icon not in source, char_icon
    assert "--brand" not in source and "--panel" not in source
    for radius in re.findall(r"border-radius:\s*([^;]+);", source):
        value = radius.strip().lower()
        if value.endswith("px"):
            assert 0 <= float(value.removesuffix("px")) <= 10, radius


def test_the_page_and_the_dto_render_the_same_cells(monkeypatch):
    """首屏与自动刷新共用同一份行结构：单元格的键与顺序只能有一处定义。

    两边各写一套渲染逻辑是这类页面最常见的漂移源 —— 页面上有的一列，刷新之后
    消失；或者刷新把某个单元格填成空。所以 DTO 的 ``cells`` 必须与模板渲染的
    ``td`` 逐一对应，顺序也一致（JS 用同一份 cells 重建整行）。
    """
    instal(monkeypatch, [account_row(FAKE_TOKEN, note="n-1", group="g-1")])
    row = data_of()["rows"][0]
    assert [cell["key"] for cell in row["cells"]] == [key for key, _, _ in admin_pool.COLUMNS]

    html = page_html()
    for cell in row["cells"]:
        assert f'data-col="{cell["key"]}"' in html, cell["key"]
    account_cell = html.split('<td data-col="account"', 1)[1].split("</td>", 1)[0]
    assert row["anon_id"] in account_cell


def test_the_actions_column_is_not_client_rendered_from_scratch(monkeypatch):
    """行内按钮也走同一份结构（``buttons``），否则刷新后按钮会消失。"""
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    cells = {cell["key"]: cell for cell in data_of()["rows"][0]["cells"]}
    buttons = cells["actions"]["buttons"]
    assert [button["label"] for button in buttons] == ["测试", "刷新", "编辑", "删除"]
    assert [button["disabled"] for button in buttons] == [False, False, False, False]
    assert [button.get("action") for button in buttons if not button["href"]] == ["test", "refresh", "delete"]


def test_the_pool_page_uses_the_shared_nav_and_inline_svg(monkeypatch):
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    html = page_html()
    assert html.count('class="admin-nav"') == 1
    assert html.count('aria-label="管理导航"') == 1
    assert "<svg" in html
    assert "<img" not in html


def test_the_pool_page_is_served_uncached(monkeypatch):
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    response = call(admin_pool.routing_admin_pool_page(
        make_request(path="/admin/pool", cookies=f"admin_auth={ADMIN_PASSWORD}")))
    assert response.status_code == 200
    assert response.headers.get("cache-control") == "no-store"


def test_the_data_endpoint_revalidates_instead_of_caching(monkeypatch):
    instal(monkeypatch, [account_row(FAKE_TOKEN)])
    response = data_response()
    assert response.headers.get("cache-control") == "no-cache"


def test_the_pool_page_never_renders_the_admin_password(real_admin_gate, clean_admin_state,
                                                        monkeypatch):
    """页面不得回显管理员口令（口令就是 cookie 值）。"""
    monkeypatch.setattr(admin, "admin_password", ADMIN_PASSWORD)
    monkeypatch.setattr(admin, "admin_ip_whitelist", [])
    monkeypatch.setattr(admin, "admin_ip_whitelist_bypass_file", "")
    html = page_html(cookies=f"admin_auth={ADMIN_PASSWORD}")
    assert ADMIN_PASSWORD not in html


def test_the_status_column_uses_shape_and_text(monkeypatch):
    """§2.3：状态语义用「形状 + 文案」承载，不用色相。"""
    instal(monkeypatch, [account_row(FAKE_TOKEN)],
           circuits={FAKE_TOKEN: {"state": "OPEN", "backoff_level": 1,
                                  "next_available": time.time() + 522,
                                  "last_error_kind": "rate_limit"}})
    html = page_html()
    assert "⊗" in html
    cell = html.split('<td data-col="circuit"', 1)[1].split("</td>", 1)[0]
    assert "OPEN" in cell and "⊗" in cell


def test_the_backoff_column_renders_mmss(monkeypatch):
    """D2：退避剩余列显示 ``mm:ss``，不是空白也不是秒数。"""
    instal(monkeypatch, [account_row(FAKE_TOKEN)],
           circuits={FAKE_TOKEN: {"state": "OPEN", "backoff_level": 1,
                                  "next_available": time.time() + 522,
                                  "last_error_kind": "rate_limit"}})
    cell = next(cell for cell in data_of()["rows"][0]["cells"] if cell["key"] == "backoff")
    assert re.fullmatch(r"\d{2}:\d{2}", cell["text"]), cell["text"]
    assert admin_pool.fmt_mmss(0) == "—"
    assert admin_pool.fmt_mmss(None) == "—"


def test_the_last_check_column_is_a_relative_time(monkeypatch):
    now = time.time()
    instal(monkeypatch, [account_row(FAKE_TOKEN, last_check=int(now - 720)),
                         account_row(FAKE_TOKEN_2, last_check=0)])
    rows = {row["anon_id"]: row for row in data_of()["rows"]}
    checked = next(cell for cell in rows[anon_id(FAKE_TOKEN)]["cells"]
                   if cell["key"] == "last_check")
    never = next(cell for cell in rows[anon_id(FAKE_TOKEN_2)]["cells"]
                 if cell["key"] == "last_check")
    assert "分钟前" in checked["text"]
    assert never["text"] == "未验证"


def test_the_page_reports_when_it_is_rendered_from_the_real_gate(real_admin_gate,
                                                                 clean_admin_state,
                                                                 monkeypatch):
    """一次完整渲染（真闸门 + 真 cookie）也要能出页面 —— 渲染路径本身不能崩。"""
    monkeypatch.setattr(admin, "admin_password", ADMIN_PASSWORD)
    monkeypatch.setattr(admin, "admin_ip_whitelist", [])
    monkeypatch.setattr(admin, "admin_ip_whitelist_bypass_file", "")
    instal(monkeypatch, [account_row(FAKE_TOKEN, group="g-a", plan="plus")])
    html = page_html(cookies=f"admin_auth={ADMIN_PASSWORD}")
    assert "号池管理" in html
    assert anon_id(FAKE_TOKEN) in html


def test_seat_distribution_distinguishes_holding_and_vacancy():
    row = {"seats_capacity": 4, "seats_used": 2,
           "seats": [{"seat_state": "active"}, {"seat_state": "holding"}]}
    cell = next(cell for cell in admin_pool.row_cells(row, now=0) if cell["key"] == "seats")
    assert "■◧□□" in cell["text"]
    assert "保留中" in cell["title"]
