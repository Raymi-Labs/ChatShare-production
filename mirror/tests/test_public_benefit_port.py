"""Public-benefit admission mode in the unified mirror.

Every test names the public anchor it pins. The no-op tests are as important as
the feature tests: `MIRROR_PUBLIC_BENEFIT` unset must leave the commercial site
exactly as it was.
"""
from __future__ import annotations

import hashlib
import json
import time
from urllib.parse import quote

from mirror.config import Settings, load_settings
from mirror.public_transfers import Transfers
from starlette.requests import Request
from starlette.websockets import WebSocket

from mirror import (
    app,
    entry,
    generated_files,
    public_tasks,
    quota,
    seats,
    tab_binding,
    upload_admission,
)
from tests.conftest import ACCOUNT
from tests.final_harness import Upstream, setup

KEY = seats.pass_key("")


def _pass(seat="A", binding="", grant=""):
    return seats.issue_pass(KEY, ACCOUNT, seat, time.time() + 300,
                            binding_id=binding, grant_id=grant)[0]


def _headers(seat="A", binding="", grant=""):
    token = _pass(seat, binding, grant)
    who = seats.read_pass(KEY, token)
    return ({"cookie": seats.COOKIE + "=" + token,
             tab_binding.HEADER: tab_binding.binding(KEY, who)}, token, who)


def _request(path="/c/old"):
    return Request({"type": "http", "method": "GET", "path": path,
                    "headers": [(b"accept", b"text/html")],
                    "query_string": b""})


def _settings(**overrides):
    values = dict(upstream_origin="https://upstream.test", proxy=None, cookies={},
                  user_agent="synthetic", originator="")
    values.update(overrides)
    return Settings(**values)


# --------------------------------------------------------------------- config

def test_public_benefit_env_sets_all_quotas_off(monkeypatch, tmp_path):
    creds = tmp_path / "creds.json"
    creds.write_text("{}")
    monkeypatch.setenv("MIRROR_CREDS", str(creds))
    monkeypatch.delenv("MIRROR_CONTROL", raising=False)
    monkeypatch.delenv("MIRROR_QUOTA_OFF", raising=False)
    monkeypatch.setenv("MIRROR_PUBLIC_BENEFIT", "1")
    settings = load_settings()
    assert settings.public_benefit is True
    assert settings.quota_off == "all"


def test_public_benefit_off_keeps_commercial_quota_setting(monkeypatch, tmp_path):
    creds = tmp_path / "creds.json"
    creds.write_text("{}")
    monkeypatch.setenv("MIRROR_CREDS", str(creds))
    monkeypatch.delenv("MIRROR_CONTROL", raising=False)
    monkeypatch.delenv("MIRROR_QUOTA_OFF", raising=False)
    monkeypatch.delenv("MIRROR_PUBLIC_BENEFIT", raising=False)
    settings = load_settings()
    assert settings.public_benefit is False
    assert settings.quota_off == ""


# ------------------------------------------------------------- front door (988/993)

def test_public_door_goes_home_with_safe_resume():
    settings = _settings(public_benefit=True, control_public="https://public.test")
    resume = app._no_pass("c/old", _request(), settings)
    assert resume.headers["location"] == "https://public.test/?resume=old"
    # Only a bare conversation id survives; a traversal is not a resume.
    unsafe = app._no_pass("c/../evil", _request("/c/../evil"), settings)
    assert unsafe.headers["location"] == "https://public.test/"


def test_flag_off_door_is_commercial_unchanged():
    settings = _settings(managed_sessions=True, control_public="https://public.test")
    response = app._no_pass("c/old", _request(), settings)
    assert response.headers["location"] == "https://public.test/admin/access?resume=old"


def test_public_door_uses_control_origin_when_no_public_name_is_configured():
    settings = _settings(public_benefit=True, control_origin="https://control.test")
    response = app._no_pass("c/synthetic", _request("/c/synthetic"), settings)
    assert response.headers["location"] == "https://control.test/?resume=synthetic"


# --------------------------------------------------------- entry (1468/1483)

