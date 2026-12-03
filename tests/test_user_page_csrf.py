"""用户侧页面的 CSRF 注入/校验，以及注册字段的服务端校验。

对应两处实测缺陷：

  B3  ``/settings`` 与 ``/account`` 页内的「退出登录」点下去只得到一屏裸 JSON
      （``{"detail":"CSRF 校验失败"}``）而且**没有真的登出**。
  B5  绕过前端 JS 后，``confirm`` 不一致、``@example.com`` 都能建号成功。

B3 的根因不是「某个模板少写了一个 hidden」，而是**注入点不唯一**：走
``_render_with_csrf`` 的路由有 token，直接调 ``templates.TemplateResponse`` 的路由
（当时的 ``/account``）没有。所以下面的测试刻意都**不走** ``_render_with_csrf``：
注入必须发生在模板层，任何一条渲染路径都得成立 —— 否则下一个新页面又会漏。
"""
import re
from pathlib import Path

import pytest
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from gateway import saas, user
from utils import configs, globals as app_globals, ratelimit, store, user_csrf

TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"

# 后台边界的模板：它们用的是 admin cookie（SameSite=Strict）+ IP 白名单 + 独立
# HMAC CSRF（``x-payment-csrf``），不是 user_session 这一套。往里塞 ``user_csrf``
# 的隐藏域没有意义（那个 cookie 与请求者是否管理员无关），所以显式排除。
# 单独记在这里、而不是把扫描规则放宽 —— 放宽了就等于放行下一个真的漏掉的用户页面。
_ADMIN_BOUNDARY_TEMPLATES = {"tokens.html", "admin_login.html"}

_EMAIL = "buyer@example.com"


# --------------------------------------------------------------------------- 夹具

def _build_client(monkeypatch, email=_EMAIL):
    """挂了用户页面路由的最小应用。

    只挂路由、不依赖 ``app.app``：线上那份 ``templates`` 是同一个对象
    （``CsrfTemplates``），所以这里验证的注入机制就是线上跑的那一套。
    """
    monkeypatch.setattr(user, "_current_email", lambda request: email)
    monkeypatch.setattr(saas, "_current_email", lambda request: email)
    api = FastAPI()
    # 修复前 gateway.user 里没有这个 handler（那时 403 直接冒泡成 JSON）。这里条件注册，
    # 为的是让「修复前」跑出来的红是**行为**上的红（页面是 JSON、账号被建出来），
    # 而不是一句 AttributeError 把真正的现象盖住。
    handler = getattr(user, "csrf_error_page", None)
    if handler is not None:
        api.add_exception_handler(user_csrf.CsrfError, handler)
    api.add_api_route("/settings", saas.settings_page, methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/account", user.account_page, methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/signout", user.signout, methods=["POST"])
    api.add_api_route("/register", user.register, methods=["POST"])
    api.add_api_route("/register", user.register_page, methods=["GET"], response_class=HTMLResponse)
    return api


@pytest.fixture(autouse=True)
def _templates_resolve_to_the_repo(monkeypatch):
    """conftest 把 cwd 挪进临时目录，而 ``app.py`` 的 loader 用的是相对路径 ``templates``。

    线上相对 cwd 解析是对的（进程就在仓库根启动）；测试里把它钉到绝对路径，
    用的是同一个 ``templates`` 对象、同一个 ``CsrfTemplates``。
    """
    from app import templates
    monkeypatch.setattr(templates.env.loader, "searchpath", [str(TEMPLATES_DIR)])
    templates.env.cache.clear()


@pytest.fixture
def client(db, monkeypatch):
    monkeypatch.setattr(configs, "register_rate_limit", 0)   # 限流另有其测试
    monkeypatch.setattr(configs, "require_email_verification", False)
    ratelimit.reset()
    with TestClient(_build_client(monkeypatch)) as c:
        yield c


# ----------------------------------------------------------------------- 工具函数

_FORM_RE = re.compile(r"<form\b[^>]*>.*?</form>", re.S | re.I)
_POST_METHOD_RE = re.compile(r'method\s*=\s*["\']?post', re.I)
_CSRF_VALUE_RE = re.compile(r'name=["\']csrf_token["\']\s+value=["\']([^"\']*)["\']', re.I)

