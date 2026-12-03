"""W6-G · 代理管理：测速 / 分配 / 迁移 / 凭据。

规格来源（断言由设计文档派生，不复述实现细节）：
  * ``docs/INTERFACE_DESIGN.md`` §4.3.4 测速：批量排队、进度、可取消、可重测、
    刷新不丢；失败显示 ``timeout``，不能显示 0 或空白
  * §4.3.5 分配（手动 / 自动 / 按规则）+ 双向可查 + 迁移先预览 + 迁移记录表
    + 最短停留时间内不得二次迁移
  * §4.3.6 凭据批量替换且绑定关系零改动；替换后复测给出通过 / 失败计数
  * §4.3.7 凭据默认打码；读操作不回显明文
  * §5.5 审计；§5.6 长任务落服务端；§5.8 读操作匿名化
  * §6.2 ``POST /admin/api/nodes/test``、``GET /admin/tasks/{id}``、
    ``POST /admin/tasks/{id}/cancel``、``POST /admin/api/nodes/credentials``、
    ``GET /admin/api/nodes/migrations``
  * ``docs/BROWSER_ACCEPTANCE.md`` B10 / B11
  * ``docs/ALGORITHM_PROXY.md`` 最短停留 ``node_migrate_dwell_s``

隔离：探针一律注入，不开套接字；不读真实 ``data/``（conftest 已 chdir）。
不改 ``tests/test_admin_nodes.py``。
"""

from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from pathlib import Path

import pytest
from fastapi import HTTPException
from jinja2 import FileSystemLoader
from starlette.requests import Request

from app import templates
from gateway import admin, admin_nodes
from utils import audit, configs, globals as app_globals, store, user_csrf
from utils import node_probe
from utils import proxy_probe
from utils import routing
from utils.antiban.concurrency import anon_id

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = PROJECT_ROOT / "templates"
ADMIN_TEMPLATE = TEMPLATES_DIR / "admin_nodes.html"
ADMIN_PASSWORD = "test-admin-password"

REAL_REQUIRE_ADMIN_AUTH = admin.require_admin_auth
REAL_CSRF_VERIFY = user_csrf.verify

FAKE_USER = "ba-user"
FAKE_PASS = "w6g-secret-pass"
FAKE_HOST = "10.0.0.9"
FAKE_PORT = 1080
FAKE_URL = f"socks5://{FAKE_USER}:{FAKE_PASS}@{FAKE_HOST}:{FAKE_PORT}"

TOKEN_A = "tok-w6g-aaa"
TOKEN_B = "tok-w6g-bbb"
TOKEN_C = "tok-w6g-ccc"


# --------------------------------------------------------------------------- 夹具


@pytest.fixture(autouse=True)
def template_loader(monkeypatch):
    monkeypatch.setattr(templates.env, "loader", FileSystemLoader(str(TEMPLATES_DIR)))


@pytest.fixture(autouse=True)
def authorized(monkeypatch):
    monkeypatch.setattr(admin, "require_admin_auth", lambda request: None)


@pytest.fixture(autouse=True)
def csrf_passes(monkeypatch):
    monkeypatch.setattr(user_csrf, "verify", lambda request, token: None)


@pytest.fixture(autouse=True)
def clean_node_state():
    import gateway.admin_nodes as mod

    proxy_probe._nodes.clear()
    node_probe._measurements.clear()
    mod._previews.clear()
    mod._idempotency.clear()
    if hasattr(mod, "_tasks"):
        mod._tasks.clear()
    app_globals.routing_config = {
        "proxies": [], "groups": [], "bindings": {}, "account_meta": {}, "updated_at": None,
    }
    store.set_meta(admin_nodes.META_KEY, "{}")
    try:
        from utils import node_migrations
        store.set_meta(node_migrations.META_KEY, "[]")
    except Exception:
        pass
    yield
    proxy_probe._nodes.clear()
    node_probe._measurements.clear()
    mod._previews.clear()
    mod._idempotency.clear()
    if hasattr(mod, "_tasks"):
        mod._tasks.clear()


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
    response = call(admin_nodes.page(make_request(
        path=path, query=query, cookies=f"admin_auth={ADMIN_PASSWORD}")))
    return response.body.decode("utf-8")


def payload_of(response):
    return json.loads(response.body)