async def test_public_entry_keeps_next_and_sets_switch_notice(monkeypatch):
    pool, client, calls, _ = setup(monkeypatch, public_benefit=True,
                                   control_origin="http://control.test",
                                   control_key="synthetic-key")
    class Sync:
        async def authorize(self, who): return True
        async def hydrate(self, account):
            return dict(owned={}, released={}, bindings={"A": "b-1"}, counters=[])
        async def aclose(self): pass
        def claim(self, *a): pass
        def outcome(self, *a, **k): pass
        def usage(self, *a): pass
        def _put(self, *a): pass

    pool._sync = Sync()
    pool.ledger(ACCOUNT).bind("A", "b-1")
    pool.ledger(ACCOUNT).scoped("A", "b-1").claim("owned", "A")

    async def redeem(ticket, origin, key):
        return seats.Pass(ACCOUNT, "A", "b-1", "test-grant"), time.time() + 300

    monkeypatch.setattr(entry, "redeem", redeem)
    try:
        landed = await client.get(
            f"/{entry.PATH}?t=once&next=/c/owned&switched=1",
            follow_redirects=False)
        assert landed.status_code == 200
        assert 'location.replace("/c/owned")' in landed.text
        cookies = landed.headers.get_list("set-cookie")
        assert any(c.startswith(app.SWITCH_NOTICE_COOKIE + "=1") for c in cookies)
    finally:
        await client.aclose()
        await pool.aclose()


async def test_flag_off_entry_never_sets_the_public_switch_notice(monkeypatch):
    pool, client, calls, _ = setup(monkeypatch, managed_sessions=True,
                                   control_origin="http://control.test",
                                   control_key="synthetic-key")
    class Sync:
        async def authorize(self, who): return True
        async def hydrate(self, account):
            return dict(owned={}, released={}, bindings={"A": "b-1"}, counters=[])
        async def aclose(self): pass
        def claim(self, *a): pass
        def outcome(self, *a, **k): pass
        def usage(self, *a): pass
        def _put(self, *a): pass

    pool._sync = Sync()
    pool.ledger(ACCOUNT).bind("A", "b-1")
    pool.ledger(ACCOUNT).scoped("A", "b-1").claim("owned", "A")

    async def redeem(ticket, origin, key):
        return seats.Pass(ACCOUNT, "A", "b-1", "test-grant"), time.time() + 300

    monkeypatch.setattr(entry, "redeem", redeem)
    try:
        landed = await client.get(
            f"/{entry.PATH}?t=once&next=/c/owned&switched=1",
            follow_redirects=False)
        assert landed.status_code == 200
        cookies = landed.headers.get_list("set-cookie")
        assert not any(c.startswith(app.SWITCH_NOTICE_COOKIE) for c in cookies)
    finally:
        await client.aclose()
        await pool.aclose()


# ------------------------------------------------- tab binding (1615/1648/1666)

async def test_public_benefit_enforces_document_binding_without_managed(monkeypatch):
    pool, client, calls, _ = setup(monkeypatch, public_benefit=True)
    token = _pass()
    try:
        missing = await client.post("/backend-api/f/conversation", json={},
                                    headers={"cookie": seats.COOKIE + "=" + token})
        assert missing.status_code == 409
        assert missing.json()["error"] == "document_upgrade_required"

        headers, _, _ = _headers()
        passed = await client.get("/backend-api/me",
                                  headers={**headers, "sec-fetch-dest": "empty"})
        assert passed.status_code == 200
    finally:
        await client.aclose()
        await pool.aclose()


async def test_flag_off_does_not_enforce_document_binding(monkeypatch):
    pool, client, calls, _ = setup(monkeypatch)
    token = _pass()
    try:
        passed = await client.get("/backend-api/me",
                                  headers={"cookie": seats.COOKIE + "=" + token,
                                           "sec-fetch-dest": "empty"})
        assert passed.status_code == 200
        assert calls, "commercial forwards the request upstream"
    finally:
        await client.aclose()
        await pool.aclose()


