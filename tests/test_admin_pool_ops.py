"""W6-C/D/E · 号池导入 / 导出 / 批量 / 测试刷新。

规格来源（断言由设计文档派生，不复述实现细节）：
  * INTERFACE_DESIGN.md §4.2.3-4.2.6、§5.1-5.8、§6.2
  * BROWSER_ACCEPTANCE.md B4-B7

隔离：不发网络请求；探针与刷新一律注入；不读真实 data/。
不改 tests/test_admin_pool.py。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import time
from pathlib import Path
from urllib.parse import urlencode

import pytest
from test_memory_fixture_support import prepared_memory_off
from fastapi import HTTPException
from jinja2 import FileSystemLoader
from starlette.datastructures import UploadFile
from starlette.requests import Request

from app import app, templates
from gateway import admin, admin_pool
from utils import audit, store, user_csrf
from utils import globals as app_globals
from utils.antiban.concurrency import anon_id

PROJECT_ROOT = Path(__file__).resolve().parent.parent
TEMPLATES_DIR = PROJECT_ROOT / "templates"
ADMIN_PASSWORD = "test-admin-password"

REAL_REQUIRE_ADMIN_AUTH = admin.require_admin_auth
REAL_CSRF_VERIFY = user_csrf.verify

FAKE_SESS = "sess-w6c-session-token-0001"
FAKE_RT = "rt_" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8S9t0U1v2W3x4Y5z6a7B8C9"
FAKE_EMAIL_A = "ba-a@example.test"
FAKE_EMAIL_B = "ba-b@example.test"


@pytest.fixture(autouse=True)
def template_loader(monkeypatch):
    monkeypatch.setattr(templates.env, "loader", FileSystemLoader(str(TEMPLATES_DIR)))


@pytest.fixture(autouse=True)
def authorized(monkeypatch):
    monkeypatch.setattr(admin, "require_admin_auth", lambda request: None)


@pytest.fixture
def real_admin_gate(monkeypatch):
    monkeypatch.setattr(admin, "require_admin_auth", REAL_REQUIRE_ADMIN_AUTH)


@pytest.fixture
def real_login_gate(monkeypatch):
    monkeypatch.setattr(admin, "admin_password", ADMIN_PASSWORD)
    monkeypatch.setattr(admin, "admin_ip_whitelist", [])
    monkeypatch.setattr(admin, "admin_ip_whitelist_bypass_file", "")
    admin.rate_limit_buckets.clear()
    yield
    admin.rate_limit_buckets.clear()


@pytest.fixture(autouse=True)
def csrf_passes(monkeypatch):
    monkeypatch.setattr(user_csrf, "verify", lambda request, token: None)


@pytest.fixture(autouse=True)
def clean_pool_ops_state():
    import gateway.admin_pool as mod

    app_globals.token_list[:] = []
    app_globals.error_token_list[:] = []
    for name in ("_previews", "_idempotency", "_tasks", "_refresh_locks"):
        bucket = getattr(mod, name, None)
        if bucket is not None:
            bucket.clear()
    store.set_meta(mod.TRASH_META_KEY, "[]")
    store.set_meta(mod.IDENTITY_META_KEY, "{}")
    yield
    app_globals.token_list[:] = []
    app_globals.error_token_list[:] = []
    for name in ("_previews", "_idempotency", "_tasks", "_refresh_locks"):
        bucket = getattr(mod, name, None)
        if bucket is not None:
            bucket.clear()


def b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def jwt(payload: dict) -> str:
    header = {"alg": "RS256", "typ": "JWT"}
    return ".".join([
        b64u(json.dumps(header, separators=(",", ":")).encode()),
        b64u(json.dumps(payload, separators=(",", ":")).encode()),
        b64u(b"acceptance-signature"),
    ])


def access_jwt(email, plan, account_id, user_id, exp=None):
    if exp is None:
        exp = int(time.time()) + 7200
    return jwt({
        "email": email,
        "plan_type": plan,
        "https://api.openai.com/auth": {
            "chatgpt_account_id": account_id,
            "chatgpt_user_id": user_id,
            "user_id": user_id,
            "chatgpt_plan_type": plan,
        },
        "https://api.openai.com/profile": {"email": email, "name": email.split("@")[0]},
        "exp": exp,
    })


def b4_sample():
    exp = int(time.time()) + 7200
    j1 = access_jwt(FAKE_EMAIL_A, "plus", "acc-ba-0001", "user-ba-0001", exp=exp)
    j2 = access_jwt(FAKE_EMAIL_B, "plus", "acc-ba-0001", "user-ba-0002", exp=exp)
    jsonl = '{"access_token": "sess-ba-jsonl-0003"}\n{"access_token": "sess-ba-jsonl-0004"}'
    lines = [
        "# 这是注释行，必须被跳过",
        "",
        j1,
        FAKE_SESS,
        FAKE_RT,
        json.dumps({"access_token": j2}, ensure_ascii=False),
        json.dumps([{"tokens": {"access_token": "sess-ba-nested-0002"}}]),
        jsonl,
        "  sess-ba-spaces-0005  ",
        "sess-ba-crlf-0006\r",
        j1,
        "这不是一个凭据 %%%",
    ]
    return "\n".join(lines) + "\n", j1, j2


def make_request(method="GET", *, path="/admin/pool", query="", cookies=None,
                 headers=None, body=b"", form=None):
    if form is not None:
        body = urlencode(form).encode("utf-8")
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


async def stream_text(response):
    return "".join([part.decode() if isinstance(part, bytes) else part async for part in response.body_iterator])


def payload_of(response):
    return json.loads(response.body)


def page_html(query=""):
    return call(admin_pool.routing_admin_pool_page(
        make_request(query=query, cookies=f"admin_auth={ADMIN_PASSWORD}"))).body.decode("utf-8")


def upload(name, text):
    data = text.encode("utf-8") if isinstance(text, str) else text
    return UploadFile(file=io.BytesIO(data), filename=name, size=len(data))


def import_preview(content="", file=None, **kw):
    return call(admin_pool.import_accounts(
        make_request(method="POST", path="/admin/api/pool/accounts/import"),
        phase="preview", content=content, file=file, csrf_token="t", **kw))


def import_commit(preview_id, idempotency_key="k1", **kw):
    return call(admin_pool.import_accounts(
        make_request(method="POST", path="/admin/api/pool/accounts/import"),
        phase="commit", preview_id=preview_id, idempotency_key=idempotency_key,
        csrf_token="t", **kw))


def seed_account(token, **fields):
    store.upsert_account(token, plan_type=fields.get("plan_type", "plus"),
                         status=fields.get("status", "healthy"),
                         group_name=fields.get("group_name", ""),
                         note=fields.get("note", ""),
                         nickname=fields.get("nickname", ""),
                         real_email=fields.get("real_email", ""),
                         token_type=fields.get("token_type", ""))
    if token not in app_globals.token_list:
        app_globals.token_list.append(token)
    return token


def seed_seat(token, seed="seed-w6d-active"):
    store.upsert_user(seed, current_account=token, plan_type="plus", status="active")
    return seed


def wait_task(task_id, timeout=2.0):
    deadline = time.time() + timeout
    body = {}
    while time.time() < deadline:
        body = payload_of(call(admin_pool.get_task(
            make_request(path=f"/admin/tasks/{task_id}"), task_id)))
        if body.get("status") in ("completed", "cancelled", "failed"):
            return body
        time.sleep(0.02)
    raise AssertionError("task %s did not settle: %s" % (task_id, body))


def test_pool_ops_routes_are_mounted_at_the_documented_paths():
    paths = {getattr(route, "path", "") for route in app.routes}
    required = {
        "/admin/api/pool/accounts/import",
        "/admin/api/pool/accounts/import/report",
        "/admin/api/pool/accounts/export",
        "/admin/api/pool/accounts/test",
        "/admin/api/pool/accounts/refresh",
        "/admin/tasks/{task_id}",
        "/admin/tasks/{task_id}/cancel",
    }
    missing = required - paths
    assert not missing, missing


def test_ops_reads_and_writes_are_behind_the_admin_boundary(real_admin_gate):
    with pytest.raises(HTTPException) as exc:
        call(admin_pool.import_accounts(
            make_request(method="POST", path="/admin/api/pool/accounts/import"),
            phase="preview", content="sess-x", csrf_token="t"))
    assert exc.value.status_code == 401


def test_a_write_without_the_csrf_token_is_refused(monkeypatch):
    monkeypatch.setattr(user_csrf, "verify", REAL_CSRF_VERIFY)
    with pytest.raises(HTTPException) as exc:
        call(admin_pool.import_accounts(
            make_request(method="POST", path="/admin/api/pool/accounts/import"),
            phase="preview", content="sess-x", csrf_token=""))
    assert exc.value.status_code == 403


def test_the_page_still_redirects_anonymous_visitors_to_login(real_login_gate):
    response = call(admin_pool.routing_admin_pool_page(make_request(path="/admin/pool")))
    assert response.status_code == 302
    assert "/admin/login" in response.headers["location"]


def test_the_page_offers_three_import_entries():
    html = page_html()
    assert "粘贴文本" in html
    assert "上传文件" in html or "上传" in html
    assert "采集器" in html


def test_preview_does_not_write_anything(db):
    sample, _, _ = b4_sample()
    before = len(store.list_accounts())
    payload_of(import_preview(content=sample))
    assert len(store.list_accounts()) == before
    assert app_globals.token_list == []


def test_b4_sample_parses_into_the_four_kind_buckets(db):
    sample, _, _ = b4_sample()
    body = payload_of(import_preview(content=sample))
    buckets = body["buckets"]
    assert set(buckets) >= {"SessionToken", "RefreshToken", "AccessToken", "无法识别"}
    assert buckets["无法识别"] >= 1
    assert buckets["SessionToken"] >= 1
    assert buckets["RefreshToken"] >= 1
    assert buckets["AccessToken"] >= 1


def test_import_results_are_per_item_not_a_single_verdict(db):
    sample, _, _ = b4_sample()
    body = payload_of(import_preview(content=sample))
    assert body["counts"]["total"] == 11
    assert len(body["items"]) == 11
    for item in body["items"]:
        assert {"index", "name", "action", "message"} <= set(item)
        assert item["action"] in ("created", "updated", "skipped", "failed")


def test_the_four_count_buckets_are_always_present(db):
    sample, _, _ = b4_sample()
    body = payload_of(import_preview(content=sample))
    assert set(body["counts"]) >= {"created", "skipped", "failed", "updated", "total"}


def test_blank_and_comment_lines_are_skipped_without_counting_as_failures(db):
    body = payload_of(import_preview(content="# comment\n\nsess-ok-0001\n"))
    assert body["counts"]["failed"] == 0
    assert body["counts"]["created"] == 1
    assert body["counts"]["total"] == 1


def test_crlf_and_surrounding_spaces_are_tolerated(db):
    body = payload_of(import_preview(content="  sess-spaces-0005  \r\nsess-crlf-0006\r\n"))
    assert body["counts"]["created"] == 2
    assert body["counts"]["failed"] == 0


def test_json_object_array_jsonl_and_nested_arrays_are_flattened(db):
    text = "\n".join([
        json.dumps({"access_token": "sess-json-obj"}),
        json.dumps([{"tokens": {"access_token": "sess-nested"}}]),
        '{"access_token": "sess-jsonl-a"}\n{"access_token": "sess-jsonl-b"}',
    ])
    body = payload_of(import_preview(content=text))
    payload_of(import_commit(body["preview_id"], idempotency_key="flat"))
    stored = {row["token"] for row in store.list_accounts()}
    assert "sess-json-obj" in stored
    assert "sess-nested" in stored
    assert "sess-jsonl-a" in stored
    assert "sess-jsonl-b" in stored


def test_concatenated_json_objects_are_accepted(db):
    text = '{"access_token": "sess-stream-a"}{"access_token": "sess-stream-b"}'
    body = payload_of(import_preview(content=text))
    payload_of(import_commit(body["preview_id"], idempotency_key="stream"))
    stored = {row["token"] for row in store.list_accounts()}
    assert "sess-stream-a" in stored and "sess-stream-b" in stored


def test_jwt_enrichment_fills_email_plan_and_account_id(db):
    token = access_jwt("plus-user@example.test", "plus", "acc-enrich", "user-enrich")
    body = payload_of(import_preview(content=token))
    assert body["items"][0]["action"] == "created"
    payload_of(import_commit(body["preview_id"], idempotency_key="jwt"))
    row = store.get_account(token)
    assert row["plan_type"] == "plus"
    assert row["real_email"] == "plus-user@example.test"


def test_expired_jwt_is_a_warning_not_a_format_failure(db):
    token = access_jwt("old@example.test", "plus", "acc-old", "user-old",
                       exp=int(time.time()) - 3600)
    body = payload_of(import_preview(content=token))
    assert body["counts"]["failed"] == 0
    assert body["items"][0]["action"] == "created"
    assert body["warnings"]


def test_clock_skew_of_120_seconds_is_tolerated(db):
    token = access_jwt("skew@example.test", "plus", "acc-skew", "user-skew",
                       exp=int(time.time()) - 60)
    body = payload_of(import_preview(content=token))
    assert body["counts"]["failed"] == 0
    assert body["items"][0]["action"] == "created"


def test_non_jwt_tokens_only_warn_they_cannot_be_validated(db):
    body = payload_of(import_preview(content=FAKE_SESS))
    assert body["counts"]["failed"] == 0
    joined = " ".join(body["warnings"])
    assert "无法校验" in joined


def test_duplicate_access_token_is_skipped_not_created_twice(db):
    sample, j1, _ = b4_sample()
    body = payload_of(import_preview(content=sample))
    skipped = [item for item in body["items"] if item["action"] == "skipped"]
    assert len(skipped) >= 1
    payload_of(import_commit(body["preview_id"], idempotency_key="dup"))
    tokens = [row["token"] for row in store.list_accounts()]
    assert tokens.count(j1) == 1


def test_account_key_conflict_guard_keeps_two_workspace_members_apart(db):
    sample, j1, j2 = b4_sample()
    body = payload_of(import_preview(content=sample))
    payload_of(import_commit(body["preview_id"], idempotency_key="guard"))
    stored = {row["token"] for row in store.list_accounts()}
    assert j1 in stored and j2 in stored


def test_hitting_an_existing_account_updates_in_place(db):
    token = "sess-existing-update"
    seed_account(token, note="old", group_name="g-old")
    text = json.dumps({"access_token": token, "note": "new-note"})
    body = payload_of(import_preview(content=text))
    assert body["counts"]["updated"] >= 1
    assert body["counts"]["created"] == 0
    payload_of(import_commit(body["preview_id"], idempotency_key="upd"))
    assert store.get_account(token)["note"] == "new-note"
    assert len(store.list_accounts()) == 1


def test_email_dedupe_only_applies_when_account_and_user_are_empty(db):
    a = access_jwt("same@example.test", "plus", "", "", exp=int(time.time()) + 7200)
    b = access_jwt("same@example.test", "pro", "", "", exp=int(time.time()) + 7200)
    first = payload_of(import_preview(content=a))
    payload_of(import_commit(first["preview_id"], idempotency_key="email-1"))
    second = payload_of(import_preview(content=b))
    assert second["counts"]["created"] == 0
    assert second["counts"]["updated"] == 1


def test_commit_writes_previewed_rows_into_store_and_token_list(db):
    sample, _, _ = b4_sample()
    body = payload_of(import_preview(content=sample))
    result = payload_of(import_commit(body["preview_id"], idempotency_key="write"))
    assert result["phase"] == "commit"
    counts = result["counts"]
    assert counts["created"] + counts["updated"] + counts["skipped"] + counts["failed"] == 11
    assert counts["created"] == 9
    assert counts["skipped"] == 1
    assert counts["failed"] == 1
    assert len(store.list_accounts()) == 9
    assert len(app_globals.token_list) == 9


def test_the_failure_report_download_carries_line_number_raw_text_and_reason(db):
    sample, _, _ = b4_sample()
    body = payload_of(import_preview(content=sample))
    response = call(admin_pool.import_report(
        make_request(path="/admin/api/pool/accounts/import/report"),
        preview_id=body["preview_id"]))
    text = response.body.decode("utf-8")
    assert "行号" in text
    assert "原因" in text
    assert "这不是一个凭据" in text
    assert "attachment" in response.headers["content-disposition"]


def test_the_failure_report_masks_credentials(db):
    token = access_jwt("mask@example.test", "plus", "acc-mask", "user-mask")
    body = payload_of(import_preview(content=token + "\n这不是一个凭据 %%%\n"))
    response = call(admin_pool.import_report(
        make_request(), preview_id=body["preview_id"]))
    text = response.body.decode("utf-8")
    assert token not in text
    assert "eyJ" not in text


def test_pasting_more_than_the_limit_is_refused_with_both_numbers(db):
    content = "\n".join("sess-overflow-%04d" % i for i in range(5001))
    with pytest.raises(HTTPException) as exc:
        import_preview(content=content)
    assert exc.value.status_code == 400
    assert "5001" in exc.value.detail and "5000" in exc.value.detail
    assert store.list_accounts() == []


def test_an_oversized_file_is_refused(db):
    blob = ("sess-big\n" * ((4 * 1024 * 1024) // 8 + 200))
    with pytest.raises(HTTPException) as exc:
        import_preview(content="", file=upload("pool.txt", blob))
    assert exc.value.status_code == 413
    assert "4 MiB" in exc.value.detail or "4194304" in exc.value.detail


def test_an_excel_upload_is_explicitly_refused_with_the_reason(db):
    with pytest.raises(HTTPException) as exc:
        import_preview(content="", file=upload("pool.xlsx", "PK binary"))
    assert exc.value.status_code == 400
    assert "Excel" in exc.value.detail or "xlsx" in exc.value.detail
    assert "openpyxl" in exc.value.detail


def test_commit_without_an_idempotency_key_is_refused(db):
    body = payload_of(import_preview(content="sess-idem-1"))
    with pytest.raises(HTTPException) as exc:
        import_commit(body["preview_id"], idempotency_key="")
    assert exc.value.status_code == 400
    assert "幂等" in exc.value.detail


def test_the_same_idempotency_key_only_takes_effect_once(db):
    preview = payload_of(import_preview(content="sess-idem-once"))
    first = payload_of(import_commit(preview["preview_id"], idempotency_key="same-key"))
    assert first["counts"]["created"] == 1
    second = payload_of(import_commit(preview["preview_id"], idempotency_key="same-key"))
    assert second["idempotent_replay"] is True
    assert second["counts"]["created"] == 1
    assert len(store.list_accounts()) == 1


def test_reusing_a_key_with_a_different_body_is_a_conflict(db):
    preview = payload_of(import_preview(content="sess-idem-a"))
    import_commit(preview["preview_id"], idempotency_key="k")
    other = payload_of(import_preview(content="sess-idem-b"))
    with pytest.raises(HTTPException) as exc:
        import_commit(other["preview_id"], idempotency_key="k")
    assert exc.value.status_code == 409


def test_the_page_mentions_draft_protection_copy():
    html = page_html()
    assert "密钥不会写入 URL 或日志" in html
    assert "sessionStorage" in html
    assert "15" in html


def test_the_import_is_audited_without_credentials(db):
    preview = payload_of(import_preview(content=FAKE_SESS))
    payload_of(import_commit(preview["preview_id"], idempotency_key="aud"))
    events = audit.recent(20)
    assert any(e["action"].startswith("pool.") for e in events)
    dumped = json.dumps(events, ensure_ascii=False)
    assert FAKE_SESS not in dumped


def test_json_field_name_variants_are_accepted(db):
    variants = [
        json.dumps({"tokens": {"access_token": "sess-var-a"}}),
        json.dumps({"accessToken": "sess-var-b"}),
        json.dumps({"token": "sess-var-c"}),
    ]
    body = payload_of(import_preview(content="\n".join(variants)))
    payload_of(import_commit(body["preview_id"], idempotency_key="var"))
    stored = {row["token"] for row in store.list_accounts()}
    assert {"sess-var-a", "sess-var-b", "sess-var-c"} <= stored


def test_the_page_offers_three_export_tiers_and_two_formats():
    html = page_html()
    assert "全量含凭据" in html
    assert "全量脱敏" in html
    assert "当前筛选" in html
    assert "csv" in html.lower()
    assert "json" in html.lower()


def test_the_masked_export_never_contains_raw_credentials(db):
    seed_account(access_jwt("ex@example.test", "plus", "acc-ex", "user-ex"))
    seed_account(FAKE_SESS)
    seed_account(FAKE_RT)
    response = call(admin_pool.export_accounts(
        make_request(path="/admin/api/pool/accounts/export", query="mode=masked&fmt=json")))
    text = response.body.decode("utf-8")
    assert "eyJ" not in text
    assert "sess-" not in text
    assert "rt_" not in text
    assert FAKE_SESS not in text
    assert FAKE_RT not in text


def test_the_filtered_export_follows_the_current_filters(db):
    seed_account("sess-plus-one", plan_type="plus")
    seed_account("sess-pro-one", plan_type="pro")
    response = call(admin_pool.export_accounts(
        make_request(path="/admin/api/pool/accounts/export",
                     query="mode=filtered&fmt=json&plan=plus")))
    body = json.loads(response.body)
    rows = body.get("accounts") or body.get("rows") or []
    plans = {row.get("plan") or row.get("plan_type") for row in rows}
    assert plans <= {"plus"}
    assert len(rows) == 1


def test_exporting_credentials_requires_a_fresh_identity_check(real_login_gate, db):
    seed_account(FAKE_SESS)
    with pytest.raises(HTTPException) as exc:
        call(admin_pool.export_credentials(
            make_request(method="POST", cookies=f"admin_auth={ADMIN_PASSWORD}"),
            password="wrong-password", count="1", fmt="json", csrf_token="t"))
    assert exc.value.status_code == 403


def test_exporting_credentials_also_needs_the_typed_confirmation(real_login_gate, db):
    seed_account(FAKE_SESS)
    with pytest.raises(HTTPException) as exc:
        call(admin_pool.export_credentials(
            make_request(method="POST", cookies=f"admin_auth={ADMIN_PASSWORD}"),
            password=ADMIN_PASSWORD, count="99", fmt="json", csrf_token="t"))
    assert exc.value.status_code == 400
    assert "确认" in exc.value.detail or "条" in exc.value.detail


def test_a_confirmed_credentials_export_contains_the_real_token(real_login_gate, db):
    seed_account(FAKE_SESS)
    response = call(admin_pool.export_credentials(
        make_request(method="POST", cookies=f"admin_auth={ADMIN_PASSWORD}"),
        password=ADMIN_PASSWORD, count="1", fmt="json", csrf_token="t"))
    text = response.body.decode("utf-8")
    assert FAKE_SESS in text


def test_the_credentials_export_page_carries_the_risk_copy_and_proxy_checkbox():
    html = page_html()
    assert "导出的数据包含账号敏感信息，请妥善保存" in html
    assert "代理配置" in html


def test_a_credentials_export_is_audited(real_login_gate, db):
    seed_account(FAKE_SESS)
    call(admin_pool.export_credentials(
        make_request(method="POST", cookies=f"admin_auth={ADMIN_PASSWORD}"),
        password=ADMIN_PASSWORD, count="1", fmt="json", csrf_token="t"))
    events = audit.recent(20)
    assert any("export" in e["action"] for e in events)
    detail = next(e["detail"] for e in events if e["action"] == "pool.export")
    assert detail["count"] == "1"
    assert detail["status"] == "all"
    assert detail["outcome"] == "without_proxy"
    dumped = json.dumps(events, ensure_ascii=False)
    assert FAKE_SESS not in dumped


def test_the_page_has_batch_delete_group_and_refresh_controls():
    html = page_html()
    assert "批量删除" in html
    assert "改分组" in html
    assert "刷新" in html


def test_batch_delete_requires_typed_confirmation(db):
    a = seed_account("sess-del-a")
    b = seed_account("sess-del-b")
    with pytest.raises(HTTPException) as exc:
        call(admin_pool.batch_accounts(
            make_request(method="POST"),
            action="delete", ids="%s,%s" % (anon_id(a), anon_id(b)),
            confirm="", reason="cleanup", csrf_token="t"))
    assert exc.value.status_code == 400
    assert store.get_account(a) is not None


def test_deleting_an_account_with_active_seats_is_refused(db):
    token = seed_account("sess-seated")
    seed_seat(token)
    with pytest.raises(HTTPException) as exc:
        call(admin_pool.delete_account(
            make_request(method="POST"),
            anon_id=anon_id(token), reason="cleanup", confirm="1", csrf_token="t"))
    assert exc.value.status_code in (400, 409)
    assert "席位" in exc.value.detail
    assert store.get_account(token) is not None


def test_soft_delete_lands_in_the_trash_for_seven_days(db):
    token = seed_account("sess-trash")
    call(admin_pool.delete_account(
        make_request(method="POST"),
        anon_id=anon_id(token), reason="cleanup", confirm="1", csrf_token="t"))
    assert store.get_account(token) is None
    html = page_html(query="view=trash")
    assert "回收站" in html
    assert "7" in html
    trash = json.loads(store.get_meta(admin_pool.TRASH_META_KEY) or "[]")
    assert any((entry.get("token") == token or entry.get("anon_id") == anon_id(token))
               for entry in trash)


def test_trash_restore_preserves_account_identity_and_generation(db):
    token = seed_account('sess-restore-stable')
    before = store.get_account_snapshot(token=token)
    admin_pool._soft_delete_one(token, reason='synthetic roundtrip')
    call(admin_pool.restore_trash(make_request('POST'), anon_id=anon_id(token), csrf_token='t'))
    after = store.get_account_snapshot(token=token)
    assert after['account_id'] == before['account_id']
    assert after['credential_version'] == before['credential_version']


def test_batch_delete_returns_a_task_id_and_survives_a_second_get(db):
    tokens = [seed_account("sess-batch-%d" % i) for i in range(3)]
    ids = ",".join(anon_id(t) for t in tokens)
    body = payload_of(call(admin_pool.batch_accounts(
        make_request(method="POST"),
        action="delete", ids=ids, confirm="3", reason="cleanup", csrf_token="t")))
    assert body.get("task_id")
    first = payload_of(call(admin_pool.get_task(make_request(), body["task_id"])))
    second = payload_of(call(admin_pool.get_task(make_request(), body["task_id"])))
    assert first["task_id"] == second["task_id"] == body["task_id"]
    settled = wait_task(body["task_id"])
    assert settled["status"] in ("completed", "cancelled")
    assert all(store.get_account(t) is None for t in tokens)


def test_a_running_batch_task_can_be_cancelled(db, monkeypatch):
    tokens = [seed_account("sess-cancel-%d" % i) for i in range(4)]
    original = admin_pool._soft_delete_one

    def slow_delete(token, **kwargs):
        time.sleep(0.05)
        return original(token, **kwargs)

    monkeypatch.setattr(admin_pool, "_soft_delete_one", slow_delete)
    body = payload_of(call(admin_pool.batch_accounts(
        make_request(method="POST"),
        action="delete", ids=",".join(anon_id(t) for t in tokens),
        confirm="4", reason="cleanup", csrf_token="t")))
    cancel = payload_of(call(admin_pool.cancel_task(
        make_request(method="POST"), body["task_id"], csrf_token="t")))
    assert cancel.get("status") == "cancelled" or cancel.get("ok") is True
    settled = wait_task(body["task_id"])
    assert settled["status"] == "cancelled"


def test_batch_accepts_filters_instead_of_only_id_lists(db):
    seed_account("sess-plus-filter", plan_type="plus")
    seed_account("sess-pro-filter", plan_type="pro")
    body = payload_of(call(admin_pool.batch_accounts(
        make_request(method="POST"),
        action="group", filters=json.dumps({"plan": "plus"}),
        group_name="g-plus", csrf_token="t")))
    wait_task(body["task_id"])
    plus = store.get_account("sess-plus-filter")
    pro = store.get_account("sess-pro-filter")
    assert plus["group_name"] == "g-plus"
    assert (pro.get("group_name") or "") != "g-plus"


def test_row_actions_are_enabled_for_test_refresh_and_delete(db):
    seed_account(FAKE_SESS)
    html = page_html()
    actions = html.split('<td data-col="actions"', 1)[1].split("</td>", 1)[0]
    for label in ("测试", "刷新", "删除"):
        assert ">%s<" % label in actions
    assert 'data-action="test"' in actions or "data-action='test'" in actions


def test_single_test_streams_sse_events(db, monkeypatch):
    token = seed_account(FAKE_SESS)

    async def fake_probe(tok, **kwargs):
        return "passed", "ok"

    monkeypatch.setattr(admin_pool, "_probe_account", fake_probe)
    response = call(admin_pool.test_account(
        make_request(method="POST"), anon_id=anon_id(token), csrf_token="t"))
    body = call(stream_text(response))
    assert "event:" in body or "text/event-stream" in (response.media_type or "")
    for name in ("test_start", "content", "status", "test_complete"):
        assert name in body
    assert "passed" in body


def test_timeout_is_inconclusive_not_failed():
    assert admin_pool.classify_test_reason("timeout") == "inconclusive"
    assert admin_pool.classify_test_reason("rate_limited") == "inconclusive"
    assert admin_pool.classify_test_reason("invalid_credential") == "failed"
    assert admin_pool.classify_test_reason("ok") == "passed"


def test_manual_test_bypasses_production_admission(db, monkeypatch):
    token = seed_account(FAKE_SESS)
    seen = {}

    async def fake_probe(tok, **kwargs):
        seen.update(kwargs)
        return "passed", "ok"

    monkeypatch.setattr(admin_pool, "_probe_account", fake_probe)
    response = call(admin_pool.test_account(
        make_request(method="POST"), anon_id=anon_id(token), csrf_token="t"))
    call(stream_text(response))
    assert seen.get("bypass_admission") is True


def test_restore_proof_uses_constant_time_compare():
    proof = admin_pool.make_restore_proof("anon:abc", cooldown=1, version=2, generation=3, target="t")
    good = admin_pool.verify_restore_proof(
        proof, "anon:abc", cooldown=1, version=2, generation=3, target="t")
    bad = admin_pool.verify_restore_proof(
        proof, "anon:abc", cooldown=1, version=9, generation=3, target="t")
    assert good is True
    assert bad is False
    source = Path(admin_pool.__file__).read_text(encoding="utf-8")
    assert "compare_digest" in source


def test_restore_refuses_a_stale_proof(db):
    token = seed_account(FAKE_SESS)
    with pytest.raises(HTTPException) as exc:
        call(admin_pool.restore_account(
            make_request(method="POST"),
            anon_id=anon_id(token), restore_proof="stale", csrf_token="t"))
    assert exc.value.status_code == 409
    assert "状态已变化" in exc.value.detail or "重新测试" in exc.value.detail


def test_batch_test_is_a_server_task_with_a_concurrency_cap(db, monkeypatch):
    tokens = [seed_account("sess-test-%d" % i) for i in range(3)]
    active = peak = 0

    async def fake_probe(tok, **kwargs):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        try:
            await asyncio.sleep(.03)
            return "passed", "ok"
        finally:
            active -= 1

    monkeypatch.setattr(admin_pool, "_probe_account", fake_probe)
    body = payload_of(call(admin_pool.batch_test(
        make_request(method="POST"),
        ids=",".join(anon_id(t) for t in tokens), csrf_token="t")))
    assert body.get("task_id")
    assert body.get("concurrency_limit") or body.get("max_concurrency")
    settled = wait_task(body["task_id"])
    assert settled["status"] == "completed"
    assert 1 < peak <= 8


def test_refresh_of_the_same_rt_is_serialized(db, monkeypatch):
    token = seed_account(FAKE_RT)
    order = []

    async def fake_refresh(tok, **kwargs):
        order.append("enter")
        await asyncio.sleep(0.05)
        order.append("leave")
        return {"ok": True, "updated": True}

    monkeypatch.setattr(admin_pool, "_refresh_one", fake_refresh)

    async def both():
        await asyncio.gather(
            admin_pool._refresh_serialized(token),
            admin_pool._refresh_serialized(token),
        )

    asyncio.run(both())
    assert order == ["enter", "leave", "enter", "leave"]


def test_test_output_never_echoes_upstream_text(db, monkeypatch):
    token = seed_account(FAKE_SESS)

    async def fake_probe(tok, **kwargs):
        return "failed", "invalid_credential"

    monkeypatch.setattr(admin_pool, "_probe_account", fake_probe)
    response = call(admin_pool.test_account(
        make_request(method="POST"), anon_id=anon_id(token), csrf_token="t"))
    text = call(stream_text(response))
    assert "invalid_grant" not in text
    assert FAKE_SESS not in text


def test_the_page_has_a_terminal_output_region_and_copy_button():
    html = page_html()
    assert "复制" in html
    assert "pool-test-out" in html or "test-out" in html






def test_json_array_expansion_cannot_bypass_the_record_limit(db):
    text = json.dumps([{"token": "sess-limit-%d" % i} for i in range(5001)])
    with pytest.raises(HTTPException) as exc:
        import_preview(content=text)
    assert exc.value.status_code == 400
    assert "5001" in exc.value.detail and "5000" in exc.value.detail
    assert store.list_accounts() == []


def test_nested_identity_does_not_erase_the_parent_credential(db):
    content = json.dumps({"token": "sess-nested-identity", "user": {"email": "a@example.test", "id": "user-a"},
                          "account": {"id": "workspace-a", "plan_type": "plus"}})
    preview = payload_of(import_preview(content=content))
    result = payload_of(import_commit(preview["preview_id"], "nested-identity"))
    assert result["counts"]["created"] == 1
    assert store.get_account("sess-nested-identity")["real_email"] == "a@example.test"


def test_json_then_invalid_text_is_not_silently_discarded(db):
    preview = payload_of(import_preview(content='{"token":"sess-json-valid"}\nnot a credential !'))
    assert preview["counts"]["created"] == 1
    assert preview["counts"]["failed"] == 1


def test_csv_upload_round_trips_quoted_note(db):
    preview = payload_of(import_preview(file=upload("pool.csv", 'token,note\nsess-csv-a,"a,b"\n')))
    import_commit(preview["preview_id"], "csv")
    assert store.get_account("sess-csv-a")["note"] == "a,b"


def test_invalid_utf8_and_excessive_json_depth_are_explicit_errors(db):
    with pytest.raises(HTTPException) as exc:
        import_preview(file=upload("pool.txt", b"\xff\xfe"))
    assert exc.value.status_code == 400
    with pytest.raises(HTTPException) as exc:
        import_preview(content="[" * 66 + '{"token":"sess-deep"}' + "]" * 66)
    assert exc.value.status_code == 400
    assert "64" in exc.value.detail


def test_soft_delete_and_trash_write_roll_back_together(db, monkeypatch):
    token = seed_account("sess-rollback")
    original = admin_pool._put_meta

    def fail(conn, key, value):
        original(conn, key, value)
        raise RuntimeError("simulated disk failure")

    monkeypatch.setattr(admin_pool, "_put_meta", fail)
    with pytest.raises(RuntimeError):
        admin_pool._soft_delete_one(token, reason="test")
    assert store.get_account(token) is not None
    assert token in app_globals.token_list
    assert json.loads(store.get_meta(admin_pool.TRASH_META_KEY) or "[]") == []


def test_holding_seats_prevent_delete(db):
    token = seed_account("sess-holding")
    store.upsert_user("holding-operator", current_account=token, status="holding", plan_type="plus")
    with pytest.raises(HTTPException) as exc:
        admin_pool._soft_delete_one(token)
    assert exc.value.status_code == 409
    assert store.get_account(token) is not None


def test_trash_expiry_removes_the_secret_and_cannot_restore(db, monkeypatch):
    token = seed_account("sess-expiring")
    admin_pool._soft_delete_one(token)
    real_time = time.time
    monkeypatch.setattr(admin_pool.time, "time", lambda: real_time() + 8 * 86400)
    body = payload_of(call(admin_pool.trash_accounts(make_request())))
    assert body["items"] == []
    assert token not in (store.get_meta(admin_pool.TRASH_META_KEY) or "")
    with pytest.raises(HTTPException) as exc:
        call(admin_pool.restore_trash(make_request("POST"), anon_id=anon_id(token), csrf_token="t"))
    assert exc.value.status_code == 410


def test_tasks_are_readable_after_memory_cache_is_cleared(db):
    token = seed_account("sess-persist-task")
    task = payload_of(call(admin_pool.batch_accounts(make_request("POST"), action="group", ids=anon_id(token),
                                                    group_name="persisted", csrf_token="t")))
    result = wait_task(task["task_id"])
    admin_pool._tasks.clear()
    restored = payload_of(call(admin_pool.get_task(make_request(), task["task_id"])))
    assert restored == result


def test_common_http_task_route_dispatches_pool_and_nodes(db):
    from gateway import admin_nodes
    import httpx
    token = seed_account("sess-http-task")
    task = payload_of(call(admin_pool.batch_accounts(make_request("POST"), action="group", ids=anon_id(token),
                                                    group_name="http", csrf_token="t")))
    wait_task(task["task_id"])
    node_id = "tk-http-dispatch"
    admin_nodes._tasks[node_id] = {"id": node_id, "status": "done", "done": 1, "total": 1,
                                  "results": [], "created_at": time.time()}

    async def check():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://testserver") as client:
            pool = await client.get("/admin/tasks/" + task["task_id"])
            node = await client.get("/admin/tasks/" + node_id)
            assert pool.status_code == node.status_code == 200
            assert pool.json()["task_id"] == task["task_id"]
            assert node.json()["task_id"] == node_id
            cancel = await client.post("/admin/tasks/" + task["task_id"] + "/cancel", data={"csrf_token": "t"})
            assert cancel.status_code == 200
    try:
        call(check())
        assert len([r for r in app.routes if getattr(r, "path", "") == "/admin/tasks/{task_id}"]) == 1
    finally:
        admin_nodes._tasks.pop(node_id, None)


def test_sse_delivers_start_before_probe_completion(db, monkeypatch):
    token = seed_account("sess-progressive")
    seen = []

    async def probe(tok, **kwargs):
        seen.append("probe")
        return "passed", "ok"

    monkeypatch.setattr(admin_pool, "_probe_account", probe)

    async def check():
        response = await admin_pool.test_account(make_request("POST"), anon_id=anon_id(token), csrf_token="t")
        stream = response.body_iterator
        first = await anext(stream)
        assert "test_start" in first and seen == []
        await anext(stream)
        assert seen == []
        result = await anext(stream)
        assert "passed" in result and seen == ["probe"]
        await stream.aclose()
    call(check())


def test_probe_success_does_not_reenable_disabled_account(db, monkeypatch):
    token = seed_account("sess-disabled-test", status="disabled")

    async def probe(tok, **kwargs):
        return "passed", "ok"

    monkeypatch.setattr(admin_pool, "_probe_account", probe)
    result = call(admin_pool._test_result(token))
    assert result["result"] == "passed"
    assert result["recovered"] is False
    assert store.get_account(token)["status"] == "disabled"


def test_state_changed_during_probe_refuses_recovery(db, monkeypatch):
    token = seed_account("sess-changed-test", status="unhealthy")

    async def probe(tok, **kwargs):
        store.set_account_status(tok, "disabled")
        return "passed", "ok"

    monkeypatch.setattr(admin_pool, "_probe_account", probe)
    result = call(admin_pool._test_result(token))
    assert result.get("state_changed")
    assert not result["recovered"]
    assert store.get_account(token)["status"] == "disabled"


def test_refresh_without_updated_token_backs_off(db, monkeypatch):
    token = seed_account("sess-no-update")
    calls = []

    async def refresh(tok):
        calls.append(tok)
        return {"ok": True, "updated": False}

    monkeypatch.setattr(admin_pool, "_refresh_one", refresh)
    call(admin_pool._refresh_serialized(token))
    response = call(admin_pool._refresh_serialized(token))
    assert calls == [token]
    assert response["reason"] == "backoff" and response["retry_after"] > 0


def test_scheduled_probe_only_checks_abnormal_accounts_and_never_overlaps_eight(db, monkeypatch):
    from utils import fleet_health
    healthy = seed_account("sess-scheduled-healthy")
    prepared_memory_off(healthy)
    store.apply_health_probe(healthy, "healthy", "healthy", int(time.time()))
    seed_account("sess-scheduled-disabled", status="disabled")
    tokens = [seed_account("sess-scheduled-%d" % i, status="unhealthy") for i in range(12)]
    seen = []
    active = peak = 0

    async def probe(tok, **kwargs):
        nonlocal active, peak
        seen.append(tok)
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(.01)
        active -= 1
        return "inconclusive", "timeout"

    monkeypatch.setattr(admin_pool, "_probe_account", probe)
    result = call(fleet_health.check_abnormal_accounts())
    assert set(seen) == set(tokens)
    assert 1 < peak <= 8
    assert result["inconclusive"] == 12 and result["recovered"] == 0
    assert all(store.get_account(t)["status"] == "unhealthy" for t in tokens)


def test_scheduled_probe_includes_stale_healthy_accounts(db, monkeypatch):
    from utils import fleet_health
    stale = seed_account("sess-scheduled-stale")
    checked_at = int(time.time()) - fleet_health.PERIODIC_HEALTH_CHECK_TTL_SECONDS - 1
    store.apply_health_probe(stale, "healthy", "healthy", checked_at)
    recent = seed_account("sess-scheduled-recent")
    prepared_memory_off(recent)
    store.apply_health_probe(recent, "healthy", "healthy", int(time.time()))
    seen = []

    async def result(token):
        seen.append(token)
        return {"result": "passed", "recovered": True}

    monkeypatch.setattr(admin_pool, "_test_result", result)
    summary = call(fleet_health.check_abnormal_accounts())
    assert seen == [stale]
    assert summary == {"total": 1, "passed": 1, "failed": 0, "inconclusive": 0, "recovered": 1}


def test_successful_manual_probe_persists_dimensions_without_shared_settings(db, monkeypatch):
    from utils import fleet_health
    token = seed_account("sess-manual-evidence", real_email="manual@example.test")
    store.upsert_account(token, refresh_info=json.dumps({"credential_set": {"session_token": token}}))
    dimensions = {"dimensions": {
        "credential": {"status": "ok", "reason": "ok"},
        "service": {"status": "ok", "reason": "ok"},
    }}
    memory_calls = []

    async def probe(_token, **kwargs):
        return "passed", "ok"

    async def maintain(_token):
        memory_calls.append(_token)
        return {"status": "ok", "reason": "ok"}

    monkeypatch.setattr(admin_pool, "_probe_account", probe)
    monkeypatch.setattr(fleet_health, "get_last_dimensions", lambda _token: dimensions)
    monkeypatch.setattr(fleet_health, "_maintain_memory_policy", maintain)
    result = call(admin_pool._test_result(token))
    assert result["result"] == "passed"
    assert memory_calls == []
    assert store.get_probe_dimensions(token)["dimensions"]["service"]["status"] == "ok"
    assert store.get_account(token)["last_health_check"] > 0


def test_import_rotation_preserves_seats_status_and_one_runtime_entry(db):
    old = access_jwt("rotate@example.test", "plus", "rotate-account", "rotate-user")
    new = access_jwt("rotate@example.test", "plus", "rotate-account", "rotate-user", exp=int(time.time()) + 8000)
    seed_account(old, status="disabled", note="keep")
    seed_seat(old, "rotation-seat")
    store.set_meta(admin_pool.TAGS_META_KEY, json.dumps({anon_id(old): ["rotated"]}))
    preview = payload_of(import_preview(content=new))
    assert preview["counts"]["updated"] == 1
    import_commit(preview["preview_id"], "rotation")
    assert store.get_account(old) is None
    assert store.get_account(new)["status"] == "disabled"
    assert store.get_account(new)["note"] == "keep"
    assert store.get_user("rotation-seat")["current_account"] == new
    assert app_globals.token_list == [new]
    assert admin_pool._tag_map() == {anon_id(new): ["rotated"]}


def test_two_versions_of_one_identity_in_same_batch_leave_one_row(db):
    first = access_jwt("versions@example.test", "plus", "versions-account", "versions-user")
    second = access_jwt("versions@example.test", "plus", "versions-account", "versions-user", exp=int(time.time()) + 8500)
    preview = payload_of(import_preview(content=first + "\n" + second))
    import_commit(preview["preview_id"], "two-versions")
    assert len(store.list_accounts()) == 1
    assert store.get_account(second) is not None
    assert app_globals.token_list == [second]


def test_failure_report_masks_opaque_legacy_refresh_tokens(db):
    secret = "A" * 45
    preview = payload_of(import_preview(content='{"token":"' + secret + '" BROKEN'))
    response = call(admin_pool.import_report(make_request(), preview_id=preview["preview_id"]))
    assert secret not in response.body.decode()


def test_restricted_account_recovery_keeps_the_existing_dwell(db, monkeypatch):
    token = seed_account("sess-recovery-dwell", status="unhealthy")
    from utils import fleet_health

    async def probe(tok, **kwargs):
        return "passed", "ok"

    monkeypatch.setattr(admin_pool, "_probe_account", probe)
    first = call(admin_pool._test_result(token))
    assert first["result"] == "passed" and first["recovered"] is False
    assert store.get_account(token)["status"] == "unhealthy"
    real_time = time.time
    monkeypatch.setattr(admin_pool.time, "time", lambda: real_time() + fleet_health._RECOVERY_DWELL_SECONDS + 1)
    second = call(admin_pool._test_result(token))
    assert second["recovered"] is True
    assert store.get_account(token)["status"] == "healthy"


def test_successful_manual_probe_clears_stale_challenge_gate(db, monkeypatch):
    """A probe that succeeds through a fresh exit must release the old exit gate."""
    from utils import configs, fleet_health
    from utils.antiban import protection

    monkeypatch.setattr(configs, "enable_antiban", True)
    token = seed_account("sess-challenge-recovery", status="healthy")
    protection.report(token, "chat", 403, "", {"cf-mitigated": "challenge"})
    assert protection.snapshot(token).get("manual_reason") == "cf_challenge"

    async def probe(_token, **kwargs):
        return "passed", "ok"

    monkeypatch.setattr(admin_pool, "_probe_account", probe)
    result = call(admin_pool._test_result(token))

    assert result["result"] == "passed"
    assert result["recovered"] is True
    assert protection.snapshot(token).get("manual_reason") is None
    assert fleet_health.resolve_account_status(token) == fleet_health.STATUS_HEALTHY

@pytest.mark.parametrize('service,expected', [('ok', 'passed'), ('unknown', 'inconclusive')])
def test_manual_probe_uses_credential_and_service_evidence_not_optional_quota(monkeypatch, service, expected):
    """Successful identity/service remain valid when the optional quota vector is absent."""
    from utils import fleet_health
    async def diagnose(token):
        return 'synthetic-access', None
    async def dimensions(*args):
        return 'healthy', 'ok'
    class Transport:
        def __init__(self, proxy):
            pass
        async def release(self):
            pass
    monkeypatch.setattr(fleet_health, '_diagnose', diagnose)
    monkeypatch.setattr(fleet_health, '_identity_of', lambda access: (None, {}))
    monkeypatch.setattr(fleet_health, '_ProbeTransport', Transport)
    monkeypatch.setattr(fleet_health, '_probe_dimensions', dimensions)
    monkeypatch.setattr(fleet_health, 'get_last_dimensions', lambda token: {'dimensions': {
        'credential': {'status': 'ok'}, 'service': {'status': service},
        'capabilities': {'status': 'unknown', 'reason': 'capability_unavailable'}}})
    result, reason = call(admin_pool._probe_account('synthetic'))
    assert result == expected


def test_tags_edit_filter_search_and_clear_are_independent_of_group(db):
    token = 'sess-tags-account'
    store.upsert_account(token, group_name='billing', status='healthy')
    aid = anon_id(token)
    response = call(admin_pool.routing_admin_pool_edit(
        make_request('POST', form={'tags': '供应商A, 重点, 供应商A', 'group_name': 'billing'}), aid))
    assert response.status_code == 303
    rows, sources = admin_pool.collect_rows()
    row = next(r for r in rows if r['anon_id'] == aid)
    assert row['tags'] == ['供应商A', '重点']
    assert row['group'] == 'billing'
    assert admin_pool.apply_filters([row], {'tag': '重点', 'group': 'billing'}) == [row]
    assert admin_pool.apply_search([row], '供应商a') == [row]
    assert '重点' in admin_pool._facets([row])['tags']
    assert admin_pool.public_row(row, time.time())['tags'] == row['tags']
    assert token not in store.get_meta(admin_pool.TAGS_META_KEY)
    call(admin_pool.routing_admin_pool_edit(make_request('POST', form={'tags': ''}), aid))
    assert store.get_account(token)['group_name'] == 'billing'
    assert admin_pool._tag_map() == {}


def test_detail_credential_update_rotates_in_place_and_preserves_bindings(db):
    """详情更新固定命中当前稳定账号，并让旧证据进入新的资格检测代次。"""
    old = "sess-w6c-credential-update-old"
    new = "sess-w6c-credential-update-new"
    store.upsert_account(old, plan_type="plus", status="unhealthy", real_email="owner@example.test",
                         refresh_info=json.dumps({"credential_set": {"session_token": old},
                                                  "maintenance": {"state": "reauth_required"}}))
    before = store.get_account(old)
    store.upsert_user("seed-credential-update", current_account=old, plan_type="plus", status="active")
    store.upsert_conversation("conv-credential-update", "seed-credential-update", old, "kept", "now", "now")

    result = admin_pool._rotate_account_credentials(anon_id(old), json.dumps({"session_token": new}))

    after = store.get_account(new)
    assert after is not None and store.get_account(old) is None
    assert after["account_id"] == before["account_id"]
    assert after["credential_version"] == before["credential_version"] + 1
    assert after["status"] == "unhealthy"
    assert json.loads(after["refresh_info"])["credential_set"]["session_token"] == new
    assert store.get_user("seed-credential-update")["current_account"] == new
    assert store.all_conversations()[0]["account"] == new
    assert result["anon_id"] == anon_id(new)
    assert result["batch_id"].startswith("credential-")
    with store._connect() as conn:
        queued = conn.execute("SELECT state,reason,credential_version FROM import_qualification_items "
                              "WHERE account_id=? ORDER BY rowid DESC LIMIT 1", (after["account_id"],)).fetchone()
    assert queued[0] == "pending" and queued[1] == "verification_pending"
    assert queued[2] == after["credential_version"]


def test_detail_credential_update_streams_qualification_result(db, monkeypatch):
    old = "sess-w6c-credential-stream-old"
    new = "sess-w6c-credential-stream-new"
    seed_account(old, status="unhealthy")

    async def stream_result(token):
        return {"result": "passed", "reason": "ok", "recovered": True}

    monkeypatch.setattr(admin_pool, "_test_result", stream_result)
    response = call(admin_pool.update_account_credentials(
        make_request(method="POST", path="/admin/api/pool/accounts/update-credentials"),
        anon_id=anon_id(old), content=json.dumps({"session_token": new}), csrf_token="t"))
    body = call(stream_text(response))
    assert "credential_update_start" in body
    assert "credential_update_complete" in body
    assert '"reason": "ok"' in body
    assert new not in body


def test_detail_header_exposes_fixed_target_credential_update_control(db):
    token = "sess-w6c-credential-header"
    seed_account(token, status="unhealthy")
    html = page_html("account=" + anon_id(token))
    assert f'data-pool-detail-update="{anon_id(token)}"' in html
    assert f'data-pool-detail-test="{anon_id(token)}"' in html
    assert 'id="pool-credential-update-dialog"' in html
    assert 'name="content"' in html


def test_live_inventory_detail_uses_fixed_target_update_control_next_to_test(db, monkeypatch):
    """The mounted /admin/pool route renders admin_inventory, not the legacy pool template."""
    from gateway import admin_inventory

    token = "sess-w6c-live-inventory-credential-header"
    seed_account(token, status="unhealthy")
    monkeypatch.setattr(admin_pool, "_require_pool_page", lambda request: None)
    templates.env.cache.clear()

    account_id = store.get_account(token)["account_id"]
    response = call(admin_inventory.page(make_request(path="/admin/pool", query="account=" + account_id)))
    html = response.body.decode("utf-8")
    drawer = html.partition('<aside class="inventory-drawer"')[2].partition("</aside>")[0]
    header = drawer.partition("</header>")[0]

    assert f'data-pool-detail-test="{account_id}"' in header
    assert f'data-pool-detail-update="{account_id}"' in header
    assert header.index("data-pool-detail-test") < header.index("data-pool-detail-update")
    assert 'data-pool-open="import"' not in drawer


@pytest.mark.parametrize('value', ['x' * 33, ','.join(str(i) for i in range(11)), 'bad\x01tag'])
def test_invalid_tags_do_not_partially_update_account(db, value):
    token = 'sess-tags-validation'
    store.upsert_account(token, group_name='old')
    with pytest.raises(HTTPException) as error:
        call(admin_pool.routing_admin_pool_edit(
            make_request('POST', form={'tags': value, 'group_name': 'new'}), anon_id(token)))
    assert error.value.status_code == 400
    assert store.get_account(token)['group_name'] == 'old'


def test_tag_read_failure_is_explicit_and_edit_does_not_overwrite_corruption(db):
    token = 'sess-tags-corrupt'
    store.upsert_account(token, status='healthy')
    store.set_meta(admin_pool.TAGS_META_KEY, '{bad')
    rows, sources = admin_pool.collect_rows()
    assert sources['tags']['available'] is False
    assert next(r for r in rows if r['token'] == token)['tags'] is None
    with pytest.raises(HTTPException) as error:
        call(admin_pool.routing_admin_pool_edit(make_request('POST', form={'tags': 'new'}), anon_id(token)))
    assert error.value.status_code == 503
    assert store.get_meta(admin_pool.TAGS_META_KEY) == '{bad'


def test_tags_follow_trash_restore_and_expire_with_trash(db, monkeypatch):
    token = 'sess-tags-trash'
    store.upsert_account(token, status='healthy')
    aid = anon_id(token)
    call(admin_pool.routing_admin_pool_edit(make_request('POST', form={'tags': 'kept'}), aid))
    admin_pool._soft_delete_one(token)
    assert aid not in admin_pool._tag_map()
    call(admin_pool.restore_trash(make_request('POST'), anon_id=aid, csrf_token='t'))
    assert admin_pool._tag_map()[aid] == ['kept']
    admin_pool._soft_delete_one(token)
    entries = json.loads(store.get_meta(admin_pool.TRASH_META_KEY))
    entries[0]['expires_at'] = 0
    store.set_meta(admin_pool.TRASH_META_KEY, json.dumps(entries))
    admin_pool.purge_expired_trash()
    assert admin_pool._tag_map() == {}
    assert json.loads(store.get_meta(admin_pool.TRASH_META_KEY)) == []


def test_concurrent_tag_edits_preserve_other_accounts(db):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    tokens = ['sess-tags-concurrent-a', 'sess-tags-concurrent-b']
    for token in tokens:
        store.upsert_account(token, status='healthy')
    barrier = threading.Barrier(2)

    def edit(token):
        barrier.wait(timeout=5)
        return call(admin_pool.routing_admin_pool_edit(
            make_request('POST', form={'tags': 'kept'}), anon_id(token)))

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(edit, tokens))
    assert all(r.status_code == 303 for r in results)
    assert admin_pool._tag_map() == {anon_id(t): ['kept'] for t in tokens}


def test_tag_write_failure_rolls_back_other_metadata(db, monkeypatch):
    token = 'sess-tags-write-failure'
    store.upsert_account(token, group_name='original')
    def fail(*args, **kwargs):
        raise RuntimeError('synthetic database error')
    monkeypatch.setattr(admin_pool, '_put_meta', fail)
    with pytest.raises(HTTPException) as error:
        call(admin_pool.routing_admin_pool_edit(
            make_request('POST', form={'tags': 'kept', 'group_name': 'changed'}), anon_id(token)))
    assert error.value.status_code == 503
    assert store.get_account(token)['group_name'] == 'original'


def test_import_rotation_keeps_pending_checkout_capacity_reserved(db, monkeypatch):
    from utils import configs, seed_lifecycle
    monkeypatch.setattr(configs, 'max_shared_seeds_per_account', 1)
    old = access_jwt('reserved@example.test', 'plus', 'reserved-account', 'reserved-user')
    new = access_jwt('reserved@example.test', 'plus', 'reserved-account', 'reserved-user', exp=int(time.time()) + 8000)
    seed_account(old)
    prepared_memory_off(old)
    store.create_user_with_trial('reserved-buyer@example.test', password_hash='synthetic',
                                 seed='reserved-buyer', status='active', trial_tier='plus', trial_total=0)
    store.create_order('reserved-checkout', 'reserved-buyer@example.test', 'plus-shared-1d', '1',
                       reserve_capacity=True)
    preview = payload_of(import_preview(content=new))
    import_commit(preview['preview_id'], 'reserved-rotation')
    assert store.get_account(old) is None
    assert seed_lifecycle.capacity_check('plus', 'shared')['used'] == 1
    assert not seed_lifecycle.capacity_check('plus', 'shared')['ok']


def test_failed_manual_diagnostic_is_visible_after_inventory_reload(db, monkeypatch):
    from utils import pool_inventory
    token = seed_account('sess-record-diagnostic', status='unhealthy')
    async def probe(tok, **kwargs):
        return 'failed', 'invalid_credential'
    monkeypatch.setattr(admin_pool, '_probe_account', probe)
    result = call(admin_pool._test_result(token))
    assert result['result'] == 'failed'
    row = pool_inventory.snapshot()['rows'][0]
    assert row['diagnostic']['result'] == 'failed'
    assert row['diagnostic']['reason'] == 'invalid_credential'
    assert row['diagnostic']['checked_at'] > 0


def test_batch_results_keep_every_item_beyond_fifty_and_index_survives_restart(db):
    tokens = [seed_account('sess-batch-complete-'+str(i)) for i in range(61)]
    task = payload_of(call(admin_pool.batch_accounts(make_request('POST'), action='group',
        ids=','.join(anon_id(t) for t in tokens), group_name='complete', csrf_token='t')))
    result = wait_task(task['task_id'], timeout=10)
    assert result['done'] == 61 and len(result['results']) == 61
    admin_pool._tasks.clear()
    index = payload_of(call(admin_pool.list_tasks(make_request())))
    assert any(t['task_id'] == task['task_id'] and t['done'] == 61 for t in index['items'])


def test_batch_pause_replay_preserves_one_task_and_existing_users(db):
    token = seed_account('sess-batch-pause', status='healthy')
    seed_seat(token)
    request = make_request('POST')
    task = payload_of(call(admin_pool.batch_accounts(request, action='pause', ids=anon_id(token),
        idempotency_key='one-click', csrf_token='t')))
    assert wait_task(task['task_id'])['results'][0]['ok'] is True
    replay = payload_of(call(admin_pool.batch_accounts(request, action='pause', ids=anon_id(token),
        idempotency_key='one-click', csrf_token='t')))
    assert replay['task_id'] == task['task_id']
    with store._connect() as conn:
        assert store.account_accepts_new(conn, token) is False
    assert store.get_user('seed-w6d-active')['current_account'] == token
    with pytest.raises(HTTPException) as error:
        call(admin_pool.batch_accounts(request, action='resume', ids=anon_id(token), idempotency_key='one-click', csrf_token='t'))
    assert error.value.status_code == 409


def test_trash_restore_keeps_new_allocation_paused(db):
    token = seed_account('sess-trash-paused', status='healthy')
    admin_pool._soft_delete_one(token, reason='synthetic')
    call(admin_pool.restore_trash(make_request('POST'), anon_id=anon_id(token), csrf_token='t'))
    with store._connect() as conn:
        assert not store.account_accepts_new(conn, token)


def test_credential_preview_is_read_only_and_rejects_stale_confirmation(db):
    old, new = 'sess-preview-current', 'sess-preview-next'
    store.upsert_account(old, plan_type='plus', status='healthy',
        refresh_info=json.dumps({'credential_set': {'session_token': old}}))
    before = store.get_account_snapshot(token=old)
    content = json.dumps({'session_token': new})
    preview = admin_pool._rotate_account_credentials(before['account_id'], content, preview=True)
    assert preview['version'] == before['credential_version']
    assert store.get_account_snapshot(token=old) == before
    assert old not in json.dumps(preview) and new not in json.dumps(preview)
    with store._connect() as conn:
        conn.execute('UPDATE accounts SET credential_version=credential_version+1 WHERE token=?', (old,))
    with pytest.raises(HTTPException) as exc:
        admin_pool._rotate_account_credentials(before['account_id'], content, expected_version=preview['version'])
    assert exc.value.status_code == 409
    assert store.get_account_snapshot(token=new) is None


def test_batch_tags_are_validated_and_can_be_cleared(db):
    token = seed_account('sess-batch-tagged')
    aid = store.get_account(token)['account_id']
    for tags, confirm in [('one,two', ''), ('', '1')]:
        response = call(admin_pool.batch_accounts(make_request('POST'), action='tags', ids=aid,
            tags=tags, confirm=confirm, csrf_token='t'))
        task = wait_task(json.loads(response.body)['task_id'])
        assert task['results'][0]['ok']
        assert admin_pool._tag_map().get(aid, []) == (['one', 'two'] if tags else [])


def test_batch_purpose_requires_preview_and_rechecks_occupancy(db, monkeypatch):
    from utils import configs
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 3)
    monkeypatch.setattr(configs, "app_env", "test")
    from test_pool_inventory import account, purchase
    token = account('batch-purpose')
    aid = store.get_account(token)['account_id']
    preview = json.loads(call(admin_pool.batch_preview(make_request('POST'), ids=aid,
        action='purpose', purpose='benefits', csrf_token='t')).body)
    assert preview['items'][0]['eligible']
    plus = next(r for r in preview['impact'] if r['tier'] == 'plus')
    assert plus['paid_after'] == plus['paid_before'] - 1
    assert plus['benefits_after'] == plus['benefits_before'] + 1
    purchase('new-occupant@example.test')
    from utils import seed_lifecycle
    with store._connect() as conn:
        assert seed_lifecycle._account_occupancy(conn, token, '', int(time.time()))[0] == 1
    response = call(admin_pool.batch_accounts(make_request('POST'), action='purpose', ids=aid,
        purpose='benefits', expected=json.dumps({aid:'paid'}), csrf_token='t'))
    task = wait_task(json.loads(response.body)['task_id'])
    assert task['results'][0]['ok'] is False
    from utils import promotion_pool
    with store._connect() as conn:
        assert promotion_pool.purpose(conn, aid) == 'paid'
