"""B4 · 登出后的后退键：缓存不能再把邮箱与 seed 链接交还给浏览器。

实测现象：登出 → 落 ``/signin`` → 连按后退 3 次 → ``/settings``、``/wallet``、
``/dashboard`` 三页都还显示邮箱，``/dashboard`` 上还有一条指向 ``/?token=<seed>``
的入口（链接文本「开始试用 →」）。

关键对照（判定依据）：登出后**新建导航**访问 ``/dashboard`` ``/wallet``
``/settings`` ``/usage``，四条全部 303 到 ``/signin`` —— 会话确实已经没了，后退看到
的是**浏览器的页面快照**（bfcache / history 回放），不是会话还活着。

所以这里固定两层，且两层防的是不同的东西：

  1. ``Cache-Control: no-store`` —— 服务端声明「这一页不要留」。加在**唯一的渲染
     出口**（``gateway.user._render_with_csrf``）上，而不是逐页去写：逐页写等于把
     「哪些页面算登录态」交给每个人的记忆，下一个新页面就会再漏一次（CSRF 那次
     缺陷就是这么来的）。
  2. ``pageshow`` + ``event.persisted`` → 强制重新加载 —— 各浏览器对 no-store 的
     遵守程度不一：Firefox 严格（no-store 页不入 bfcache），Chrome 116+ 反过来
     允许 no-store 页进 bfcache（靠 cookie 变化触发驱逐）。第二层只在「本页确实
     是从快照恢复的」时才触发，所以不会给正常前进/后退加成本。

本文件不测浏览器行为（那是 no-store 与 pageshow 的语义，不是本仓库的代码），
只固定仓库这侧的两件事：响应头有没有、页面里有没有那半句兜底。
"""
from pathlib import Path
import re

import pytest
from test_memory_fixture_support import prepared_memory_off
from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from gateway import saas, user
from utils import configs, store

TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"

_EMAIL = "buyer@example.com"
_SEED = "seed-b4-0001"

# 登录态页面（B4 实测里被回放的那三页 + 同类页面）。
#   - /account /dashboard /settings /wallet 都直接渲染邮箱或 seed；
#   - /usage 渲染套餐与使用记录；
#   - /store /checkout 无个人信息，但同样是「登录才能打开」的表单页，跟着同一条
#     规则走（见 _render_with_csrf 的 docstring）。
_SIGNED_IN_PAGES = [
    "/account",
    "/dashboard",
    "/wallet",
    "/usage",
    "/settings",
    "/store",
    "/checkout?plan=plus-solo-1m",
]


@pytest.fixture(autouse=True)
def _templates_resolve_to_the_repo(monkeypatch):
    """conftest 把 cwd 挪进临时目录，模板 loader 用的是相对路径，这里钉成绝对路径。"""
    from app import templates
    monkeypatch.setattr(templates.env.loader, "searchpath", [str(TEMPLATES_DIR)])
    templates.env.cache.clear()


def _build_app():
    api = FastAPI()
    from app import app as website_app
    api.router.routes.extend(route for route in website_app.routes
        if getattr(route, "path", "").startswith("/website-assets/")
        and getattr(route, "path", "").endswith(".js"))
    api.add_api_route("/account", user.account_page, methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/dashboard", saas.dashboard_page, methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/wallet", saas.wallet_page, methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/usage", saas.usage_page, methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/settings", saas.settings_page, methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/store", saas.store_page, methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/checkout", saas.checkout_page, methods=["GET"], response_class=HTMLResponse)
    return api


@pytest.fixture
def signed_in(db):
    """一个真的登录着的用户：真 session cookie、真 user_auth 行。"""
    store.create_user_with_trial(
        _EMAIL, password_hash="synthetic", seed=_SEED, status="active",
        trial_tier="plus", trial_total=3,
    )
    # A purchasable account keeps the checkout success path in this cache test.
    store.upsert_account("synthetic-cache-check-account", plan_type="plus", status="healthy")
    prepared_memory_off("synthetic-cache-check-account")
    with TestClient(_build_app()) as c:
        c.cookies.set(configs.user_session_cookie, user._issue_session(_EMAIL))
        yield c


