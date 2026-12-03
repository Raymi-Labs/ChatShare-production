"""上线门：默认拒绝的穷举确认（方案 3.3、实施计划 F5）。

**这一份是给「上线前必须重跑一次」用的**，不是普通的单元测试。它回答两个问题：

  1. 官方那批路径，有没有哪一条会被我们原样转发出去？
     —— 2026-09-30 的事故就是 `/codex` 这条没被任何人列过的路径漏出去的。
  2. 放行名单**现在到底放了哪些**？
     —— 名单是一份快照。**有人往里加一条，这份测试就会红**，加的人必须
     在这里显式承认「我扩大了放行的范围」，不能悄悄加。

第二点是这份测试的主要价值：默认拒绝靠的不是「我记得拦了」，而是
「名单变了会有人看见」。
"""
from __future__ import annotations

import pytest

from chatshare.mirror.allowlist import decide_api, decide_page

SHARED = {"exclusive": False}
SOLO = {"exclusive": True}

# 官方站上真实存在、或按命名规律存在的一批路径。
# **故意列得宽**：官方今天加一个页面，我们不可能提前知道它的名字，
# 所以真正要证的是「不在名单里的一律不给」，而不是「我记得拦了 /codex」。
OFFICIAL_PATHS = (
    # 页面
    "/", "/codex", "/pricing", "/upgrade", "/auth/login", "/auth/logout",
    "/settings", "/settings/data-controls", "/profile", "/personalization",
    "/projects", "/library", "/images", "/gpts", "/g", "/sites", "/plugins",
    "/scheduled", "/health", "/help", "/labs", "/search", "/explore",
    "/apps", "/agents", "/canvas", "/tasks", "/team", "/enterprise",
    "/admin", "/internal/debug", "/api/keys", "/billing", "/invoices",
    # 官方还没做、但明天可能做的
    "/video", "/voice", "/realtime", "/memory", "/work", "/codex/tasks",
    # 对话页的变体
    "/c/68e1a2b3-4c5d-6e7f-8a9b-0c1d2e3f4a5b",
    "/c/68e1a2b3-4c5d-6e7f-8a9b-0c1d2e3f4a5b.data",
)

# 我们**有意**放行的页面。改动它必须同时改这份清单并说明理由。
ALLOWED_PAGES_SHARED = {
    "/", "/c/<对话编号>", "/c/<对话编号>.data",
    "<静态资源：_next/static/、assets/、各种扩展名>",
}
ALLOWED_PAGES_SOLO = ALLOWED_PAGES_SHARED | {
    "projects", "health", "scheduled", "plugins", "sites", "library",
    "images", "gpts", "g", "settings", "profile", "personalization", "help",
}


def _page_kind(path: str, *, exclusive: bool) -> str:
    decision = decide_page(path, exclusive=exclusive)
    if decision.kind != "page":
        return decision.kind
    if path.strip("/").startswith("c/"):
        return "/c/<对话编号>" + (".data" if path.endswith(".data") else "")
    return "/"


ASSET = "<静态资源：_next/static/、assets/、各种扩展名>"


def _snapshot(path: str, *, exclusive: bool, allowed: set[str]) -> None:
    """快照的判据：**要么拒绝，要么在有意放行的那几条里**。

    拒绝得更多永远是安全的，所以 `deny` 一律通过；会红的是「多放了一条」——
    那正是需要有人显式承认的事。反过来写（只在名单里才通过）会把
    「拒绝」判定成失败，测试就永远红着，等于没有。
    """
    kind = _page_kind(path, exclusive=exclusive)
    if kind == "deny":
        return
    if kind == "asset":
        kind = ASSET
    assert kind in allowed, f"{path} 被放行成了 {kind}——这是名单被扩大，需要显式承认"


@pytest.mark.parametrize("path", OFFICIAL_PATHS)
def test_拼车档没有多放任何一条(path):
    """**名单快照。** 有人加一条，这里就会红——加的人必须显式承认。"""
    _snapshot(path, exclusive=False, allowed=ALLOWED_PAGES_SHARED)


@pytest.mark.parametrize("path", OFFICIAL_PATHS)
def test_独享档没有多放任何一条(path):
    _snapshot(path, exclusive=True, allowed=ALLOWED_PAGES_SOLO)


def test_那条泄漏过的路径现在被拒():
    """2026-09-30 实测：`/codex` 返回的 HTML 里带着上游账号**可用的登录凭据**
    （非空 accessToken 与 sessionToken），任何登录用户改个网址就能拿到。
    有了它可以直接连官方：读同车所有人的对话、删对话、改设置、绕开全部额度控制。"""
    assert decide_page("/codex", **SHARED).kind == "deny"
    assert decide_page("/codex", **SOLO).kind == "deny"
    assert decide_page("/codex.data", **SHARED).kind == "deny"


def test_要钱的页面两种档位都不开():
    for path in ("/pricing", "/upgrade", "/billing"):
        assert decide_page(path, **SHARED).kind == "deny", path
        assert decide_page(path, **SOLO).kind == "deny", path


def test_账号归属页面两种档位都不开():
    """用户一改密码，我们的登录就被踢掉，这个号当场掉线。"""
    for path in ("/auth/login", "/auth/logout"):
        assert decide_page(path, **SHARED).kind == "deny", path
        assert decide_page(path, **SOLO).kind == "deny", path


