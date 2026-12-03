"""页面与接口的放行名单（方案 3.3）。

**方向是「默认拒绝」，不是「默认放行」。**

旧系统反过来做：收到路径先看在不在拦截表里，不在就原样转发。结果访问
`/codex` —— 一个谁都没列过的官方页面 —— 返回的 HTML 里带着上游账号的
可用登录凭据（2026-09-30 实测确认）。任何登录用户改个网址就能拿到。

根因不是「漏了 /codex」，是方向错了：官方今天加一个页面，明天就自动变成
我们的漏洞。**我们不可能穷举官方的所有路径。**

所以这里是放行表：列进去的才转发，其余一律 404（不是「此功能不开放」——
那等于告诉试探的人这里有东西）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

# ---------------------------------------------------------------- 页面

# 对话页：/c/<uuid>
_CONVERSATION = re.compile(r"^c/[0-9a-fA-F-]{36}$")

# 个人空间页：只有独享档开放（PRD Q54，2026-09-30 用户强化为「像自己的号」）
PERSONAL_PAGES = frozenset({
    "projects", "health", "scheduled", "plugins",
    "sites", "library", "images", "gpts", "g",
})

# 设置类页面：只有独享档开放
SETTINGS_PAGES = frozenset({"settings", "profile", "personalization", "help"})

# 设置类页面里**只准进最外面那一层**，子页面一律不开。
#
# 这一条是必须的：官方的 `/settings/security`（改密码、双重验证）、
# `/settings/account`（改邮箱）、`/settings/data-controls`（删账号）都在
# `/settings` 底下。放行 `/settings` 顺手就把它们一起放了——**用户改一次密码，
# 我们的登录立刻被踢掉，这个号当场掉线**（方案 3.3 点名要关的就是这几条）。
#
# 按「只准进第一层」处理，而不是列一张子页面黑名单：官方的设置项会不断增加，
# 黑名单漏一个就是一条新的掉线路径——和顶层那次泄漏是同一个错误。
ALLOWED_SETTINGS_SUBPATHS = frozenset({"settings.data", "settings"})

# 两个档位都关的页面：账号归属与安全（改密码会让这个号当场掉线）、要钱、Work
NEVER_PAGES = frozenset({"pricing", "upgrade", "auth", "login", "logout", "codex"})


def _normalize(path: str) -> str:
    """去掉首尾斜杠、**剥掉查询串**、剥掉 `.data` 后缀、把 backend-alt 归一到 backend-api。

    `.data` 是客户端路由的变体，必须和主路径受同一套名单约束——它返回的是
    JSON，一样可能带身份。在入口统一剥掉，后面所有判断就只需要认一种形状。

    **查询串也必须在这里剥掉**，理由不是「顺手」：官方前端在会话看起来不对时
    会自己跳到 `/?refresh_account=true` 重新加载，而带着查询串时这条路径匹配不上
    主页那条规则，于是被拒——**404、空正文**。前端拿不到页面，用户卡在一个
    什么都没有的页面上。实测就是这样：页面明明能正常打开，只要前端一决定刷新，
    整页就死了。

    剥掉查询串也顺带把「换个查询串绕过名单」这条路堵死：`/codex?x=1` 与
    `/codex` 是同一个判断。
    """
    normalized = path.split("?", 1)[0].split("#", 1)[0].strip("/")
    if normalized.endswith(".data"):
        normalized = normalized[:-5]
    return normalized.replace("backend-alt/", "backend-api/", 1)


def _page_of(path: str) -> str:
    return _normalize(path).split("/")[0]


@dataclass(frozen=True)
class PageDecision:
    kind: Literal["page", "asset", "deny"]
    path: str
    reason: str = ""


# 官方前端的构建产物。**它们不含账号身份**——同一份字节发给所有人，
# 老系统那个 332MB 的内容哈希缓存就是这么来的。所以这一类可以缓存、
# 可以交给 Nginx 直接发（方案 6.4）。
#
# 注意区分：`/backend-api/...` 的应答是**按账号**的，绝不能缓存；
# 这里是静态构建产物，全局一份。
ASSET_PREFIXES = (
    "_next/static/",
    "_next/image",
    "_next/asset",
    "assets/",
    "cdn/",
    "favicon",
    "apple-touch-icon",
    "manifest.json",
    "robots.txt",
    "opengraph-image",
    "twitter-image",
    "icon.svg",
    "logo.svg",
)
ASSET_SUFFIXES = (
    ".js", ".mjs", ".css", ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp", ".avif", ".ico",
    ".mp3", ".mp4", ".webm", ".wasm", ".json.map",
)


def decide_asset(path: str) -> bool:
    """是不是官方前端的静态构建产物。

    只认清单里的前缀或扩展名。**不认「看起来像文件」**——`/c/xxx.data`
    也带点号，它是按账号的。
    """
    normalized = _normalize(path)
    if any(normalized.startswith(prefix) for prefix in ASSET_PREFIXES):
        return True
    return any(normalized.endswith(suffix) for suffix in ASSET_SUFFIXES)


def decide_page(path: str, *, exclusive: bool) -> PageDecision:
    """判断一个页面路径该不该转发。

    只有这里说 `page` 或 `asset`，才会去取内容。
    """
    normalized = _normalize(path)
    if not normalized:                       # 主聊天页
        return PageDecision("page", "/")

    if _page_of(path) in NEVER_PAGES:
        return PageDecision("deny", path, "该入口不开放")

    if _CONVERSATION.match(normalized):      # 打开一个对话
        return PageDecision("page", path)

    if decide_asset(normalized):
        return PageDecision("asset", path)

    # 设置页只准进最外面那一层（见 ALLOWED_SETTINGS_SUBPATHS 的注释）。
    # 判定放在资产之后：`/settings/...` 底下如果真有静态资源，按资源走。
    if "/" in normalized and _page_of(path) in SETTINGS_PAGES:
        if normalized not in ALLOWED_SETTINGS_SUBPATHS:
            return PageDecision("deny", path, "账号与安全设置不开放")

    if not exclusive:                        # 拼车：设置与个人空间一律关闭
        return PageDecision("deny", path, "拼车账号不开放该页面，独享可用")

    if _page_of(path) in PERSONAL_PAGES or _page_of(path) in SETTINGS_PAGES:
        return PageDecision("page", path)

    return PageDecision("deny", path, "不在放行名单里")


# ---------------------------------------------------------------- 接口

# 接口的处理方式。每一种都是明确列出的，不做「默认转发」。
ApiAction = Literal["forward", "local", "block_shared", "blocked", "deny", "files"]


@dataclass(frozen=True)
class ApiRule:
    """一条接口规则。

    action:
      forward       转发给上游（按 identity 规则投影身份）
      local         本地应答，不访问上游
      block_shared  拼车档返回明确说明；独享转发。用于「个人空间」这类功能
      blocked       两种档位都返回「此功能不包含在服务中」。用于「要钱」的接口——
                    规则是「凡是要求用户向官方付费的内容都不出现在我们的页面里」，
                    与几个人共用这个号无关，所以独享也一样拦
      files         转发，但**先过文件归属校验**（见下面 file_id_of）
      deny          一律拒绝，不给任何说明
    identity:
      scrub         清掉身份字段（拼车档默认）
      tokens_only   只清凭据字段，保留身份显示（独享档）

    没有「凭据也不清」的档位：号会被回收再分配，上一任手里的令牌能让下一任的
    对话被读到。所以两种档位都清凭据，差别只在遮不遮身份。
    """

    action: ApiAction
    identity: Literal["scrub", "tokens_only"] = "scrub"
    note: str = ""


# 前缀规则，长的优先匹配。
_API_RULES: tuple[tuple[str, ApiRule], ...] = (
    # --- 本地应答：这些数据我们自己的账本更准，且不该把整车的列表转出去 ---
    ("backend-api/conversations", ApiRule("local", note="历史列表来自本站台账")),
    ("backend-api/chatshare", ApiRule("local", note="本站自有接口")),
    ("backend-api/pins", ApiRule("local", note="置顶属于账号，不属于共享用户")),
    ("ces/", ApiRule("local", note="遥测，不外发")),
    ("backend-api/accounts/check", ApiRule("forward", "scrub", "决定界面能力，需真实数据")),
    ("backend-api/me", ApiRule("forward", "scrub", "保留 email_domain_type 等业务元数据")),
    ("backend-api/subscriptions", ApiRule("forward", "scrub", "只取订阅状态字段")),

    # --- 会话与鉴权 ---
    ("api/auth/session", ApiRule("local", note="本地合成会话，不下发上游令牌")),
    ("api/auth/", ApiRule("deny", note="除 session 外的鉴权接口一律不给")),

    # --- 文件：转发之前先校验这个文件是不是他的 ---
    #
    # 上游的文件下载地址**只认账号、不认人**。同一个号上用户 A 的文件，
    # 用户 B 拿到编号就能取。所以这一条不能按普通转发处理。
    #
    # 注意上传那一条（`POST backend-api/files`）也走这里：它返回的是**带签名的
    # 可写地址**，交给用户等于让他绕过我们往这个共享账号里塞东西。详见
    # `proxy` 里对 upload_url 的处理。
    ("backend-api/files", ApiRule("files", note="按归属校验后再转发")),

    # --- 生成与准备：走专用链路，不在这里转发 ---
    ("backend-api/conversation/init", ApiRule("forward", "scrub", "顺带投影研究额度")),
    ("backend-api/sentinel/", ApiRule("local", note="服务端算 sentinel")),
    ("backend-api/f/conversation", ApiRule("deny", note="由生成链路专门处理")),
    ("backend-api/conversation", ApiRule("deny", note="由生成链路专门处理")),

    # --- 要钱的（方案 3.4）---
    # 这六个是喂给升级横幅的数据源。挡的页面路径挡不住它们，所以在这里挡。
    #
    # 有两条的 base 不确定（方案里只记了尾部）：`pageConfigs/billing` 和
    # `tpp/default-tab-recommendation`。不确定就把两种写法都列上——
    # 漏掉一条的代价是用户看到官方的价目表，多列一条的代价只是拦多了。
    ("backend-api/payments", ApiRule("deny")),
    ("backend-api/checkout_pricing_config", ApiRule("blocked", note="升级横幅的价格来源")),
    ("backend-api/pageConfigs/billing", ApiRule("blocked")),
    ("pageConfigs/billing", ApiRule("blocked")),
    ("backend-api/amphora/notifications", ApiRule("blocked", note="官方常用来推促销")),
    ("backend-api/onboarding/recommendations", ApiRule("blocked")),
    ("backend-api/aip/first-party/eligibility", ApiRule("blocked", note="决定是否显示升级入口")),
    ("backend-api/tpp/default-tab-recommendation", ApiRule("blocked")),
    ("tpp/default-tab-recommendation", ApiRule("blocked")),

    # --- 拼车关闭的个人空间（独享放行）---
    ("backend-api/gizmos", ApiRule("block_shared")),
    ("public-api/gizmos", ApiRule("block_shared")),
    ("backend-api/projects", ApiRule("block_shared")),
    ("backend-api/health", ApiRule("block_shared")),
    ("backend-api/tasks", ApiRule("block_shared")),
    ("backend-api/schedules", ApiRule("block_shared")),
    ("backend-api/plugins", ApiRule("block_shared")),
    ("backend-api/connectors", ApiRule("block_shared")),
    ("backend-api/websites", ApiRule("block_shared")),
    ("backend-api/library", ApiRule("block_shared")),
    ("backend-api/files/library", ApiRule("block_shared")),
    ("backend-api/my/recent/uploaded_images", ApiRule("block_shared")),
    ("backend-api/aip/connectors", ApiRule("block_shared")),

    # --- 账号归属与安全：两种档位都不给（改密码会让这个号当场掉线）---
    ("backend-api/accounts/", ApiRule("deny", note="账号管理属于运营方")),
)

# 明确允许转发的普通接口（不在上面规则里的，落到这里判定）
_FORWARD_PREFIXES = (
    "backend-api/models",
    "backend-api/settings",
    "backend-api/client/",
    "backend-api/celsius/",
    "backend-api/estuary/",
    "backend-api/interpreter/",
    "backend-api/resource/",
    "backend-api/ecosystem/",
    "backend-api/conversation/",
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
)


def decide_api(path: str, *, exclusive: bool) -> tuple[ApiAction, ApiRule]:
    """判断一个接口路径怎么处理。默认是 deny。"""
    normalized = _normalize(path)

    for prefix, rule in _API_RULES:
        if normalized == prefix.rstrip("/") or normalized.startswith(prefix):
            if rule.action == "block_shared" and exclusive:
                # 独享：这个功能对用户开放，身份也照显（方案 3.3）
                return "forward", ApiRule("forward", "tokens_only", rule.note)
            return rule.action, rule

    for prefix in _FORWARD_PREFIXES:
        if normalized.startswith(prefix):
            return "forward", ApiRule("forward", "scrub")

    return "deny", ApiRule("deny", note="不在放行名单里")


# 文件接口里哪一段是文件编号。
#
# 上游的文件路径形状是 `backend-api/files/<编号>/download` 与 `.../content`。
# 编号本身可能是带前缀的（`file-service://xxx`），所以按「files/ 之后、
# 下一个斜杠之前」取，而不是按字符集猜。
_FILE_ID = re.compile(r"^backend-api/files/([^/]+)")


def file_id_of(path: str) -> str | None:
    """这个路径在取哪一个文件的内容。不是文件内容路径就返回 None。

    只认 `/download` 与 `/content` 这两类**取内容**的路径：
    `POST backend-api/files`（登记）与 `GET backend-api/files`（列表）
    不在此列——列表由上游按账号返回，我们不改它，但**内容**必须校验。
    """
    match = _FILE_ID.match(_normalize(path))
    if match is None:
        return None
    tail = _normalize(path)[match.end():].strip("/")
    return match.group(1) if tail in ("download", "content") else None