async def test_public_check_path_reports_public_account_state(monkeypatch):
    pool, client, _, _ = setup(monkeypatch, public_benefit=True)

    class Sync:
        async def authorize(self, who): return True
        async def hydrate(self, account):
            return dict(owned={}, released={}, bindings={"A": ""}, counters=[])
        async def activity(self, who, *, touch=False):
            return {"idle_seconds": 7, "running": False, "account_unavailable": True,
                    "account_name": "号 A", "quota": {"seconds": 60, "tier": "plus"}}
        async def aclose(self): pass
        def claim(self, *a): pass
        def outcome(self, *a, **k): pass
        def usage(self, *a): pass

    pool._sync = Sync()
    headers, _, _ = _headers()
    try:
        answer = await client.get("/" + tab_binding.CHECK_PATH, headers=headers)
        assert answer.status_code == 204
        assert answer.headers["x-chatshare-account-unavailable"] == "1"
        assert answer.headers["x-chatshare-account-name"] == quote("号 A", safe="")
        assert answer.headers["x-chatshare-quota"] == '{"seconds":60,"tier":"plus"}'
    finally:
        await client.aclose()
        await pool.aclose()


async def test_flag_off_check_path_does_not_emit_public_headers(monkeypatch):
    pool, client, _, _ = setup(monkeypatch, managed_sessions=True)

    class Sync:
        async def authorize(self, who): return True
        async def hydrate(self, account):
            return dict(owned={}, released={}, bindings={"A": ""}, counters=[])
        async def activity(self, who, *, touch=False):
            return {"idle_seconds": 7, "running": False, "account_unavailable": True,
                    "account_name": "号 A", "quota": {"seconds": 60, "tier": "plus"}}
        async def aclose(self): pass
        def claim(self, *a): pass
        def outcome(self, *a, **k): pass
        def usage(self, *a): pass

    pool._sync = Sync()
    headers, _, _ = _headers()
    try:
        answer = await client.get("/" + tab_binding.CHECK_PATH, headers=headers)
        assert answer.status_code == 204
        assert "x-chatshare-account-unavailable" not in answer.headers
        assert "x-chatshare-quota" not in answer.headers
        assert "x-chatshare-account-name" not in answer.headers
    finally:
        await client.aclose()
        await pool.aclose()


# --------------------------------------------- auth recovery (1657) / c/ (1719)

async def test_public_auth_recovery_is_local_without_managed(monkeypatch):
    pool, client, calls, _ = setup(monkeypatch, public_benefit=True)
    try:
        answer = await client.get("/auth/login", headers={
            "cookie": seats.COOKIE + "=" + _pass(), "accept": "text/html"})
        assert answer.status_code == 200
        assert "返回聊天" in answer.text
        assert not calls
    finally:
        await client.aclose()
        await pool.aclose()


async def test_public_conversation_path_is_readable_across_the_shared_account(monkeypatch):
    """公益席位看到"别人的"会话是**产品承诺**，不是越权。

    公益车是共享账号，站点自己写明"同一账号的使用者可以查看和操作全部对话
    及相关文件"。所以 `public_benefit` 下 `account_wide=True`，同一账号的
    会话对每个席位可见——这与商业共享池的承诺相反（商业乘客只看自己的），
    也是 2026-11-20 之前生产镜像的行为。

    这个测试原先断言 302（拒绝），那是移植时按"商业口径"写的；切流后实测
    侧边栏为空，才把这条语义纠正回来。
    """
    pool, client, _, _ = setup(monkeypatch, public_benefit=True)
    token = _pass()
    try:
        pool.ledger(ACCOUNT).scoped("A", "").claim("mine", "A")
        for conversation in ("mine", "foreign"):
            answer = await client.get(f"/c/{conversation}", headers={
                "cookie": seats.COOKIE + "=" + token, "accept": "text/html"},
                follow_redirects=False)
            assert answer.status_code == 200, conversation
    finally:
        await client.aclose()
        await pool.aclose()


async def test_flag_off_conversation_path_is_not_ownership_checked(monkeypatch):
    pool, client, calls, _ = setup(monkeypatch)
    try:
        answer = await client.get("/c/foreign", headers={
            "cookie": seats.COOKIE + "=" + _pass(), "accept": "text/html"},
            follow_redirects=False)
        assert answer.status_code == 200
        assert calls
    finally:
        await client.aclose()
        await pool.aclose()


# ------------------------------------------------- estuary evidence (1732)