# 模板注释：`{# ... #}` 是 Jinja 注释，`<!-- ... -->` 是 HTML 注释。两者都**不会被渲染**，
# 里面的 `<form method="post">` 只是一个字符串 —— 例如页面顶部的说明文字在讲
# 「表单必须带 CSRF 字段」时，字面上就会写出这个标签。
#
# 不剥掉它们，扫描就会把文档判成违规表单：既误报，又逼着人把**正确的文档**改掉来迁就
# 断言（那才是真的损失）。注意只需在「扫模板原文」时剥 —— 渲染后的 HTML 里注释本就不存在。
_COMMENT_RE = re.compile(r"\{#.*?#\}|<!--.*?-->", re.S)


def _strip_comments(text: str) -> str:
    return _COMMENT_RE.sub("", text)


def _post_forms(html: str):
    return [m.group(0) for m in _FORM_RE.finditer(html)
            if _POST_METHOD_RE.search(m.group(0))]


def _csrf_values(html: str):
    """页面里每个 POST 表单的 csrf 隐藏域值（缺了记空串）。"""
    values = []
    for form in _post_forms(html):
        match = _CSRF_VALUE_RE.search(form)
        values.append(match.group(1) if match else "")
    return values


# ------------------------------------------------------------------ B3 · 注入

@pytest.mark.parametrize("path", ["/settings", "/account"])
def test_every_post_form_on_the_page_carries_the_cookie_token(client, path):
    """两个页面的每个 POST 表单都得带上与 cookie 相同的 token。

    ``/account`` 曾经是裸 ``templates.TemplateResponse``，上下文里根本没有
    ``csrf_token``；这个断言在修复前对它是红的。
    """
    page = client.get(path)
    assert page.status_code == 200
    values = _csrf_values(page.text)
    assert values, f"{path} 上应当有 POST 表单"
    assert all(values), f"{path} 有 POST 表单没带 csrf_token"
    cookie = client.cookies.get(configs.user_csrf_cookie)
    assert cookie, "渲染页面的响应上必须有 CSRF cookie"
    assert set(values) == {cookie}, "表单里的 token 与 cookie 必须是同一个值"


def test_rendering_a_page_reissues_the_cookie_to_a_client_that_never_had_one(client):
    """第一次访问（没有 cookie）也要拿到 cookie，否则那一页的表单必然 403。"""
    assert not client.cookies.get(configs.user_csrf_cookie)
    page = client.get("/account")
    assert page.status_code == 200
    assert client.cookies.get(configs.user_csrf_cookie)


def test_a_route_bypassing_the_render_helper_still_gets_a_token(monkeypatch, db):
    """反证：新页面即使直接调 ``templates.TemplateResponse``，也照样有 token。

    这条才是「下一个页面不会漏」的保证 —— 注入在模板层，不在调用方。
    修复前它对 ``/account`` 那条路径是红的。
    """
    from app import templates

    async def raw_page(request: Request):
        # 刻意不走 _render_with_csrf：这条就是「新页面直接渲染」的那条路
        return templates.TemplateResponse(
            "account.html",
            {"request": request, "email": _EMAIL, "seed": "s", "tier_id": "plus",
             "tier_label": "Plus", "models": [], "used": 0, "quota_limit": 1, "status": "active"},
        )

    api = FastAPI()
    api.add_api_route("/raw", raw_page, methods=["GET"], response_class=HTMLResponse)
    with TestClient(api) as c:
        page = c.get("/raw")
    assert page.status_code == 200
    values = _csrf_values(page.text)
    assert values and all(values)
    token_cookie = c.cookies.get(configs.user_csrf_cookie)
    assert token_cookie and set(values) == {token_cookie}


