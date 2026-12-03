"""账号注销：自助入口、二次确认、立即禁用登录、保留期后删除。

规格来源是 ``docs/INTERFACE_DESIGN.md`` §3.6「账号注销」段与合规约束（便捷注销、
15 个工作日内完成、不得索要额外身份材料），不是现有实现 —— 现状**没有任何注销入口**。

两段式：提交申请 → 立即禁用登录 → 保留期结束（与席位保留期同一套语义）后连同账号
数据一并删除。保留期存在的理由与席位保留期相同：给「改主意」和「非本人操作」留一条
回头路，而那条回头路必须是**攻击者关不掉**的（控制邮箱的人才能撤销）。

本文件刻意不测「页面长什么样」，测的是可判定的行为：状态、失效范围、数据存留。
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

EMAIL = "closing@example.com"
STRANGER = "stranger@example.com"
PASSWORD = "correct-horse-battery"
CONFIRM = account_security.CONFIRM_WORD


def _templates_dir():
    return Path(__file__).resolve().parents[1] / "templates"


# --------------------------------------------------------------------------- 夹具

@pytest.fixture(autouse=True)
def _templates_resolve_to_the_repo(monkeypatch):
    from app import templates
    monkeypatch.setattr(templates.env.loader, "searchpath", [str(_templates_dir())])
    templates.env.cache.clear()


@pytest.fixture(autouse=True)
def _reset_ratelimit():
    ratelimit.reset()
    yield
    ratelimit.reset()


@pytest.fixture
def sent_mail(monkeypatch):
    """拦下发信口：注销流程必须给用户一封可撤销的信，但不该真连 SMTP。"""
    sent = []

    async def _fake(to, subject, html):
        sent.append({"to": to, "subject": subject, "html": html})
        return True

    monkeypatch.setattr(user.mailer, "send_email", _fake)
    return sent


@pytest.fixture
def app():
    api = FastAPI()
    api.add_exception_handler(user_csrf.CsrfError, user.csrf_error_page)
    api.add_api_route("/signin", user.signin_page, methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/signin", user.signin, methods=["POST"])
    api.add_api_route("/settings", saas.settings_page, methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/settings/delete-account", user.delete_account, methods=["POST"])
    api.add_api_route("/cancel-deletion", user.cancel_deletion_page, methods=["GET"],
                      response_class=HTMLResponse)
    api.add_api_route("/cancel-deletion", user.cancel_deletion, methods=["POST"])
    api.add_api_route("/reset-password", user.reset_password_page, methods=["GET"],
                      response_class=HTMLResponse)
    api.add_api_route("/reset-password", user.reset_password, methods=["POST"])
    return api


@pytest.fixture
def client(app):
    with TestClient(app, headers={"user-agent": "pytest/1.0"}) as c:
        yield c


@pytest.fixture
def account(db):
    store.upsert_user_auth(
        EMAIL, password_hash=user.hash_password(PASSWORD), seed="seed-" + EMAIL, status="active")
    return EMAIL


def _make_user(email, status="active"):
    store.upsert_user_auth(
        email, password_hash=user.hash_password(PASSWORD), seed="seed-" + email, status=status)


# --------------------------------------------------------------------------- 工具

def _csrf(client, path="/settings"):
    client.get(path)
    token = client.cookies.get(configs.user_csrf_cookie)
    assert token, f"{path} 没有下发 CSRF cookie"
    return token


def _signin(client, email=EMAIL, password=PASSWORD):
    _csrf(client, "/signin")
    return client.post("/signin", data={
        "email": email, "password": password,
        "csrf_token": client.cookies.get(configs.user_csrf_cookie),
    }, follow_redirects=False)


def _request_deletion(client, *, password=PASSWORD, confirm=CONFIRM):
    return client.post("/settings/delete-account", data={
        "password": password, "confirm": confirm, "csrf_token": _csrf(client),
    }, follow_redirects=False)


def _status(email=EMAIL):
    return (store.get_user_auth(email) or {}).get("status")


def _sid_of(client) -> str:
    token = client.cookies.get(configs.user_session_cookie) or ""
    data = token.rsplit(".", 1)[0]
    payload = json.loads(base64.urlsafe_b64decode(data + "=" * (-len(data) % 4)).decode("utf-8"))
    return payload.get("sid") or ""


def _cancel_token(sent_mail) -> str:
    match = re.search(r"/cancel-deletion\?token=([A-Za-z0-9_\-]+)", sent_mail[-1]["html"])
    assert match, "注销确认邮件里必须有撤销链接"
    return match.group(1)


# --------------------------------------------------------------- 危险区 · 页面契约

def test_danger_zone_states_the_confirmation_word_and_what_survives(client, account):
    """§3.6：二次确认采用输入确认词的方式；并且必须**明确说明保留哪些数据**。"""
    _signin(client)
    page = client.get("/settings").text
    assert "危险区" in page
    assert CONFIRM in page
    assert "注销" in page
    assert "订单" in page and "财务" in page


def test_settings_no_longer_exposes_notification_preferences(client, account):
    _signin(client)
    page = client.get('/settings').text
    assert '消息偏好' not in page
    assert 'href="/notifications"' not in page
    assert '危险区' in page

# --------------------------------------------------------------- 二次确认（硬要求）

def test_deletion_requires_the_confirmation_word(client, account):
    _signin(client)
    response = _request_deletion(client, confirm="delete")
    assert response.headers["location"].startswith("/settings")
    assert _status() == "active", "确认词不对不得改变任何状态"


def test_deletion_requires_the_current_password(client, account):
    """只凭一张偷来的会话 cookie 不能把账号删掉 —— 注销要重新证明是本人。"""
    _signin(client)
    response = _request_deletion(client, password="wrong-password")
    assert response.headers["location"].startswith("/settings")
    assert _status() == "active"


def test_deletion_requires_csrf(client, account):
    _signin(client)
    _csrf(client)
    response = client.post("/settings/delete-account",
                           data={"password": PASSWORD, "confirm": CONFIRM},
                           headers={"accept": "application/json"}, follow_redirects=False)
    assert response.status_code == 403
    assert _status() == "active"


def test_deletion_cannot_be_requested_without_a_session(client, account):
    _csrf(client, "/signin")
    response = client.post("/settings/delete-account", data={
        "password": PASSWORD, "confirm": CONFIRM,
        "csrf_token": client.cookies.get(configs.user_csrf_cookie),
    }, headers={"accept": "text/html"}, follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/signin")
    assert _status() == "active"


# ------------------------------------------------------------------------- 提交

def test_request_marks_the_account_and_sets_a_due_date(client, account, sent_mail):
    _signin(client)
    before = int(time.time()) - 5
    response = _request_deletion(client)
    assert response.status_code == 200, "提交后要有一个确定的落点，而不是再回到表单"

    row = store.get_user_auth(EMAIL)
    assert row["status"] == "pending_deletion"
    assert row["deletion_requested_at"] >= before
    assert abs(row["deletion_due_at"] - (row["deletion_requested_at"] + 7 * 86400)) < 5, (
        "无有效订阅时保留期为 7 天"
    )


def test_request_kills_every_session_including_the_current_one(client, account, sent_mail):
    """§3.6：提交 → 立即禁用登录。不是「保留期结束才失效」。"""
    _signin(client)
    response = _request_deletion(client)
    cleared = [h for h in response.headers.get_list("set-cookie")
               if h.startswith(f"{configs.user_session_cookie}=")]
    assert cleared and "Max-Age=0" in cleared[0], "注销后浏览器里的会话 cookie 必须清掉"


def test_request_revokes_the_stored_session_rows(client, account, sent_mail):
    """不只是清 cookie：库里那把钥匙也要废掉，否则它还能被别处重放。"""
    _signin(client)
    sid = _sid_of(client)
    _request_deletion(client)
    assert store.get_user_session(sid)["revoked_at"]


def test_request_reports_the_deletion_date_and_a_cancel_path(client, account, sent_mail):
    _signin(client)
    page = _request_deletion(client).text
    assert "注销" in page
    assert "撤销" in page, "页面上要告诉用户怎么反悔"


def test_request_sends_one_email_with_a_cancel_link(client, account, sent_mail):
    _signin(client)
    _request_deletion(client)
    assert len(sent_mail) == 1
    assert sent_mail[0]["to"] == EMAIL
    assert _cancel_token(sent_mail)


# ------------------------------------------------------------- 禁用登录（立即生效）

def test_login_is_refused_while_the_deletion_is_pending(client, account, sent_mail):
    _signin(client)
    _request_deletion(client)
    client.cookies.clear()
    response = _signin(client)
    assert response.status_code == 403
    assert "注销" in re.sub(r"\s+", " ", response.text)


def test_an_existing_cookie_stops_working_once_the_deletion_is_pending(client, account):
    """库里状态已经变了，另一台设备手里的 cookie 也不该继续可用。"""
    other = TestClient(client.app, headers={"user-agent": "pytest/1.0"})
    with other:
        _signin(other)
        _signin(client)
        _request_deletion(client)
        assert other.get("/settings", headers={"accept": "text/html"},
                         follow_redirects=False).status_code == 303


def test_password_reset_cannot_resurrect_a_pending_deletion(client, account, sent_mail):
    """找回密码是「证明邮箱所有权」的路径，但它恢复的是登录能力，不是注销申请。

    否则注销就成了一个可以被人用「忘记密码」抹掉的动作，而撤销注销只能走注销确认
    邮件里那枚 token。
    """
    _signin(client)
    _request_deletion(client)
    client.cookies.clear()
    token = "reset-token-for-pending-deletion"
    store.create_email_token(token, EMAIL, "reset", int(time.time()) + 600)
    response = client.post("/reset-password", data={
        "token": token, "password": "a-new-password-1",
        "csrf_token": _csrf(client, "/reset-password"),
    }, follow_redirects=False)
    assert response.status_code == 403
    assert _status() == "pending_deletion"


# ------------------------------------------------------------------------- 撤销

def test_cancel_needs_an_explicit_confirmation(client, account, sent_mail):
    """撤销链接先落到一个确认页：邮件网关会预取链接，GET 直接生效等于替用户点按钮。"""
    _signin(client)
    _request_deletion(client)
    client.cookies.clear()
    token = _cancel_token(sent_mail)
    page = client.get(f"/cancel-deletion?token={token}")
    assert page.status_code == 200
    assert "撤销" in page.text
    assert _status() == "pending_deletion", "确认之前不得改变状态"


def test_cancel_restores_the_account(client, account, sent_mail):
    _signin(client)
    _request_deletion(client)
    client.cookies.clear()
    token = _cancel_token(sent_mail)
    client.get(f"/cancel-deletion?token={token}")
    response = client.post("/cancel-deletion", data={
        "token": token, "csrf_token": client.cookies.get(configs.user_csrf_cookie),
    }, follow_redirects=False)
    assert response.status_code == 200
    row = store.get_user_auth(EMAIL)
    assert row["status"] == "active"
    assert row["deletion_due_at"] is None and row["deletion_requested_at"] is None
    assert _signin(client).status_code == 303, "撤销后必须能重新登录"


def test_cancel_token_is_single_use(client, account, sent_mail):
    _signin(client)
    _request_deletion(client)
    client.cookies.clear()
    token = _cancel_token(sent_mail)
    client.get(f"/cancel-deletion?token={token}")
    client.post("/cancel-deletion", data={
        "token": token, "csrf_token": client.cookies.get(configs.user_csrf_cookie),
    }, follow_redirects=False)
    client.cookies.clear()
    page = client.get(f"/cancel-deletion?token={token}")
    assert "已使用" in page.text or "无效" in page.text


def test_cancel_rejects_a_bogus_token(client, account):
    page = client.get("/cancel-deletion?token=not-a-real-token")
    assert page.status_code == 200
    assert "无效" in page.text
    assert _status() == "active"


def test_cancel_requires_csrf(client, account, sent_mail):
    """没有 CSRF 的跨站提交不能替用户撤销注销（也不能替用户注销）。"""
    _signin(client)
    _request_deletion(client)
    client.cookies.clear()
    token = _cancel_token(sent_mail)
    response = client.post("/cancel-deletion", data={"token": token},
                           headers={"accept": "application/json"}, follow_redirects=False)
    assert response.status_code == 403
    assert _status() == "pending_deletion"


# ------------------------------------------------------------------------- 保留期

def test_retention_is_the_seat_formula_floored_at_a_week():
    """保留期与席位保留期同源（``ALGORITHM_POOL.md`` §5.1 的公式与 15 天上限）。

    唯一的差别是下限：席位保留期可以是 0（1 天套餐到期即释放），账号注销不行 ——
    0 天保留意味着误操作无从反悔，而注销是**不可逆**的那一类操作。
    """
    assert account_security.retention_days(0) == 7
    assert account_security.retention_days(1) == 7
    assert account_security.retention_days(30) == 7
    assert account_security.retention_days(70) == 10
    assert account_security.retention_days(105) == 15
    assert account_security.retention_days(365) == 15, "上限与席位保留期一致"


# ------------------------------------------------------------------------- 到期删除

def test_purge_deletes_the_account_data_once_the_retention_is_over(client, account, sent_mail):
    _signin(client)
    sid = _sid_of(client)
    _request_deletion(client)
    store.create_email_token("tok-1", EMAIL, "reset", int(time.time()) + 600)

    due = store.get_user_auth(EMAIL)["deletion_due_at"]
    assert store.purge_due_deletions(now=due - 1) == 0, "未到期不得删除"
    assert store.get_user_auth(EMAIL) is not None

    assert store.purge_due_deletions(now=due) == 1
    assert store.get_user_auth(EMAIL) is None
    assert store.get_user_session(sid) is None
    assert store.get_email_token("tok-1") is None


def test_purge_keeps_the_payment_records(client, account, sent_mail):
    """订单是财务凭证，按留存要求保留；注销删的是账号数据，不是账。"""
    store.create_order("ord-keep", EMAIL, "plus-solo-1m", "99", status="paid")
    _signin(client)
    _request_deletion(client)
    store.purge_due_deletions(now=store.get_user_auth(EMAIL)["deletion_due_at"])
    assert store.get_user_auth(EMAIL) is None
    assert store.get_order("ord-keep") is not None


def test_purge_never_touches_accounts_that_are_not_pending_deletion(client, account):
    assert store.purge_due_deletions(now=10 ** 10) == 0
    assert _status() == "active"


def test_purge_never_touches_a_banned_account(client, account):
    store.upsert_user_auth(EMAIL, status="banned")
    assert store.purge_due_deletions(now=10 ** 10) == 0
    assert _status() == "banned"


def test_purge_is_idempotent(client, account, sent_mail):
    _signin(client)
    _request_deletion(client)
    due = store.get_user_auth(EMAIL)["deletion_due_at"]
    assert store.purge_due_deletions(now=due) == 1
    assert store.purge_due_deletions(now=due) == 0


def test_a_settings_visit_completes_overdue_deletions(client, account, db):
    """到期删除必须真的会发生 —— 否则「15 个工作日内完成」只是一句文案。

    本工作项不碰进程调度器（那属于别的工作项），所以删除由一个既有的、必然发生的
    请求触发：任何一次设置页访问都会顺带清理到期的注销。将来调度器接管时，这条断言
    仍应成立（``store.purge_due_deletions`` 是唯一入口，幂等）。
    """
    _make_user(STRANGER)
    store.request_account_deletion(EMAIL, due_at=int(time.time()) - 60)
    assert _status() == "pending_deletion"

    _signin(client, STRANGER)
    assert client.get("/settings").status_code == 200
    assert store.get_user_auth(EMAIL) is None, "打开设置页时应完成已到期的注销"


def test_cancel_token_write_failure_rolls_back_deletion(client, account, sent_mail):
    _signin(client)
    with store._connect() as conn:
        conn.execute("CREATE TRIGGER reject_cancel_token BEFORE INSERT ON email_tokens WHEN NEW.kind='cancel_deletion' BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END")
    response = _request_deletion(client)
    assert response.status_code == 303
    assert _status() == 'active'
    assert sent_mail == []


def test_restoration_failure_keeps_cancel_token_reusable(client, account, sent_mail):
    _signin(client)
    _request_deletion(client)
    token = _cancel_token(sent_mail)
    client.cookies.clear()
    csrf = _csrf(client, '/cancel-deletion?token=' + token)
    with store._connect() as conn:
        conn.execute("CREATE TRIGGER reject_restore BEFORE UPDATE ON user_auth WHEN NEW.status='active' BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END")
    response = client.post('/cancel-deletion', data={'token': token, 'csrf_token': csrf})
    assert response.status_code == 503
    assert store.get_email_token(token)['used'] == 0
    assert _status() == 'pending_deletion'
    with store._connect() as conn:
        conn.execute('DROP TRIGGER reject_restore')
    assert client.post('/cancel-deletion', data={'token': token, 'csrf_token': csrf}).status_code == 200
    assert _status() == 'active'
    assert store.get_email_token(token)['used'] == 1