def test_knows_requires_local_evidence(tmp_path):
    book = seats.SeatBook(str(tmp_path / "ledger.json"))
    book.bind("A", "b-1")
    scoped = book.scoped("A", "b-1")
    assert not scoped.knows("file_x", "A")
    scoped.claim("file_x", "A")
    assert scoped.knows("file_x", "A")
    assert not scoped.knows("file_other", "A")


async def test_public_estuary_serves_only_evidence_the_seat_observed(monkeypatch):
    pool, client, calls, replies = setup(monkeypatch, public_benefit=True)
    token = _pass()
    try:
        # No evidence for file_leaked: the seat may not turn a guessed id into
        # a read. The commercial path has no such rule when the flag is off.
        replies["/backend-api/estuary/content"] = Upstream(b"BYTES", "text/plain")
        refused = await client.get("/backend-api/estuary/content?id=file_leaked",
                                   headers={"cookie": seats.COOKIE + "=" + token})
        assert refused.status_code == 403
    finally:
        await client.aclose()
        await pool.aclose()


# ------------------------------------------------- file binding (1615/2635)

def test_file_binding_is_exact_short_lived_and_pass_scoped():
    who = seats.Pass("one", "A", "b-1", "grant")
    url = "https://mirror.test/backend-api/estuary/content?id=file_x&sig=test"
    signed = generated_files.bind_url(url, "https://mirror.test", b"key", who, now=1000)
    token = signed.split(generated_files.BINDING_PARAM + "=", 1)[1]
    assert generated_files.verify_binding(url, "https://mirror.test", token, b"key", who, now=1001)
    assert not generated_files.verify_binding(url, "https://mirror.test", token, b"key", who, now=1601)
    other = seats.Pass("two", "A", "b-1", "grant")
    assert not generated_files.verify_binding(url, "https://mirror.test", token, b"key", other, now=1001)
    assert generated_files.bind_url("https://evil.invalid/file", "https://mirror.test", b"key", who) == "https://evil.invalid/file"


async def test_public_native_file_load_uses_signed_link_without_header(monkeypatch):
    pool, client, calls, replies = setup(monkeypatch, public_benefit=True)
    pool.ledger(ACCOUNT).bind("A", "b-1")
    headers, token, _ = _headers("A", "b-1", "test-grant")
    pool.ledger(ACCOUNT).scoped("A", "b-1").claim("owned", "A")
    route = "/backend-api/conversation/owned/interpreter/download"
    replies[route] = Upstream(json.dumps({
        "status": "success",
        "download_url": "https://chatgpt.com/backend-api/estuary/content?id=file_x"}).encode())
    replies["/backend-api/estuary/content"] = Upstream(b"BYTES", "text/plain")
    try:
        descriptor = await client.get(route,
                                      headers={**headers, "sec-fetch-dest": "empty"})
        assert descriptor.status_code == 200
        signed = descriptor.json()["download_url"]
        assert generated_files.BINDING_PARAM + "=" in signed

        loaded = await client.get(signed, headers={
            "cookie": seats.COOKIE + "=" + token, "sec-fetch-dest": "empty"})
        assert loaded.status_code == 200
        assert loaded.content == b"BYTES"
        # Our expectation never reaches upstream.
        assert all(generated_files.BINDING_PARAM not in url for url, _ in calls)

        # The same signed link under another pass is a different expectation.
        other = {"cookie": seats.COOKIE + "=" + _pass("B", "b-2", "test-grant"),
                 "sec-fetch-dest": "empty"}
        assert (await client.get(signed, headers=other)).status_code == 409
    finally:
        await client.aclose()
        await pool.aclose()


async def test_flag_off_forwards_file_binding_param_without_verifying(monkeypatch):
    pool, client, calls, replies = setup(monkeypatch)
    replies["/backend-api/estuary/content"] = Upstream(b"BYTES", "text/plain")
    pool.ledger(ACCOUNT).scoped("A", "").claim("file_x", "A")
    signed = ("http://mirror.test/backend-api/estuary/content?id=file_x"
              + "&" + generated_files.BINDING_PARAM + "=whatever")
    try:
        answer = await client.get(signed, headers={
            "cookie": seats.COOKIE + "=" + _pass(),
            "sec-fetch-dest": "empty"})
        assert answer.status_code == 200
        assert any(generated_files.BINDING_PARAM + "=whatever" in url
                   for url, _ in calls)
    finally:
        await client.aclose()
        await pool.aclose()