def seed_proxy(url=FAKE_URL, name=None, **extra):
    entry = {"id": f"proxy-{len(app_globals.routing_config['proxies']) + 1}",
             "name": name or url.split("@")[-1] if "@" in url else url,
             "proxy_url": url}
    entry.update(extra)
    app_globals.routing_config["proxies"].append(entry)
    return entry


def seed_binding(proxy_url, token):
    app_globals.routing_config["bindings"][token] = {
        "group": "Group A", "proxy_name": "n", "proxy_url": proxy_url,
        "updated_at": "2026-09-15T00:00:00Z", "note": "",
    }


def rows_of():
    return call(admin_nodes.collect_nodes({}, {}))


def node_id_of(url) -> str:
    for row in rows_of()["rows"]:
        parsed, _ = admin_nodes.parse_proxy_line(url, admin_nodes.DEFAULT_SCHEME)
        if row["id"] == admin_nodes.stable_id_of(parsed, url):
            return row["id"]
    raise AssertionError(f"no row for {url}")


def instant_probe(ok=True):
    async def probe(proxy_url):
        return ok
    return probe


def wait_task(task_id, timeout=4.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = payload_of(call(admin_nodes.get_task(make_request(), task_id=task_id)))
        if last.get("status") in ("done", "cancelled", "failed"):
            return last
        time.sleep(0.02)
    raise AssertionError(f"task {task_id} did not settle: {last}")


def start_batch(node_ids, **kw):
    ids = node_ids if isinstance(node_ids, str) else ",".join(node_ids)
    return payload_of(call(admin_nodes.batch_test_nodes(
        make_request(method="POST", path="/admin/api/nodes/test"),
        node_ids=ids, csrf_token="t", **kw)))


def secrets_in(blob) -> list:
    text = blob if isinstance(blob, str) else json.dumps(blob, ensure_ascii=False)
    hits = []
    for secret in (FAKE_PASS, "w6g-secret-pass", TOKEN_A, TOKEN_B, TOKEN_C):
        if secret and secret in text:
            hits.append(secret)
    return hits


# =========================================================================== 路由 / 鉴权 / CSRF


def test_batch_test_assign_migrate_and_credentials_routes_are_mounted():
    """§6.2 的测速 / 任务 / 迁移 / 凭据路径要挂在路由表里。"""
    from app import app
    paths = {getattr(route, "path", "") for route in app.routes}
    assert "/admin/api/nodes/test" in paths
    assert "/admin/tasks/{task_id}" in paths
    assert "/admin/tasks/{task_id}/cancel" in paths
    assert "/admin/api/nodes/migrations" in paths
    assert "/admin/api/nodes/credentials" in paths
    assert "/admin/api/nodes/assign" in paths
    assert "/admin/api/nodes/migrate" in paths


@pytest.mark.parametrize("handler,kwargs,method", [
    (lambda req, **kw: admin_nodes.batch_test_nodes(req, **kw),
     {"node_ids": "px-x"}, "POST"),
    (lambda req, **kw: admin_nodes.get_task(req, **kw),
     {"task_id": "tk-missing"}, "GET"),
    (lambda req, **kw: admin_nodes.list_migrations_api(req, **kw),
     {}, "GET"),
])
def test_ops_reads_and_writes_are_behind_the_admin_boundary(
        handler, kwargs, method, monkeypatch):
    monkeypatch.setattr(admin, "require_admin_auth", REAL_REQUIRE_ADMIN_AUTH)
    with pytest.raises(HTTPException) as exc:
        call(handler(make_request(method=method), **kwargs))
    assert exc.value.status_code == 401


def test_batch_test_without_csrf_is_refused(monkeypatch):
    monkeypatch.setattr(user_csrf, "verify", REAL_CSRF_VERIFY)
    seed_proxy()
    row = rows_of()["rows"][0]
    with pytest.raises(user_csrf.CsrfError):
        call(admin_nodes.batch_test_nodes(
            make_request(method="POST"), node_ids=row["id"], csrf_token=""))


def test_migrate_without_csrf_is_refused(monkeypatch):
    monkeypatch.setattr(user_csrf, "verify", REAL_CSRF_VERIFY)
    with pytest.raises(user_csrf.CsrfError):
        call(admin_nodes.migrate_nodes(
            make_request(method="POST"), phase="preview",
            from_id="px-a", to_id="px-b", csrf_token=""))


def test_credentials_without_csrf_is_refused(monkeypatch):
    monkeypatch.setattr(user_csrf, "verify", REAL_CSRF_VERIFY)
    with pytest.raises(user_csrf.CsrfError):
        call(admin_nodes.replace_credentials(
            make_request(method="POST"), node_ids="px-a",
            password="n", csrf_token=""))


# =========================================================================== B10 批量测速


def test_batch_test_returns_a_task_id_and_survives_a_second_get(monkeypatch):
    """§5.6 / B10：长任务落服务端，刷新（第二次 GET）不丢。"""
    urls = [f"socks5://{FAKE_USER}:{FAKE_PASS}@10.0.0.{i}:1080" for i in range(1, 4)]
    for url in urls:
        seed_proxy(url=url)
    ids = [node_id_of(url) for url in urls]

    started = threading.Event()
    release = threading.Event()

    async def slow_probe(proxy_url):
        started.set()
        release.wait(timeout=3)
        return True

    monkeypatch.setattr(node_probe, "probe_node", slow_probe)
    body = start_batch(ids)
    assert body["ok"] is True
    task_id = body["task_id"]
    assert task_id

    assert started.wait(timeout=2), "worker never started"
    first = payload_of(call(admin_nodes.get_task(make_request(), task_id=task_id)))
    second = payload_of(call(admin_nodes.get_task(make_request(), task_id=task_id)))
    assert first["task_id"] == second["task_id"] == task_id
    assert first["status"] in ("queued", "running")
    assert second["status"] in ("queued", "running")
    assert first["total"] == 3
    release.set()
    done = wait_task(task_id)
    assert done["status"] == "done"
    assert done["done"] == 3


def test_batch_test_can_be_cancelled(monkeypatch):
    """B10：点取消 → 任务状态变为已取消。"""
    urls = [f"socks5://{FAKE_USER}:{FAKE_PASS}@10.0.1.{i}:1080" for i in range(1, 6)]
    for url in urls:
        seed_proxy(url=url)
    ids = [node_id_of(url) for url in urls]

    started = threading.Event()
    release = threading.Event()
    calls = {"n": 0}

    async def slow_probe(proxy_url):
        calls["n"] += 1
        started.set()
        release.wait(timeout=3)
        return True

    monkeypatch.setattr(node_probe, "probe_node", slow_probe)
    monkeypatch.setattr(admin_nodes, "BATCH_TEST_CONCURRENCY", 1)
    body = start_batch(ids)
    assert started.wait(timeout=2)
    cancelled = payload_of(call(admin_nodes.cancel_task(
        make_request(method="POST"), task_id=body["task_id"], csrf_token="t")))
    assert cancelled["status"] == "cancelled"
    release.set()
    settled = wait_task(body["task_id"])
    assert settled["status"] == "cancelled"
    assert settled["done"] < 5


def test_batch_test_failure_shows_timeout_not_zero(monkeypatch):
    """§4.3.4 / B10：失败项显示 timeout，不是 0 / 空白。"""
    seed_proxy()
    row = rows_of()["rows"][0]
    monkeypatch.setattr(node_probe, "probe_node", instant_probe(ok=False))
    body = start_batch([row["id"]])
    done = wait_task(body["task_id"])
    assert done["status"] == "done"
    assert done["results"], done
    item = done["results"][0]
    assert item["latency_display"] == "timeout"
    assert item["latency_state"] == "timeout"
    assert item["latency_display"] not in ("0", "0 ms", "")


def test_a_finished_node_can_be_retested(monkeypatch):
    """B10：可重测。单条测速保持原入口，完成后再测一次仍执行。"""
    seed_proxy()
    row = rows_of()["rows"][0]
    seen = []

    async def probe(proxy_url):
        seen.append(proxy_url)
        return True

    monkeypatch.setattr(node_probe, "probe_node", probe)
    call(admin_nodes.test_node(make_request(method="POST"),
                               node_id=row["id"], csrf_token="t"))
    call(admin_nodes.test_node(make_request(method="POST"),
                               node_id=row["id"], csrf_token="t"))
    assert seen == [FAKE_URL, FAKE_URL]


def test_batch_and_task_json_never_echo_credentials(monkeypatch):
    seed_proxy()
    row = rows_of()["rows"][0]
    monkeypatch.setattr(node_probe, "probe_node", instant_probe(ok=False))
    body = start_batch([row["id"]])
    done = wait_task(body["task_id"])
    assert secrets_in(body) == []
    assert secrets_in(done) == []


def test_the_page_surfaces_timed_probe_evidence():
    """B10 软断言：定时测速的设置项或最近一次自动检测时间可见。"""
    seed_proxy()
    html = page_html()
    assert "定时" in html or "自动检测" in html or str(configs.node_probe_interval_s) in html


# =========================================================================== 分配 / 绑定


def test_manual_assign_persists_routing_and_probe_registry():
    """§4.3.5 手动指定：routing 绑定与 proxy_probe.bind_account 一起写。"""
    other = "socks5://ba-user:w6g-secret-pass@10.0.0.8:1080"
    seed_proxy(url=FAKE_URL, name="src")
    seed_proxy(url=other, name="dst")
    src_id = node_id_of(FAKE_URL)
    dst_id = node_id_of(other)
    seed_binding(FAKE_URL, TOKEN_A)
    proxy_probe.bind_account(FAKE_URL, anon_id(TOKEN_A))

    body = payload_of(call(admin_nodes.assign_node(
        make_request(method="POST"), account=anon_id(TOKEN_A),
        mode="manual", node_id=dst_id, csrf_token="t")))
    assert body["ok"] is True
    assert body["node_id"] == dst_id
    assert routing.get_routing_config()["bindings"][TOKEN_A]["proxy_url"] == other
    assert anon_id(TOKEN_A) in proxy_probe.node_accounts(other)
    assert anon_id(TOKEN_A) not in proxy_probe.node_accounts(FAKE_URL)
    assert src_id != dst_id


def test_auto_assign_picks_the_healthy_node_with_fewest_accounts():
    """自动分配走 select_assignable：账号数升序，只选 healthy。"""
    a = "socks5://ba-user:w6g-secret-pass@10.0.2.1:1080"
    b = "socks5://ba-user:w6g-secret-pass@10.0.2.2:1080"
    seed_proxy(url=a, name="busy")
    seed_proxy(url=b, name="idle")
    proxy_probe.bind_account(a, "anon:already1")
    proxy_probe.bind_account(a, "anon:already2")
    seed_binding(a, TOKEN_A)

    body = payload_of(call(admin_nodes.assign_node(
        make_request(method="POST"), account=anon_id(TOKEN_A),
        mode="auto", csrf_token="t")))
    assert body["ok"] is True
    assert body["node_id"] == node_id_of(b)
    assert routing.get_routing_config()["bindings"][TOKEN_A]["proxy_url"] == b


def test_rule_assign_min_latency_picks_the_fastest_healthy_node(monkeypatch):
    fast = "socks5://ba-user:w6g-secret-pass@10.0.3.1:1080"
    slow = "socks5://ba-user:w6g-secret-pass@10.0.3.2:1080"
    seed_proxy(url=fast, name="fast")
    seed_proxy(url=slow, name="slow")
    seed_binding(slow, TOKEN_A)

    async def probe(proxy_url):
        await asyncio.sleep(0.05 if proxy_url == slow else 0)
        return True

    monkeypatch.setattr(node_probe, "probe_node", probe)
    for url in (fast, slow):
        call(admin_nodes.test_node(make_request(method="POST"),
                                   node_id=node_id_of(url), csrf_token="t"))

    body = payload_of(call(admin_nodes.assign_node(
        make_request(method="POST"), account=anon_id(TOKEN_A),
        mode="rule", rule="min_latency", csrf_token="t")))
    assert body["node_id"] == node_id_of(fast)


def test_node_bindings_list_uses_anon_id_never_raw_tokens():
    """§4.3.5 反向可查：详情列出绑定账号，跳转用 anon_id。"""
    seed_proxy()
    seed_binding(FAKE_URL, TOKEN_A)
    seed_binding(FAKE_URL, TOKEN_B)
    row = rows_of()["rows"][0]
    body = payload_of(call(admin_nodes.node_bindings(
        make_request(), node_id=row["id"])))
    assert body["bound_account_count"] == 2
    anons = {item["anon_id"] for item in body["accounts"]}
    assert anons == {anon_id(TOKEN_A), anon_id(TOKEN_B)}
    for item in body["accounts"]:
        assert TOKEN_A not in item["href"]
        assert TOKEN_B not in json.dumps(item)
        assert item["anon_id"] in item["href"]
        assert "account=" in item["href"]
    assert secrets_in(body) == []


def test_the_page_binding_list_never_renders_raw_tokens():
    seed_proxy()
    seed_binding(FAKE_URL, TOKEN_A)
    html = page_html()
    assert anon_id(TOKEN_A) in html
    assert TOKEN_A not in html
    assert FAKE_PASS not in html


# =========================================================================== B11 迁移


def test_migrate_preview_numbers_match_bound_account_count():
    """B11：预览「将解绑 N、目标将承载 K」，N 与绑定数一致。"""
    src = "socks5://ba-user:w6g-secret-pass@10.0.4.1:1080"
    dst = "socks5://ba-user:w6g-secret-pass@10.0.4.2:1080"
    seed_proxy(url=src, name="from")
    seed_proxy(url=dst, name="to")
    seed_binding(src, TOKEN_A)
    seed_binding(src, TOKEN_B)
    seed_binding(dst, TOKEN_C)
    from_id = node_id_of(src)
    to_id = node_id_of(dst)
    assert rows_of()["rows"][0]["id"] in (from_id, to_id)
    src_row = next(r for r in rows_of()["rows"] if r["id"] == from_id)
    dst_row = next(r for r in rows_of()["rows"] if r["id"] == to_id)
    assert src_row["bound_account_count"] == 2
    assert dst_row["bound_account_count"] == 1

    body = payload_of(call(admin_nodes.migrate_nodes(
        make_request(method="POST"), phase="preview",
        from_id=from_id, to_id=to_id, csrf_token="t")))
    assert body["phase"] == "preview"
    assert body["unbind_count"] == 2
    assert body["unbind_count"] == src_row["bound_account_count"]
    assert body["target_will_carry"] == 3
    assert {item["anon_id"] for item in body["accounts"]} == {
        anon_id(TOKEN_A), anon_id(TOKEN_B)}
    assert secrets_in(body) == []
    # 预览不写
    assert routing.get_routing_config()["bindings"][TOKEN_A]["proxy_url"] == src


def test_migrate_commit_moves_bindings_and_writes_a_log():
    src = "socks5://ba-user:w6g-secret-pass@10.0.5.1:1080"
    dst = "socks5://ba-user:w6g-secret-pass@10.0.5.2:1080"
    seed_proxy(url=src, name="from")
    seed_proxy(url=dst, name="to")
    seed_binding(src, TOKEN_A)
    seed_binding(src, TOKEN_B)
    proxy_probe.bind_account(src, anon_id(TOKEN_A))
    proxy_probe.bind_account(src, anon_id(TOKEN_B))
    from_id, to_id = node_id_of(src), node_id_of(dst)

    body = payload_of(call(admin_nodes.migrate_nodes(
        make_request(method="POST"), phase="commit",
        from_id=from_id, to_id=to_id, reason="节点维护", csrf_token="t")))
    assert body["ok"] is True
    assert body["moved"] == 2
    bindings = routing.get_routing_config()["bindings"]
    assert bindings[TOKEN_A]["proxy_url"] == dst
    assert bindings[TOKEN_B]["proxy_url"] == dst
    assert anon_id(TOKEN_A) in proxy_probe.node_accounts(dst)

    listed = payload_of(call(admin_nodes.list_migrations_api(make_request(), limit=50)))
    assert listed["rows"], listed
    event = listed["rows"][0]
    assert event["from_id"] == from_id
    assert event["to_id"] == to_id
    assert event["reason"] == "节点维护"
    assert set(event["accounts"]) == {anon_id(TOKEN_A), anon_id(TOKEN_B)}
    assert event["actor"]
    assert event["at"]
    assert TOKEN_A not in json.dumps(listed)
    assert FAKE_PASS not in json.dumps(listed)


def test_a_second_migrate_inside_dwell_is_refused(monkeypatch):
    """B11 / ALGORITHM_PROXY §6：最短停留时间内不得二次迁移。"""
    monkeypatch.setattr(configs, "node_migrate_dwell_s", 300)
    src = "socks5://ba-user:w6g-secret-pass@10.0.6.1:1080"
    dst = "socks5://ba-user:w6g-secret-pass@10.0.6.2:1080"
    back = "socks5://ba-user:w6g-secret-pass@10.0.6.3:1080"
    seed_proxy(url=src, name="from")
    seed_proxy(url=dst, name="to")
    seed_proxy(url=back, name="back")
    seed_binding(src, TOKEN_A)
    from_id, to_id, back_id = node_id_of(src), node_id_of(dst), node_id_of(back)

    call(admin_nodes.migrate_nodes(
        make_request(method="POST"), phase="commit",
        from_id=from_id, to_id=to_id, reason="第一次", csrf_token="t"))
    with pytest.raises(HTTPException) as exc:
        call(admin_nodes.migrate_nodes(
            make_request(method="POST"), phase="commit",
            from_id=to_id, to_id=back_id, reason="立刻再迁", csrf_token="t"))
    assert exc.value.status_code in (409, 400)
    assert "停留" in str(exc.value.detail) or "dwell" in str(exc.value.detail).lower()
    assert routing.get_routing_config()["bindings"][TOKEN_A]["proxy_url"] == dst


def test_migration_log_is_time_descending_and_survives_reload():
    src = "socks5://ba-user:w6g-secret-pass@10.0.7.1:1080"
    dst = "socks5://ba-user:w6g-secret-pass@10.0.7.2:1080"
    seed_proxy(url=src, name="from")
    seed_proxy(url=dst, name="to")
    seed_binding(src, TOKEN_A)
    from_id, to_id = node_id_of(src), node_id_of(dst)
    call(admin_nodes.migrate_nodes(
        make_request(method="POST"), phase="commit",
        from_id=from_id, to_id=to_id, reason="一", csrf_token="t"))
    time.sleep(0.02)
    # dwell would block a real second move; write a second log row via the store helper
    from utils import node_migrations
    node_migrations.append_migration({
        "at": time.time() + 1,
        "actor": "operator",
        "accounts": [anon_id(TOKEN_A)],
        "from_id": to_id,
        "to_id": from_id,
        "reason": "二",
    })
    listed = payload_of(call(admin_nodes.list_migrations_api(make_request(), limit=50)))
    reasons = [row["reason"] for row in listed["rows"]]
    assert reasons[0] == "二"
    assert "一" in reasons
    again = payload_of(call(admin_nodes.list_migrations_api(make_request(), limit=50)))
    assert [row["reason"] for row in again["rows"]] == reasons


def test_the_page_has_a_migration_log_section():
    """B11：记录表存在，列含谁 / 何时 / 哪些账号 / 从哪到哪 / 原因。"""
    html = page_html()
    assert "迁移记录" in html
    for label in ("谁", "何时", "哪些账号", "原因"):
        assert label in html
    assert "从" in html and "到" in html


# =========================================================================== 凭据替换


def test_credential_replace_keeps_stable_id_and_binding_count(monkeypatch):
    """§4.3.6：换密码不改 stable_id，绑定关系零改动；复测给出通过/失败计数。"""
    seed_proxy()
    seed_binding(FAKE_URL, TOKEN_A)
    seed_binding(FAKE_URL, TOKEN_B)
    row = rows_of()["rows"][0]
    old_id = row["id"]
    old_count = row["bound_account_count"]
    assert old_count == 2
    monkeypatch.setattr(node_probe, "probe_node", instant_probe(ok=True))

    body = payload_of(call(admin_nodes.replace_credentials(
        make_request(method="POST"), node_ids=old_id,
        password="new-pass-w6g", csrf_token="t")))
    assert body["ok"] is True
    assert body["passed"] + body["failed"] == 1
    assert body["passed"] == 1
    fresh = next(r for r in rows_of()["rows"] if r["id"] == old_id)
    assert fresh["id"] == old_id
    assert fresh["bound_account_count"] == old_count
    new_url = routing.get_routing_config()["proxies"][0]["proxy_url"]
    assert new_url.endswith(f"@{FAKE_HOST}:{FAKE_PORT}")
    assert "new-pass-w6g" in new_url
    assert FAKE_PASS not in new_url
    assert routing.get_routing_config()["bindings"][TOKEN_A]["proxy_url"] == new_url
    assert "new-pass-w6g" not in json.dumps(body)
    assert FAKE_PASS not in json.dumps(body)
    assert FAKE_PASS not in page_html()


def test_credential_replace_refuses_a_username_change():
    """stable_id_of 含 username：改用户名会换 id，必须拒绝。"""
    seed_proxy()
    row = rows_of()["rows"][0]
    with pytest.raises(HTTPException) as exc:
        call(admin_nodes.replace_credentials(
            make_request(method="POST"), node_ids=row["id"],
            username="other-user", password="x", csrf_token="t"))
    assert exc.value.status_code == 400
    assert "用户名" in str(exc.value.detail)
    assert routing.get_routing_config()["proxies"][0]["proxy_url"] == FAKE_URL


def test_delete_still_refuses_when_bound():
    """W6-F 删除有绑定则拒绝，本轮不得打破。"""
    seed_proxy()
    seed_binding(FAKE_URL, TOKEN_A)
    row = rows_of()["rows"][0]
    with pytest.raises(HTTPException) as exc:
        call(admin_nodes.delete_node(make_request(method="POST"), node_id=row["id"],
                                     reason="清理", confirm=row["id"], csrf_token="t"))
    assert exc.value.status_code == 409


# =========================================================================== 页面 / 脱敏


def test_the_page_has_batch_test_assign_migrate_and_credential_controls():
    html = page_html()
    assert "批量测速" in html
    assert "取消" in html
    assert "分配" in html
    assert "迁移" in html
    assert "凭据" in html
    text = ADMIN_TEMPLATE.read_text(encoding="utf-8")
    assert "测试" in text and "编辑" in text and "禁用" in text and "删除" in text


def test_the_page_and_ops_json_never_leak_proxy_passwords(monkeypatch):
    seed_proxy()
    seed_binding(FAKE_URL, TOKEN_A)
    monkeypatch.setattr(node_probe, "probe_node", instant_probe(ok=False))
    html = page_html()
    assert FAKE_PASS not in html
    assert TOKEN_A not in html
    body = start_batch([rows_of()["rows"][0]["id"]])
    done = wait_task(body["task_id"])
    listed = payload_of(call(admin_nodes.list_migrations_api(make_request())))
    blob = html + json.dumps(body) + json.dumps(done) + json.dumps(listed)
    assert FAKE_PASS not in blob
    assert "w6g-secret-pass" not in blob


def _abort_meta_write(key):
    with store._connect() as conn:
        conn.execute("CREATE TRIGGER fail_node_meta BEFORE INSERT ON meta WHEN NEW.key='" + key + "' BEGIN SELECT RAISE(ABORT, 'synthetic node failure'); END")


def test_import_meta_failure_rolls_back_proxy_table_and_runtime(db):
    import copy
    seed_proxy()
    routing.save_routing_config(app_globals.routing_config)
    before = copy.deepcopy(app_globals.routing_config)
    saved = store.list_proxies()
    items, *_ = admin_nodes._parse_batch('socks5://user:pass@10.1.2.3:1080', 'socks5', before['proxies'], {}, max_lines=100, limit_label='test')
    _abort_meta_write(admin_nodes.META_KEY)
    with pytest.raises(HTTPException) as error:
        admin_nodes._commit_items(items, 'paste', 'test-preview')
    assert error.value.status_code == 503
    assert store.list_proxies() == saved
    assert app_globals.routing_config == before


def test_credentials_validate_all_ids_before_mutating_any_node(db, monkeypatch):
    import copy
    monkeypatch.setattr(node_probe, 'probe_node', instant_probe(ok=True))
    seed_proxy()
    routing.save_routing_config(app_globals.routing_config)
    before = copy.deepcopy(app_globals.routing_config)
    saved = store.list_proxies()
    with pytest.raises(HTTPException):
        call(admin_nodes.replace_credentials(make_request('POST'),
            node_ids=node_id_of(FAKE_URL) + ',missing-node', password='changed', csrf_token='t'))
    assert app_globals.routing_config == before
    assert store.list_proxies() == saved


def test_credentials_account_write_failure_rolls_back_all_proxies_and_runtime(db, monkeypatch):
    import copy
    monkeypatch.setattr(node_probe, 'probe_node', instant_probe(ok=True))
    seed_proxy()
    seed_binding(FAKE_URL, TOKEN_A)
    store.upsert_account(TOKEN_A, proxy_url=FAKE_URL)
    routing.save_routing_config(app_globals.routing_config)
    before = copy.deepcopy(app_globals.routing_config)
    saved = store.list_proxies()
    with store._connect() as conn:
        conn.execute("CREATE TRIGGER fail_node_binding BEFORE UPDATE ON accounts BEGIN SELECT RAISE(ABORT, 'synthetic binding failure'); END")
    with pytest.raises(HTTPException) as error:
        call(admin_nodes.replace_credentials(make_request('POST'),
            node_ids=node_id_of(FAKE_URL), password='changed', csrf_token='t'))
    assert error.value.status_code == 503
    assert app_globals.routing_config == before
    assert store.list_proxies() == saved
    assert store.get_account(TOKEN_A)['proxy_url'] == FAKE_URL


def test_migration_log_failure_rolls_back_bindings_fingerprints_and_registry(db):
    import copy
    from utils import node_migrations
    dst = 'socks5://user:pass@10.2.3.4:1080'
    seed_proxy()
    seed_proxy(dst, name='target')
    seed_binding(FAKE_URL, TOKEN_A)
    store.upsert_account(TOKEN_A, proxy_url=FAKE_URL)
    routing.save_routing_config(app_globals.routing_config)
    proxy_probe.bind_account(FAKE_URL, anon_id(TOKEN_A))
    before = copy.deepcopy(app_globals.routing_config)
    fp_before = copy.deepcopy(app_globals.fp_map)
    _abort_meta_write(node_migrations.META_KEY)
    with pytest.raises(HTTPException) as error:
        call(admin_nodes.migrate_nodes(make_request('POST'), phase='commit',
            from_id=node_id_of(FAKE_URL), to_id=node_id_of(dst), reason='test', csrf_token='t'))
    assert error.value.status_code == 503
    assert app_globals.routing_config == before
    assert app_globals.fp_map == fp_before
    assert store.get_account(TOKEN_A)['proxy_url'] == FAKE_URL
    assert anon_id(TOKEN_A) in proxy_probe.node_accounts(FAKE_URL)
    assert anon_id(TOKEN_A) not in proxy_probe.node_accounts(dst)
    assert node_migrations.list_migrations() == []


def test_successful_migration_persists_binding_fingerprint_and_dwell_together(db, monkeypatch):
    from utils import node_migrations
    dst = 'socks5://user:pass@10.3.4.5:1080'
    seed_proxy()
    seed_proxy(dst, name='target')
    seed_binding(FAKE_URL, TOKEN_A)
    store.upsert_account(TOKEN_A, proxy_url=FAKE_URL, fingerprint=json.dumps({'user-agent': 'kept'}))
    monkeypatch.setattr(configs, 'node_migrate_dwell_s', 300)
    src_id, dst_id = node_id_of(FAKE_URL), node_id_of(dst)
    response = call(admin_nodes.migrate_nodes(make_request('POST'), phase='commit',
        from_id=src_id, to_id=dst_id, reason='test', csrf_token='t'))
    assert response.status_code == 200
    reloaded = store.load_all()
    assert reloaded['routing_config']['bindings'][TOKEN_A]['proxy_url'] == dst
    assert reloaded['fp_map'][TOKEN_A]['proxy_url'] == dst
    assert reloaded['fp_map'][TOKEN_A]['user-agent'] == 'kept'
    assert node_migrations.dwell_blocked([anon_id(TOKEN_A)], 300) == [anon_id(TOKEN_A)]
    with pytest.raises(HTTPException) as error:
        call(admin_nodes.migrate_nodes(make_request('POST'), phase='commit',
            from_id=dst_id, to_id=src_id, reason='test', csrf_token='t'))
    assert error.value.status_code == 409
    assert store.get_account(TOKEN_A)['proxy_url'] == dst


def test_corrupt_migration_history_refuses_move_instead_of_bypassing_dwell(db):
    from utils import node_migrations
    dst = 'socks5://user:pass@10.4.5.6:1080'
    seed_proxy()
    seed_proxy(dst, name='target')
    seed_binding(FAKE_URL, TOKEN_A)
    store.upsert_account(TOKEN_A, proxy_url=FAKE_URL)
    store.set_meta(node_migrations.META_KEY, '{corrupt')
    with pytest.raises(HTTPException) as error:
        call(admin_nodes.migrate_nodes(make_request('POST'), phase='commit',
            from_id=node_id_of(FAKE_URL), to_id=node_id_of(dst), reason='test', csrf_token='t'))
    assert error.value.status_code == 503
    assert store.get_account(TOKEN_A)['proxy_url'] == FAKE_URL
    assert store.get_meta(node_migrations.META_KEY) == '{corrupt'
    assert routing.get_routing_config()['bindings'][TOKEN_A]['proxy_url'] == FAKE_URL
