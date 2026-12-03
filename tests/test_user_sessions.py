"""用户侧会话管理：session 表、token 里的 sid、逐台下线。

规格来源是 ``docs/INTERFACE_DESIGN.md`` §3.6（会话管理）与 §2.3（状态用形状 + 文案），
不是现有实现：现状是**无状态签名 cookie + ``pw_version`` 吊销**，没有会话表，因此
「列出设备 / 逐个下线」在过去不可能实现。

本工作项加表，硬要求是**两条机制共存**：

  1. 加表不得让现有已登录用户掉线 —— 升级前签发的 token（payload 里没有 ``sid``）
     必须照常放行；
  2. ``pw_version`` 吊销不得失效 —— 改密 / 封禁仍是一次性踢掉该账号的全部会话。

可观测的判据：``_issue_session`` 仍然只做签名（纯函数），会话行由签发 cookie 的那一层
写入；改密路径上「本机换发新 cookie、其它设备全部失效」这条既有行为不变。
"""
import base64
import json
import re
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from gateway import saas, user
from utils import account_security, configs, ratelimit, store, user_csrf

EMAIL = "sessions@example.com"
OTHER_EMAIL = "other@example.com"
PASSWORD = "correct-horse-battery"

CHROME_MAC = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


def _templates_dir():
    return Path(__file__).resolve().parents[1] / "templates"


# --------------------------------------------------------------------------- 夹具

@pytest.fixture(autouse=True)
def _templates_resolve_to_the_repo(monkeypatch):
    """conftest 把 cwd 挪进临时目录，而 ``app.py`` 的 loader 用相对路径 ``templates``。"""
    from app import templates
    monkeypatch.setattr(templates.env.loader, "searchpath", [str(_templates_dir())])
    templates.env.cache.clear()


@pytest.fixture(autouse=True)
def _reset_ratelimit():
    ratelimit.reset()
    yield
    ratelimit.reset()