# ------------------------------------------------------------------ 1 · no-store

@pytest.mark.parametrize("path", _SIGNED_IN_PAGES)
def test_signed_in_pages_declare_they_must_not_be_stored(signed_in, path):
    response = signed_in.get(path)
    assert response.status_code == 200, (path, response.status_code)
    assert response.headers.get("cache-control") == "no-store", path


@pytest.mark.parametrize("path", _SIGNED_IN_PAGES)
def test_no_signed_in_page_is_marked_publicly_cacheable(signed_in, path):
    """反证：不是「顺手加了个头」，而是这一页确实没有可缓存的声明。"""
    response = signed_in.get(path)
    header = response.headers.get("cache-control", "").lower()
    assert "public" not in header
    assert "max-age=" not in header or "max-age=0" in header


def test_the_header_lands_on_any_page_rendered_by_the_helper(monkeypatch, db):
    """新页面只要走 _render_with_csrf，就自动落进 no-store。

    这条才是「下一个页面不会漏」的保证 —— 声明在唯一的渲染出口上，不在调用方。
    镜像页（``gateway.chatgpt._render_account_page``）不走本函数，它自己带着同一个头。
    """
    async def fresh_page(request: Request):
        # 上下文取自真实实现（settings.html 渲染账户与安全页，见 INTERFACE_DESIGN §3.6）；
        # 本用例只关心响应头，但页面仍要能正常渲染。
        return user._render_with_csrf(
            request, "settings.html",
            {"nav_active": "", **user.settings_context(request, _EMAIL)},
        )

    api = FastAPI()
    api.add_api_route("/fresh", fresh_page, methods=["GET"], response_class=HTMLResponse)
    with TestClient(api) as c:
        response = c.get("/fresh")
    assert response.status_code == 200
    assert response.headers.get("cache-control") == "no-store"


# ------------------------------------------- 2 · 会话确实没了（B4 的对照）

@pytest.mark.parametrize("path", ["/account", "/dashboard", "/wallet", "/usage", "/settings"])
def test_a_new_navigation_after_signout_lands_on_signin(signed_in, path):
    """登出后**新建导航**必须 303 到 /signin。

    这条是 B4 的对照：它一直是绿的（会话本来就没问题），记录在这里是为了说明
    「后退看到邮箱」不是会话还活着 —— 修缓存那一层，不能把这条改红。
    """
    signed_in.cookies.delete(configs.user_session_cookie)
    response = signed_in.get(path, follow_redirects=False)
    assert response.status_code == 303, (path, response.status_code)
    assert response.headers["location"].startswith("/signin")


# ------------------------------------------------- 3 · 从快照恢复时重新加载

@pytest.mark.parametrize("path", ["/account", "/dashboard", "/wallet", "/usage", "/settings"])
def test_pages_restored_from_a_snapshot_reload_themselves(signed_in, path):
    """页面里带着 pageshow 兜底（no-store 在 Chrome 上不足以保证不进 bfcache）。"""
    text = signed_in.get(path).text
    # The same bfcache guard can be loaded from the shared public script.
    for source in re.findall(r'<script\b[^>]*src=["\']([^"\']+)["\']', text):
        if source.startswith("/website-assets/"):
            asset = signed_in.get(source)
            assert asset.status_code == 200
            text += asset.text
    assert "pageshow" in text, path
    assert "event.persisted" in text, path
    assert "location.reload()" in text, path


def test_the_standalone_account_page_carries_the_guard_too(signed_in):
    """``/account`` 不继承 base.html，兜底脚本必须单独存在于它自己的模板里。"""
    text = (TEMPLATES_DIR / "account.html").read_text(encoding="utf-8")
    assert "pageshow" in text and "persisted" in text
    assert "{% extends" not in text, "若这个页面开始继承 base.html，就删掉这条断言"