# ------------------------------------- quota / concurrency (1956/2055/2105/2120)

async def test_public_benefit_skips_per_seat_allowance(monkeypatch):
    spent = []

    async def spend(self, seat, feature):
        spent.append(feature)
        return "out"

    monkeypatch.setattr(quota.Quota, "spend", spend)
    monkeypatch.setattr(public_tasks, "kind", lambda *args: None)
    pool, client, _, _ = setup(monkeypatch, public_benefit=True)
    pool.ledger(ACCOUNT).bind("A", "b-1")
    headers, _, _ = _headers("A", "b-1", "test-grant")
    try:
        answer = await client.post("/backend-api/files", json={}, headers=headers)
        assert answer.status_code == 200
        assert spent == []
    finally:
        await client.aclose()
        await pool.aclose()


async def test_flag_off_enforces_per_seat_allowance(monkeypatch):
    spent = []

    async def spend(self, seat, feature):
        spent.append(feature)
        return "out"

    monkeypatch.setattr(quota.Quota, "spend", spend)
    monkeypatch.setattr(public_tasks, "kind", lambda *args: None)
    pool, client, _, _ = setup(monkeypatch)
    try:
        answer = await client.post("/backend-api/files", json={},
                                   headers={"cookie": seats.COOKIE + "=" + _pass()})
        assert answer.status_code == 429
        assert spent == ["file_upload"]
    finally:
        await client.aclose()
        await pool.aclose()


async def test_public_benefit_skips_per_seat_send_slot(monkeypatch):
    # The public task lifecycle has its own authority; this test is about the
    # per-seat send slot, so it opts out of task classification only.
    monkeypatch.setattr(public_tasks, "kind", lambda *args: None)
    pool, client, _, replies = setup(monkeypatch, public_benefit=True)
    pool.ledger(ACCOUNT).bind("A", "b-1")
    headers, _, _ = _headers("A", "b-1", "test-grant")
    slot = f"{ACCOUNT}/A"
    held = [app.sends.take(slot), app.sends.take(slot)]
    replies["/" + app.SEND_PATH] = Upstream(b"{}")
    try:
        answer = await client.post("/" + app.SEND_PATH, json={}, headers=headers)
        assert answer.status_code == 200
    finally:
        for permit in held:
            if permit is not None:
                permit.release()
        await client.aclose()
        await pool.aclose()


async def test_flag_off_takes_per_seat_send_slot(monkeypatch):
    monkeypatch.setattr(public_tasks, "kind", lambda *args: None)
    pool, client, _, _ = setup(monkeypatch)
    slot = f"{ACCOUNT}/A"
    held = [app.sends.take(slot), app.sends.take(slot)]
    try:
        answer = await client.post("/" + app.SEND_PATH, json={},
                                   headers={"cookie": seats.COOKIE + "=" + _pass()})
        assert answer.status_code == 429
    finally:
        for permit in held:
            if permit is not None:
                permit.release()
        await client.aclose()
        await pool.aclose()


async def test_public_benefit_creates_public_task(monkeypatch):
    pool, client, _, replies = setup(monkeypatch, public_benefit=True)
    pool.ledger(ACCOUNT).bind("A", "b-1")
    started = []

    async def start(self, who, task_id, task_kind):
        started.append(task_kind)
        return "lease"

    monkeypatch.setattr(public_tasks.TaskClient, "start", start)
    monkeypatch.setattr(public_tasks.TaskClient, "finish", lambda *args: None)

    class Sync:
        async def authorize(self, who): return True
        async def hydrate(self, account):
            return dict(owned={}, released={}, bindings={"A": "b-1"}, counters=[])
        async def aclose(self): pass
        def claim(self, *a): pass
        def outcome(self, *a, **k): pass
        def usage(self, *a): pass
        def _put(self, *a): pass

    pool._sync = Sync()
    headers, _, _ = _headers("A", "b-1", "test-grant")
    replies["/" + app.SEND_PATH] = Upstream(
        b'data: {"conversation_id":"c","message":{"id":"m","author":{"role":"assistant"},'
        b'"end_turn":true,"status":"finished_successfully"}}\n\ndata: [DONE]\n\n',
        "text/event-stream")
    try:
        answer = await client.post("/" + app.SEND_PATH, json={}, headers=headers)
        assert answer.status_code == 200
        assert started == ["chat"]
    finally:
        await client.aclose()
        await pool.aclose()