@pytest.fixture
def app():
    """最小应用：只挂本工作项涉及的路由，渲染走线上同一套 ``CsrfTemplates``。"""
    api = FastAPI()
    api.add_exception_handler(user_csrf.CsrfError, user.csrf_error_page)
    api.add_api_route("/signin", user.signin_page, methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/signin", user.signin, methods=["POST"])
    api.add_api_route("/signout", user.signout, methods=["POST"])
    api.add_api_route("/settings", saas.settings_page, methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/api/password", saas.api_password, methods=["POST"])
    api.add_api_route("/settings/sessions/revoke", user.revoke_session, methods=["POST"])
    api.add_api_route("/settings/sessions/revoke-others",
                      user.revoke_other_sessions, methods=["POST"])
    return api


@pytest.fixture
def make_client(app):
    """一个独立的 cookie jar 就是一台独立设备 —— 每个 client 一个会话。"""
    opened = []

    def _make(user_agent=CHROME_MAC):
        client = TestClient(app, headers={"user-agent": user_agent})
        client.__enter__()
        opened.append(client)
        return client

    yield _make
    for client in opened:
        client.__exit__(None, None, None)


@pytest.fixture
def account(db):
    store.upsert_user_auth(
        EMAIL, password_hash=user.hash_password(PASSWORD), seed="seed-" + EMAIL, status="active")
    return EMAIL


# --------------------------------------------------------------------------- 工具

def _token_payload(token: str) -> dict:
    data = token.rsplit(".", 1)[0]
    return json.loads(base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8"))


def _csrf(client, path="/settings") -> str:
    """渲染一次页面，取响应上那枚 token（表单里的值与它是同一个）。"""
    page = client.get(path)
    assert page.status_code == 200, f"{path} 渲染失败"
    cookie = client.cookies.get(configs.user_csrf_cookie)
    assert cookie, f"{path} 没有下发 CSRF cookie"
    return cookie


def _signin(client, email=EMAIL, password=PASSWORD):
    _csrf(client, "/signin")
    token = client.cookies.get(configs.user_csrf_cookie)
    return client.post(
        "/signin",
        data={"email": email, "password": password, "csrf_token": token},
        follow_redirects=False,
    )


def _sid_of(client) -> str:
    token = client.cookies.get(configs.user_session_cookie) or ""
    return _token_payload(token).get("sid") or ""


def test_payment_return_session_allows_top_level_navigation(make_client, account):
    client = make_client()
    response = _signin(client)
    cookies = response.headers.get_list("set-cookie")
    session = next(c for c in cookies if c.startswith(configs.user_session_cookie + "="))
    csrf = next(c for c in cookies if c.startswith(configs.user_csrf_cookie + "="))
    assert "samesite=lax" in session.lower()
    assert "httponly" in session.lower()
    assert "samesite=strict" in csrf.lower()


def test_checkout_upgrades_existing_cookie_without_extending_session(make_client, account):
    from starlette.requests import Request
    client = make_client()
    _signin(client)
    token = client.cookies.get(configs.user_session_cookie)
    payload = _token_payload(token)
    request = Request({"type": "http", "method": "GET", "scheme": "https",
                       "path": "/checkout", "query_string": b"", "headers": [
                           (b"host", b"shop.example"),
                           (b"cookie", f"{configs.user_session_cookie}={token}".encode())]})
    response = user._render_with_csrf(request, "signin.html", {})
    from http.cookies import SimpleCookie
    cookie = SimpleCookie()
    for header in response.headers.getlist("set-cookie"):
        cookie.load(header)
    session = cookie[configs.user_session_cookie]
    assert session.value == token
    assert session["samesite"] == "lax"
    assert session["secure"] and session["httponly"]
    assert 0 < int(session["max-age"]) <= payload["exp"] - int(time.time()) + 1

    store.bump_pw_version(EMAIL)
    denied = user._render_with_csrf(request, "signin.html", {})
    assert not any(h.startswith(configs.user_session_cookie + "=")
                   for h in denied.headers.getlist("set-cookie"))


def test_signin_returns_to_the_original_settings_page(make_client, account):
    client = make_client()
    response = client.get("/settings", follow_redirects=False)
    from urllib.parse import parse_qs, urlsplit
    target = parse_qs(urlsplit(response.headers["location"]).query)["next"][0]
    assert target == "/settings"
    page = client.get(response.headers["location"])
    assert 'name="next" value="/settings"' in page.text
    response = client.post("/signin", data={
        "email": EMAIL, "password": PASSWORD, "next": target,
        "csrf_token": client.cookies.get(configs.user_csrf_cookie),
    }, follow_redirects=False)
    assert response.headers["location"] == "/settings"


@pytest.mark.parametrize("target", ["https://evil.test", "//evil.test", "/\\evil.test", "/%2f%2fevil.test"])
def test_signin_rejects_external_return_targets(make_client, account, target):
    client = make_client()
    _csrf(client, "/signin")
    response = client.post("/signin", data={
        "email": EMAIL, "password": PASSWORD, "next": target,
        "csrf_token": client.cookies.get(configs.user_csrf_cookie),
    }, follow_redirects=False)
    assert response.headers["location"] == "/dashboard"


def _settings(client, accept_html=True):
    headers = {"accept": "text/html"} if accept_html else {}
    return client.get("/settings", headers=headers, follow_redirects=False)


# ------------------------------------------------------- store · session 表本身

def test_session_rows_are_created_and_readable(db):
    assert store.create_user_session(
        "sid-1", EMAIL, user_agent="UA/1", ip="203.0.113.7") is True
    row = store.get_user_session("sid-1")
    assert row["email"] == EMAIL
    assert row["user_agent"] == "UA/1"
    assert row["ip"] == "203.0.113.7"
    assert row["revoked_at"] is None
    assert row["created_at"] and row["last_seen"]


def test_session_user_agent_is_truncated(db):
    """UA 是客户端可控输入，原样落库等于让任何人往我们库里写任意长的串。"""
    store.create_user_session("sid-1", EMAIL, user_agent="x" * 5000)
    assert len(store.get_user_session("sid-1")["user_agent"]) <= 300


def test_revoked_session_keeps_its_row_for_the_record(db):
    """下线不删行：删了用户就看不到「哪台设备在什么时候被下线」这条记录。"""
    store.create_user_session("sid-1", EMAIL)
    assert store.revoke_user_session("sid-1", email=EMAIL) is True
    row = store.get_user_session("sid-1")
    assert row["revoked_at"]
    assert row["revoked_reason"] == "revoked"
    assert store.revoke_user_session("sid-1", email=EMAIL) is False, "重复下线应幂等"


def test_revoke_is_scoped_to_the_owning_email(db):
    """跨账号下线的请求在数据层就被拒 —— 授权判定不能只靠路由层记得传 email。"""
    store.create_user_session("sid-1", EMAIL)
    assert store.revoke_user_session("sid-1", email=OTHER_EMAIL) is False
    assert store.get_user_session("sid-1")["revoked_at"] is None


def test_list_is_ordered_by_last_activity_and_scoped_to_the_email(db):
    store.create_user_session("sid-old", EMAIL, now=1000)
    store.create_user_session("sid-new", EMAIL, now=2000)
    store.create_user_session("sid-other", OTHER_EMAIL, now=3000)
    assert [r["sid"] for r in store.list_user_sessions(EMAIL)] == ["sid-new", "sid-old"]


def test_touch_is_throttled(db):
    """每次请求都写库等于给每个页面浏览加一次写事务；节流到 5 分钟足够「最后活跃」。"""
    store.create_user_session("sid-1", EMAIL, now=1_000_000)
    assert store.touch_user_session("sid-1", now=1_000_010, interval=300) is False
    assert store.get_user_session("sid-1")["last_seen"] == 1_000_000
    assert store.touch_user_session("sid-1", now=1_000_400, interval=300) is True
    assert store.get_user_session("sid-1")["last_seen"] == 1_000_400


def test_touch_never_touches_a_revoked_row(db):
    """已下线的会话不该被访问重新点亮，否则「最后活跃」会把下线的设备说成在用。"""
    store.create_user_session("sid-1", EMAIL, now=1000)
    store.revoke_user_session("sid-1", email=EMAIL, now=1500)
    assert store.touch_user_session("sid-1", now=99_999, interval=0) is False
    assert store.get_user_session("sid-1")["last_seen"] == 1000


# ------------------------------------------- pw_version 与 session 表共存（硬要求）

def test_pw_version_bump_also_marks_session_rows_revoked(db, account):
    """两条机制必须一致：版本号让 token 失效，会话行也要如实标成已下线。

    只做其中一半的后果是可见的 —— 会话列表上一堆「活跃」的设备，其实早就进不来了。
    """
    store.create_user_session("sid-1", EMAIL)
    store.create_user_session("sid-2", EMAIL)
    assert store.bump_pw_version(EMAIL) == 2
    rows = store.list_user_sessions(EMAIL)
    assert {r["sid"] for r in rows} == {"sid-1", "sid-2"}
    assert all(r["revoked_at"] for r in rows)
    assert all(r["revoked_reason"] == "pw_changed" for r in rows)


def test_pw_version_bump_does_not_touch_other_accounts_sessions(db, account):
    store.upsert_user_auth(OTHER_EMAIL, password_hash=user.hash_password(PASSWORD), status="active")
    store.create_user_session("sid-other", OTHER_EMAIL)
    store.bump_pw_version(EMAIL)
    assert store.get_user_session("sid-other")["revoked_at"] is None


# ------------------------------------------------------------- 签发 · token 带 sid

def test_login_issues_a_token_carrying_a_persisted_session_id(make_client, account):
    client = make_client()
    assert _signin(client).status_code == 303
    sid = _sid_of(client)
    assert sid, "登录签发的 token 必须带 sid，否则这台设备无法出现在会话列表里"
    row = store.get_user_session(sid)
    assert row and row["email"] == EMAIL
    assert row["revoked_at"] is None


def test_issue_session_without_sid_is_still_a_valid_token(account):
    """向后兼容的判据：升级前签发的 token（没有 sid）必须继续可用。"""
    token = user._issue_session(EMAIL)
    assert "sid" not in _token_payload(token)
    assert user._verify_session(token) == (EMAIL, 1)


def test_legacy_token_still_authenticates_after_the_table_exists(make_client, account):
    """升级当口：已经登录的浏览器手里就是这种 token，不能在加表那一刻集体掉线。"""
    client = make_client()
    client.cookies.set(configs.user_session_cookie, user._issue_session(EMAIL))
    assert _settings(client).status_code == 200


def test_token_whose_session_row_was_revoked_is_refused(make_client, account):
    client = make_client()
    _signin(client)
    store.revoke_user_session(_sid_of(client), email=EMAIL)
    response = _settings(client)
    assert response.status_code == 303
    assert response.headers["location"] == "/signin?reason=signed_out&next=%2Fsettings"


def test_signed_out_device_gets_an_explanation_on_the_login_page(make_client, account):
    client = make_client()
    _signin(client)
    store.revoke_user_session(_sid_of(client), email=EMAIL)
    notice = re.sub(r"\s+", " ", client.get("/signin?reason=signed_out").text)
    assert "已被下线" in notice


def test_session_id_belonging_to_another_account_is_refused(make_client, account, db):
    """token 的 email 与会话行的 email 不一致 = 拼装出来的凭据，必须拒。"""
    store.upsert_user_auth(OTHER_EMAIL, password_hash=user.hash_password(PASSWORD), status="active")
    store.create_user_session("sid-victim", OTHER_EMAIL)
    client = make_client()
    client.cookies.set(configs.user_session_cookie, user._issue_session(EMAIL, sid="sid-victim"))
    response = _settings(client)
    assert response.status_code == 303
    assert response.headers["location"] == "/signin?reason=signed_out&next=%2Fsettings"


def test_unknown_session_id_is_refused(make_client, account):
    """签名合法但 sid 从未签发过（或已被清理）：不放行。"""
    client = make_client()
    client.cookies.set(configs.user_session_cookie, user._issue_session(EMAIL, sid="never-issued"))
    assert _settings(client).status_code == 303


# ------------------------------------------------------------------ 设置页 · 列表

def test_settings_page_is_four_blocks_with_a_session_list(make_client, account):
    client = make_client()
    _signin(client)
    page = client.get("/settings")
    assert page.status_code == 200
    for label in ("身份", "安全", "通知偏好", "危险区"):
        assert label in page.text, f"/settings 缺少「{label}」区块"
    assert "会话" in page.text and "退出登录" in page.text


def test_session_list_shows_device_last_seen_and_source(make_client, account):
    client = make_client()
    _signin(client)
    page = client.get("/settings").text
    assert "Chrome · macOS" in page
    assert "本机" in page


def test_session_list_never_shows_another_accounts_devices(make_client, account, db):
    store.upsert_user_auth(OTHER_EMAIL, password_hash=user.hash_password(PASSWORD), status="active")
    store.create_user_session("sid-other", OTHER_EMAIL, user_agent="OtherDevice/9", ip="198.51.100.9")
    client = make_client()
    _signin(client)
    page = client.get("/settings").text
    assert "sid-other" not in page
    assert "198.51.100.9" not in page


def test_each_live_session_row_has_its_own_revoke_form(make_client, account):
    """逐个下线的按钮提交的是那一行的 sid；没有这个字段操作就无从落地。"""
    device_a, device_b = make_client(), make_client()
    _signin(device_a)
    _signin(device_b)
    sid_b = _sid_of(device_b)
    page = device_a.get("/settings").text
    form = re.search(r"<form[^>]*action=\"/settings/sessions/revoke\"[^>]*>.*?</form>", page, re.S)
    assert form, "会话行上必须有下线的表单"
    assert f'value="{sid_b}"' in form.group(0)


# ------------------------------------------------------------------ 逐台下线

def test_revoke_one_session_signs_that_device_out(make_client, account):
    device_a, device_b = make_client(), make_client()
    _signin(device_a)
    _signin(device_b)
    sid_b = _sid_of(device_b)

    response = device_a.post("/settings/sessions/revoke",
                             data={"sid": sid_b, "csrf_token": _csrf(device_a)},
                             follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/settings")
    assert _settings(device_b).status_code == 303
    assert device_a.get("/settings").status_code == 200


def test_revoke_one_session_requires_csrf(make_client, account):
    device_a, device_b = make_client(), make_client()
    _signin(device_a)
    _signin(device_b)
    sid_b = _sid_of(device_b)
    _csrf(device_a)
    response = device_a.post("/settings/sessions/revoke", data={"sid": sid_b},
                             headers={"accept": "application/json"}, follow_redirects=False)
    assert response.status_code == 403
    assert device_b.get("/settings").status_code == 200


def test_revoking_a_foreign_session_changes_nothing(make_client, account, db):
    """只能下线**自己**会话列表里的设备：拿到别人的 sid 也不行。"""
    store.upsert_user_auth(OTHER_EMAIL, password_hash=user.hash_password(PASSWORD), status="active")
    store.create_user_session("sid-victim", OTHER_EMAIL)
    victim = make_client()
    _signin(victim, OTHER_EMAIL)

    attacker = make_client()
    _signin(attacker, EMAIL)
    attacker.post("/settings/sessions/revoke",
                  data={"sid": "sid-victim", "csrf_token": _csrf(attacker)},
                  follow_redirects=False)
    assert store.get_user_session("sid-victim")["revoked_at"] is None
    assert victim.get("/settings").status_code == 200


def test_revoke_others_keeps_the_device_that_asked(make_client, account):
    """「全部下线」= 下线其它设备。把操作者自己一起踢掉的按钮是误伤，不是安全。"""
    device_a, device_b, device_c = make_client(), make_client(), make_client()
    for client in (device_a, device_b, device_c):
        _signin(client)
    response = device_a.post("/settings/sessions/revoke-others",
                             data={"csrf_token": _csrf(device_a)}, follow_redirects=False)
    assert response.status_code == 303
    assert device_a.get("/settings").status_code == 200
    for client in (device_b, device_c):
        assert _settings(client).status_code == 303


def test_revoke_others_revokes_every_other_row(make_client, account):
    device_a, device_b = make_client(), make_client()
    _signin(device_a)
    _signin(device_b)
    sid_a, sid_b = _sid_of(device_a), _sid_of(device_b)
    device_a.post("/settings/sessions/revoke-others",
                  data={"csrf_token": _csrf(device_a)}, follow_redirects=False)
    assert store.get_user_session(sid_a)["revoked_at"] is None
    assert store.get_user_session(sid_b)["revoked_at"]


# ------------------------------------------------- 改密后强制下线其它会话（关键行为）

def test_password_change_keeps_this_device_and_drops_the_others(make_client, account):
    """§3.6：改密后**强制下线其它会话**，本机（刚证明知道旧密码的那台）继续可用。"""
    device_a, device_b = make_client(), make_client()
    _signin(device_a)
    _signin(device_b)
    sid_a_before, sid_b = _sid_of(device_a), _sid_of(device_b)

    response = device_a.post("/api/password", data={
        "old": PASSWORD, "new": "brand-new-password-1", "csrf_token": _csrf(device_a),
    }, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/settings")

    assert device_a.get("/settings").status_code == 200, "本机不该被自己踢下线"
    assert _settings(device_b).status_code == 303, "其它设备必须掉线"
    assert _sid_of(device_a) != sid_a_before, "本机换发了新会话"
    assert store.get_user_session(sid_a_before)["revoked_at"]
    assert store.get_user_session(sid_b)["revoked_at"]


def test_password_change_revokes_legacy_tokens_too(make_client, account):
    """没有 sid 的旧 token 靠 pw_version 失效 —— 这条既有机制不得被新表取代。"""
    device_a, device_b = make_client(), make_client()
    _signin(device_a)
    device_b.cookies.set(configs.user_session_cookie, user._issue_session(EMAIL))
    assert device_b.get("/settings").status_code == 200

    device_a.post("/api/password", data={
        "old": PASSWORD, "new": "brand-new-password-1", "csrf_token": _csrf(device_a),
    }, follow_redirects=False)

    response = _settings(device_b)
    assert response.status_code == 303
    assert response.headers["location"] == "/signin?reason=pw_changed&next=%2Fsettings"


def test_signing_out_revokes_only_this_session(make_client, account):
    """退出登录 = 下线这一台；另一个设备不受影响。"""
    device_a, device_b = make_client(), make_client()
    _signin(device_a)
    _signin(device_b)
    sid_a = _sid_of(device_a)
    device_a.post("/signout", data={"csrf_token": _csrf(device_a)}, follow_redirects=False)
    assert store.get_user_session(sid_a)["revoked_at"]
    assert device_b.get("/settings").status_code == 200


# ------------------------------------------------------------------ 设备与来源描述

@pytest.mark.parametrize("ua,expected", [
    (CHROME_MAC, "Chrome · macOS"),
    ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 "
     "(KHTML, like Gecko) Version/17.0 Mobile/15E148 Safari/604.1", "Safari · iPhone"),
    ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
     "Chrome/120.0.0.0 Safari/537.36 Edg/120.0.0.0", "Edge · Windows"),
    ("Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 (KHTML, like Gecko) "
     "Chrome/120.0.0.0 Mobile Safari/537.36", "Chrome · Android"),
    ("Mozilla/5.0 (X11; Linux x86_64; rv:121.0) Gecko/20100101 Firefox/121.0", "Firefox · Linux"),
    ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
     "Version/17.0 Safari/605.1.15", "Safari · macOS"),
    # 脚本类 UA 要显式标出来，不能混进「未知设备」：一个 curl 会话出现在账号里，
    # 正是用户需要立刻看见的那种异常。
    ("curl/8.4.0", "命令行工具"),
    ("python-requests/2.31.0", "命令行工具"),
    ("", "未知设备"),
    ("SomeApp/1.0", "未知设备"),
])
def test_device_label_is_derived_from_the_user_agent(ua, expected):
    assert account_security.describe_device(ua) == expected


@pytest.mark.parametrize("ip,expected", [
    ("203.0.113.7", "203.0.113.7"),
    ("127.0.0.1", "本地网络"),
    ("::1", "本地网络"),
    ("192.168.1.20", "本地网络"),
    ("10.0.0.5", "本地网络"),
    ("unknown", "未知"),
    ("", "未知"),
])
def test_source_label_distinguishes_local_networks(ip, expected):
    assert account_security.describe_source(ip) == expected


def test_relative_time_text_is_readable_at_every_scale():
    now = 1_700_000_000
    assert account_security.span_text(now - 5, now) == "刚刚"
    assert account_security.span_text(now - 180, now) == "3 分钟前"
    assert account_security.span_text(now - 7200, now) == "2 小时前"
    assert account_security.span_text(now - 3 * 86400, now) == "3 天前"
    # 更久远的显示绝对日期：格式固定，具体日期随时区而变
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}", account_security.span_text(now - 40 * 86400, now))


def test_session_view_marks_the_current_device_and_the_dead_rows(db):
    now = 1_700_000_000
    store.create_user_session("sid-current", EMAIL, user_agent=CHROME_MAC, ip="8.8.8.8",
                              now=now - 60)
    store.create_user_session("sid-live", EMAIL, user_agent="UA l", ip="8.8.4.4",
                              now=now - 120)
    store.create_user_session("sid-dead", EMAIL, user_agent="UA d", ip="1.1.1.1",
                              now=now - 90_000)
    store.revoke_user_session("sid-dead", email=EMAIL, now=now - 80_000)
    # 超过 user_session_max_age 没活动的会话 token 早已过期：不能显示成「活跃」
    store.create_user_session("sid-stale", EMAIL, user_agent="UA s", now=now - 30 * 86400)

    view = account_security.session_view(
        store.list_user_sessions(EMAIL), current_sid="sid-current", now=now)
    by_sid = {row["sid"]: row for row in view}
    assert by_sid["sid-current"]["current"] is True
    assert by_sid["sid-current"]["status_text"] == "本机"
    assert by_sid["sid-current"]["device"] == "Chrome · macOS"
    assert by_sid["sid-current"]["source"] == "8.8.8.8"
    assert by_sid["sid-live"]["live"] is True
    assert by_sid["sid-live"]["status_text"] == "活跃"
    assert by_sid["sid-dead"]["live"] is False
    assert by_sid["sid-dead"]["status_text"] == "已下线"
    assert by_sid["sid-stale"]["live"] is False
    assert by_sid["sid-stale"]["status_text"] == "已过期"


def test_login_does_not_issue_unrevocable_cookie_on_storage_failure(make_client, account, monkeypatch):
    client = make_client()
    monkeypatch.setattr(store, 'create_user_session', lambda *a, **kw: False)
    client.get('/signin')
    response = client.post('/signin', data={'email': EMAIL, 'password': PASSWORD,
        'csrf_token': client.cookies.get(configs.user_csrf_cookie)}, follow_redirects=False)
    assert response.status_code == 503
    assert client.cookies.get(configs.user_session_cookie) is None


def test_revoke_others_storage_failure_is_not_reported_as_zero(db):
    store.create_user_session('other-device', EMAIL)
    with store._connect() as conn:
        conn.execute("CREATE TRIGGER reject_revoke BEFORE UPDATE ON user_sessions BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END")
    with pytest.raises(store.StoreError):
        store.revoke_other_sessions(EMAIL, 'current-device')
    assert store.get_user_session('other-device')['revoked_at'] is None