def test_signout_with_the_rendered_token_actually_signs_out(client):
    """B3 的后半截：点了要**真的登出**，而不是 403 之后原样留着登录态。"""
    client.cookies.set(configs.user_session_cookie, "stale-session")
    token = _csrf_values(client.get("/settings").text)[-1]

    response = client.post("/signout", data={"csrf_token": token},
                           headers={"accept": "text/html"}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/"
    cleared = [h for h in response.headers.get_list("set-cookie")
               if h.startswith(f"{configs.user_session_cookie}=")]
    assert cleared and "Max-Age=0" in cleared[0], "会话 cookie 必须被清掉"


def test_signout_without_a_valid_token_is_refused(client):
    """没有 token 就是不能登出 —— 修复不能变成「干脆不校验」。"""
    client.cookies.set(configs.user_session_cookie, "stale-session")
    response = client.post("/signout", data={"csrf_token": "forged"},
                           headers={"accept": "text/html"}, follow_redirects=False)
    assert response.status_code == 403


# ------------------------------------------------- B3 · 403 不再给一屏裸 JSON

def test_csrf_failure_gives_a_chinese_page_with_a_way_out(client):
    """浏览器（``Accept: text/html``）拿到的是中文错误页，不是裸 JSON。"""
    response = client.post("/signout", data={"csrf_token": "forged"},
                           headers={"accept": "text/html"})
    assert response.status_code == 403
    assert response.headers["content-type"].startswith("text/html")
    assert "表单已过期" in response.text
    assert 'href="/signin"' in response.text
    assert '{"detail"' not in response.text


def test_csrf_failure_still_answers_json_to_api_clients(client):
    """接口客户端的响应与改动前逐字一致 —— 这条分流不能扩大影响面。"""
    response = client.post("/signout", data={"csrf_token": "forged"},
                           headers={"accept": "application/json"})
    assert response.status_code == 403
    assert response.headers["content-type"].startswith("application/json")
    assert response.json() == {"detail": "CSRF 校验失败"}


# ------------------------------------------------------- 模板层 · 不会再漏一个

def test_a_page_with_an_expired_session_redirects_instead_of_returning_json(monkeypatch, db):
    """会话没了要给页面侧的出口（303 → /signin），不是一屏 ``{"detail":"未登录"}``。

    ``/account`` 原来直接用 ``_current_email``（API 侧口径），于是浏览器被丢在一个
    裸 JSON 上 —— 与「删掉会话 cookie 后开 Dashboard 干净跳 /signin」不一致。
    """
    from gateway import user as user_module

    monkeypatch.setattr(user_module, "_current_email", user_module._current_email)
    monkeypatch.setattr(user_module, "_verify_session", lambda token: (None, 0))

    api = FastAPI()
    api.add_api_route("/account", user.account_page, methods=["GET"], response_class=HTMLResponse)
    with TestClient(api) as c:
        response = c.get("/account", headers={"accept": "text/html"}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/signin?next=%2Faccount"


def test_every_post_form_in_every_template_carries_a_csrf_field():
    """遍历全部模板：POST 表单必须带 CSRF 字段。

    这是把「记得写 hidden」从人的自觉变成 CI 的断言。新增页面若忘了，这里先红。
    """
    offenders = []
    for path in sorted(TEMPLATES_DIR.glob("*.html")):
        if path.name in _ADMIN_BOUNDARY_TEMPLATES:
            continue
        text = _strip_comments(path.read_text(encoding="utf-8"))
        for form in _post_forms(text):
            if not _CSRF_VALUE_RE.search(form) and "csrf_field()" not in form:
                offenders.append(f"{path.name}: {form.strip()[:80]}")
    assert offenders == []


def test_a_form_inside_a_template_comment_is_not_a_form():
    """注释里的 `<form>` 不会被渲染，因此不是表单 —— 扫描必须先剥掉注释。

    这条守卫存在的原因很实际：页面的说明文字会用**字面标签**讲「表单要带 CSRF」，
    不剥注释就会把文档判成违规，然后有人会去改那段正确的文档来让测试变绿。
    断言真正的坏情况仍然会被抓到：注释外的 POST 表单缺 CSRF。
    """
    assert _post_forms(_strip_comments('{# 例如 ``<form method="post">`` 这样 #}')) == []
    assert _post_forms(_strip_comments('<!-- <form method="post"></form> -->')) == []
    # 对照：注释之外的漏网表单必须仍然被抓到，否则这个剥离就成了掩护
    leaked = _post_forms(_strip_comments('{# 说明 #}<form method="post"><input name="x"></form>'))
    assert len(leaked) == 1


def test_the_csrf_error_page_has_no_post_form_of_its_own():
    """错误页只给「去登录」，不再放一个可能同样过期的表单。"""
    text = (TEMPLATES_DIR / "csrf_error.html").read_text(encoding="utf-8")
    assert not _post_forms(text)


# ------------------------------------------------- B5 · 注册字段的服务端校验

def _register_form(client):
    """从注册页取一枚有效 token（顺带走一遍真实的渲染路径）。"""
    page = client.get("/register")
    assert page.status_code == 200
    return _csrf_values(page.text)[-1]


def test_mismatched_confirm_does_not_create_the_account(client):
    """B5 的核心反证：绕过前端 JS 后，两次密码不一致**不能**建号。

    修复前：服务端不读 confirm，于是建号成功、跳 Dashboard，而生效的是第一个框的
    密码 —— 用户下次登录 100% 失败且不知道为什么。
    """
    token = _register_form(client)
    response = client.post("/register", data={
        "email": "mismatch@example.com",
        "password": "Aa123456",
        "confirm": "Aa123457",
        "csrf_token": token,
    }, headers={"accept": "text/html"}, follow_redirects=False)

    assert response.status_code == 400
    assert "location" not in response.headers, "不一致的 confirm 不能把人送进 Dashboard"
    assert "两次输入的密码不一致" in response.text
    assert store.get_user_auth("mismatch@example.com") is None


def test_matching_confirm_still_creates_the_account(client):
    """反向确认：修复不是「一律拒绝」，一致时照常建号。"""
    token = _register_form(client)
    response = client.post("/register", data={
        "email": "happy@example.com",
        "password": "Aa123456",
        "confirm": "Aa123456",
        "csrf_token": token,
    }, headers={"accept": "text/html"}, follow_redirects=False)

    assert response.status_code == 303
    assert response.headers["location"] == "/dashboard"
    assert store.get_user_auth("happy@example.com") is not None


@pytest.mark.parametrize("email", [
    "@example.com",          # 实测缺陷：能建号，但永久收不到重置邮件
    "a@example.com.",        # 空 TLD 标签
    "a@.com",                # 空域名标签
    "a@example",             # 没有 TLD
    "a@b.c",                 # 单字符 TLD
    "a@b..com",              # 空标签
    "a@@b.com",              # 两个 @
    "a b@example.com",       # 空白
    "a@-example.com",        # 标签以连字符开头
    "a@" + "x" * 300 + ".com",  # 超长
])
def test_undeliverable_email_shapes_are_rejected(client, email):
    token = _register_form(client)
    response = client.post("/register", data={
        "email": email, "password": "Aa123456", "confirm": "Aa123456",
        "csrf_token": token,
    }, headers={"accept": "text/html"}, follow_redirects=False)

    assert response.status_code == 400, email
    assert "请输入有效邮箱" in response.text
    assert store.get_user_auth(email.strip().lower()) is None


@pytest.mark.parametrize("email", [
    "a@example.com",
    "new.user+tag@sub.example.co",
    "USER@Example.COM",
])
def test_ordinary_addresses_are_still_accepted(client, email):
    """收紧不能收紧到把正常邮箱也挡在门外。"""
    token = _register_form(client)
    response = client.post("/register", data={
        "email": email, "password": "Aa123456", "confirm": "Aa123456",
        "csrf_token": token,
    }, headers={"accept": "text/html"}, follow_redirects=False)

    assert response.status_code == 303, (email, response.status_code)
    assert store.get_user_auth(email.strip().lower()) is not None


def test_password_length_is_capped(client):
    """下限 8 一直有，上限此前没有 —— 超长口令会原样喂进 PBKDF2。"""
    cap = getattr(user, "_MAX_PASSWORD_LEN", 128)
    over = "A" * (cap + 1)
    token = _register_form(client)
    response = client.post("/register", data={
        "email": "toolong@example.com",
        "password": over,
        "confirm": over,
        "csrf_token": token,
    }, headers={"accept": "text/html"}, follow_redirects=False)

    assert response.status_code == 400
    assert "密码不能超过" in response.text
    assert store.get_user_auth("toolong@example.com") is None


# ------------------------------------------------------- 签发与校验必须同源

def test_verify_refuses_a_cookieless_request_instead_of_inventing_a_token():
    """校验方绝不能走 ``ensure_token``：那样任何无 cookie 的请求都能自证。

    这条分家过一次 —— 签发在渲染层、校验在各路由 —— 所以才会有页面拿到空 token
    却依然渲染出表单。签发与校验现在同在 ``utils.user_csrf``。
    """
    scope = {"type": "http", "method": "POST", "path": "/signout", "headers": []}
    request = Request(scope)
    request.state.csrf_token = "issued-by-render"      # 本次渲染刚签发的那一枚
    with pytest.raises(user_csrf.CsrfError):
        user_csrf.verify(request, "issued-by-render")
    # 而 ensure_token 对同一请求是稳定的（渲染与 cookie 必须是同一个值）
    assert user_csrf.ensure_token(request) == "issued-by-render"


def test_csrf_error_is_a_403_http_exception():
    """沿用 HTTPException 家族，其余路由的 403 口径不受影响。"""
    from fastapi import HTTPException
    exc = user_csrf.CsrfError()
    assert isinstance(exc, HTTPException)
    assert exc.status_code == 403
    assert exc.detail == "CSRF 校验失败"


def test_registration_seed_is_published_only_on_success(client):
    """失败的注册不该留下任何痕迹（seed_map 也不该被写）。"""
    before = set(app_globals.seed_map)
    token = _register_form(client)
    client.post("/register", data={
        "email": "@example.com", "password": "Aa123456", "confirm": "Aa123456",
        "csrf_token": token,
    })
    assert set(app_globals.seed_map) == before