async def test_public_benefit_routes_blob_through_public_task(monkeypatch):
    pool, client, _, replies = setup(monkeypatch, public_benefit=True)
    pool._public_transfers = Transfers(None)
    pool.ledger(ACCOUNT).bind("A", "b-1")
    target = "https://blob.oaiusercontent.com/fixture"
    resource = "upload:" + hashlib.sha256(target.encode()).hexdigest()[:48]
    pool.ledger(ACCOUNT).scoped("A", "b-1").claim(resource, "A")
    started = []

    async def start_upload(task_client, who, task_id, disconnected):
        started.append(task_id)
        return "lease"

    monkeypatch.setattr(upload_admission, "start_upload", start_upload)
    monkeypatch.setattr(public_tasks.TaskClient, "finish", lambda *args: None)
    replies["/fixture"] = Upstream(status=201)
    headers, _, _ = _headers("A", "b-1", "test-grant")
    try:
        answer = await client.put("/__upload/blob.oaiusercontent.com/fixture",
                                  content=b"synthetic bytes", headers=headers)
        assert answer.status_code == 201
        assert started
    finally:
        await client.aclose()
        await pool.aclose()


# ----------------------------------------------------- websocket (2907)

def _websocket(token, binding="old"):
    async def receive(): return {"type": "websocket.connect"}
    async def send(message): sent.append(message)

    sent = []
    scope = {"type": "websocket", "scheme": "ws", "path": "/p1/ws/test",
             "query_string": ("__cs_binding=" + binding).encode(),
             "headers": [(b"host", b"mirror.test"),
                         (b"origin", b"http://mirror.test"),
                         (b"cookie", (seats.COOKIE + "=" + token).encode())],
             "server": ("mirror.test", 80), "client": ("127.0.0.1", 1)}
    return WebSocket(scope, receive, send), sent


async def test_public_websocket_requires_current_binding(monkeypatch):
    pool, client, _, _ = setup(monkeypatch, public_benefit=True)

    async def no_worker(account_id):
        return None

    monkeypatch.setattr(pool, "worker", no_worker)
    socket, sent = _websocket(_pass())
    try:
        await app._relay_websocket(socket, "p1/ws/test", pool, KEY)
        assert sent == [{"type": "websocket.close", "code": 4409, "reason": ""}]
    finally:
        await client.aclose()
        await pool.aclose()


async def test_flag_off_websocket_does_not_require_binding(monkeypatch):
    pool, client, _, _ = setup(monkeypatch)

    async def no_worker(account_id):
        return None

    monkeypatch.setattr(pool, "worker", no_worker)
    socket, sent = _websocket(_pass(), binding="old")
    try:
        await app._relay_websocket(socket, "p1/ws/test", pool, KEY)
        # It got past the binding check and stopped at the missing worker,
        # which is the commercial path.
        assert sent == [{"type": "websocket.close", "code": 4404, "reason": ""}]
    finally:
        await client.aclose()
        await pool.aclose()




def test_signed_file_id_needs_evidence_in_this_account():
    """共享账号里，签名文件 ID 必须有本账号的证据才放行。

    签名 URL 可以比凭据活得久，也可能被转发。若只因为 `account_wide`
    就放行，一个泄漏的 file id 在任何席位上都能读到字节——而上传能力
    恰恰是私有写入，不属于共享对话数据。

    移植自 public mirror-mvp seats.py:427-441。
    """
    from mirror import seats

    book = seats.SeatBook.__new__(seats.SeatBook)
    book._lock = __import__("threading").RLock()
    book._bindings = {"A": ""}
    book._owned = {"file-known": "A"}
    bound = seats.BoundBook(book, "A", "", account_wide=True)

    # 本账号有证据 → 放行
    assert bound.owns("file-known", "A") is True
    # 没证据的签名文件 id → 拒绝（这是本次补上的那一支）
    assert bound.owns("file-unknown", "A") is False
    # 上传能力始终是私有写入
    assert bound.owns("upload:1", "A") is False