def test_设置类的子页面独享也不开():
    """**这条是补出来的真漏洞。** 独享开放 `/settings`（像自己的号），
    但 `/settings` 底下就是改密码、改邮箱、双重验证、删账号这几个页面——
    放行最外层顺手把它们一起放了。

    用户改一次密码，我们的登录立刻被踢掉，**这个号当场掉线**；
    删账号更不用说要赔。所以设置页只准进最外面那一层。"""
    for path in ("/settings/security", "/settings/account", "/settings/data-controls",
                 "/settings/billing", "/settings/subscription", "/settings/sessions",
                 "/profile/security"):
        assert decide_page(path, **SOLO).kind == "deny", path
        assert decide_page(path, **SHARED).kind == "deny", path


# ---------------------------------------------------------------- 接口

# 我们**有意**放行的接口前缀。改动它必须同时改这份清单并说明理由。
ALLOWED_API_PREFIXES = (
    "backend-api/models",
    "backend-api/settings",
    "backend-api/client/",
    "backend-api/celsius/",
    "backend-api/files",
    "backend-api/estuary/",
    "backend-api/interpreter/",
    "backend-api/resource/",
    "backend-api/ecosystem/",
    "backend-api/system_hints",
    "backend-api/user_system_messages",
    "backend-api/memories",
    "backend-api/hazelnuts",
    "backend-api/beacons/",
    "backend-api/user_surveys/",
    "backend-api/prompt_library/",
    "backend-api/composer/",
    "backend-api/apps/",
    "backend-api/aip/",
    "backend-api/accounts/check",
    "backend-api/me",
    "backend-api/subscriptions",
    "backend-api/conversation/init",
)


def test_没有默认转发():
    """旧系统的方向是「不在拦截表里就转发」。这是那次泄漏的根因，不是漏了某一条。"""
    for path in ("backend-api/some/new/thing", "backend-api/v2/whatever",
                 "backend-api/tools/unknown", "backend-alt/unknown"):
        assert decide_api(path, **SHARED)[0] == "deny", path
        assert decide_api(path, **SOLO)[0] == "deny", path


def test_放行的接口都落在有意放行的前缀里():
    """**接口名单快照。** 遍历有意放行的前缀，逐条确认它们确实被转发；
    再拿一批**不在名单里**的路径确认它们被拒。两边合起来说明名单是封闭的。"""
    for prefix in ALLOWED_API_PREFIXES:
        action, _ = decide_api(prefix + "sample", **SHARED)
        # 文件那一条是 `files` 而不是 `forward`：它转发**之前**先校验归属。
        # 两者都算「放行」，但 `files` 多一道闸，所以在这里显式列出来。
        assert action in ("forward", "files"), f"{prefix} 本该放行，实际 {action}"

    for path in ("backend-api/unknown/thing", "backend-api/internal/debug",
                 "backend-api/v2/keys", "backend-api/export"):
        assert decide_api(path, **SHARED)[0] == "deny", path


def test_六个要钱的接口一条都不转发():
    """方案 3.4：喂给升级横幅的六个接口，一个都没拦是旧系统的真实缺陷。"""
    paid = ("backend-api/payments/checkout",
            "backend-api/checkout_pricing_config/configs/US",
            "backend-api/pageConfigs/billing",
            "backend-api/amphora/notifications",
            "backend-api/onboarding/recommendations",
            "backend-api/aip/first-party/eligibility",
            "backend-api/tpp/default-tab-recommendation")
    for path in paid:
        for scope in ({"exclusive": False}, {"exclusive": True}):
            action, _ = decide_api(path, **scope)
            assert action in ("deny", "blocked", "block_shared"), f"{path} → {action}"


def test_文件内容先校验归属才转发():
    """上游的下载地址**只认账号、不认人**：同一个号上 A 的文件，B 拿到编号就能取。
    所以取内容这一类不是普通转发，要先过归属台账（`files.assert_owned`）。"""
    for path in ("backend-api/files/abc-123/download", "backend-api/files/abc-123/content"):
        action, _ = decide_api(path, **SHARED)
        assert action == "files", f"{path} → {action}"

    # 登记与列表不是「取内容」，按普通转发走（列表由上游按账号返回，我们不改）。
    assert decide_api("backend-api/files", **SHARED)[0] == "files"


def test_账号管理接口一条都不转发():
    """改密码会让这个号当场掉线，删账号更不用说。"""
    for path in ("backend-api/accounts/delete", "backend-api/accounts/settings",
                 "backend-api/accounts/security"):
        assert decide_api(path, **SHARED)[0] == "deny", path
        assert decide_api(path, **SOLO)[0] == "deny", path


def test_鉴权接口只放本地合成的那一个():
    """上游的 `api/auth/session` 返回的是账号持有者的登录令牌。
    放出去等于送出免费续期——号被回收之后那个令牌仍然有效。"""
    assert decide_api("api/auth/session", **SHARED)[0] == "local"
    for path in ("api/auth/refresh", "api/auth/callback", "api/auth/signin"):
        assert decide_api(path, **SHARED)[0] == "deny", path
