"""Which parts of the upstream a passenger may reach.

A whitelist, and the default is **deny**: anything not named here is answered by
the mirror itself with a 403 and never reaches upstream. That is the whole point
— the UI layer can be walked around with devtools, this cannot, because the
browser holds only a stand-in token (see `screen.py`).

**Reads are wide, writes are narrow.** That is not a compromise, it is where the
danger actually is. Sending a message, uploading an attachment and rendering the
sidebar are reads-or-writes we want; creating a public share link, clearing every
conversation, exporting the account and rewriting the owner's settings are all
writes, and they are the ones that cannot be taken back. A read costs nothing we
are not already showing — identity is transparent here on purpose (see
`screen.py`) — while a write is what makes one passenger's action another
passenger's problem.

So a path can be readable and not writable: `GET /settings/user` renders the
page, `PATCH /settings/user` rewrites the owner's account, and only the first is
in the table below. Which also means the page never has to be *told* it is
missing something it can read.

One policy, three consumers, so they cannot drift apart:

  * the **wall** — `match()` decides per request whether anything is forwarded;
  * the **courtesy layer** — `allowed_tools` feeds the filter applied to
    `/backend-api/models`, so the frontend is not told to offer what the wall
    would refuse;
  * the **denial log** — `app._refused` writes one line per refused request, and
    that line is the queue for classifying whatever upstream ships next.

Every pattern below was *measured* — first from a real browser session whose
endpoint groups are in `notes/v3-2-interactions.md`, then from the denial log of
a real page load. Guessing at upstream's paths produces a wall with a hole in it
and a page that breaks somewhere unrelated.

**For the plan after this one.** Plus and Pro render a different page: a model
picker appears, extra tools are offered, the endpoint set shifts. That is why
this is a table keyed by plan rather than a pile of constants — a new plan is a
new row. Until a row exists an unknown plan gets the free one and says so in the
log, which is the safe direction to be wrong in.
"""
from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field, replace

log = logging.getLogger("mirror.policy")

SAFE_METHODS = frozenset({"GET", "HEAD"})

# Generated-file preview actions, shared by all plans and by the CSS/JS guard.
# Exact labels keep unrelated menus closed; do not infer permission from a file
# extension or broaden backend resource authorization. See the download incident
# note and generated_file_menu.browser.cjs when upstream adds an export format.
GENERATED_FILE_DOWNLOAD_ACTIONS = (
    "原始文件", "Original file", "CSV",
    "Word （DOCX）", "Word (DOCX)",
    "PowerPoint （PPTX）", "PowerPoint (PPTX)",
    "Excel （XLSX）", "Excel (XLSX)",
    "HTML", "PDF", "PNG",
)


def _matches(pattern: str, path: str) -> bool:
    """A pattern ending in `/` is a prefix that stops at a path boundary; a pattern
    ending in `*` is a raw prefix; anything else must match exactly.

    The trailing slash is load-bearing, not cosmetic: `backend-api/me` as a
    prefix would also admit `backend-api/memories`.

    `*` exists for the one shape a boundary cannot express: a path whose **id** is
    part of it (`backend-api/files/file_…/simple` — upstream's file ids all begin
    with `file_`, measured from the logs). It is spelled `*` rather than left as a
    bare prefix on purpose, so that the general rule stays "exact, or a prefix
    that respects a boundary" and a raw prefix has to be written down as one.
    """
    if pattern.endswith("/"):
        return path.startswith(pattern)
    if pattern.endswith("*"):
        return path.startswith(pattern[:-1])
    return path == pattern


@dataclass(frozen=True)
class Shown:
    """A block that stays at full colour but takes no interaction.

    The third state, and it exists because the other two both said the wrong
    thing about the same element. The account's own name and avatar in the
    sidebar are not a feature a passenger might reach for — they are a statement
    that the account is there and working. `Closed` dimmed it, which reads as
    "broken" rather than "not yours"; leaving it open invited a click into a
    settings dialog this plan does not include.

    Asked for in exactly those terms: "我希望我们左下角的头像，包括名称那一部分亮起
    来。但是亮起来归亮起来，不能点…代表这个账号是活着的，但不能有任何有效的交互，
    做一个信息展示就可以。"

    So: `pointer-events: none` without the `opacity` — full colour, no hover, no
    click, no keyboard landing. No note either, because a tooltip that cannot be
    hovered is never read, and there is nothing here to decline.
    """

    note: str
    css: tuple[str, ...]


@dataclass(frozen=True)
class Removed:
    """A block of the interface that should not be there at all.

    Distinct from `Closed`, which dims a control and explains itself. Some things
    are not controls a passenger might reach for but whole promotional blocks,
    and dimming one leaves a grey slab where an explanation would be addressed to
    nobody: the passenger did not ask for it and there is nothing to decline.

    Measured, on the four suggestion cards under the composer — "最好是直接就给清
    理掉，然后那个位置换成空的". Dimming was not enough for a second reason too:
    merely *hovering* a card fired `backend-api/f/conversation/prepare`, so the
    block reached upstream on its own, without anybody clicking. `pointer-events:
    none` would have stopped the click and left that prefetch, because the app
    starts it from a React handler on a parent. `display: none` removes the
    element, so there is nothing to hover.
    """

    note: str
    css: tuple[str, ...]


@dataclass(frozen=True)
class Closed:
    """One feature the interface must not offer, and how to close it.

    `css` is preferred: a stylesheet matches as elements appear, so there is no
    first-paint gap and no per-render pass — which is the difference between one
    batch of dimmed controls and four. `labels` and `within` are the fallback for
    controls with nothing stable to select.

    The note is what a dimmed control says when asked. It lives here, with the
    paths it belongs to, so closing something and explaining it stay one edit.
    """

    note: str
    css: tuple[str, ...] = ()
    labels: tuple[str, ...] = ()
    within: tuple[str, ...] = ()


@dataclass(frozen=True)
class Scope:
    """A region of the interface where only the named controls may be used.

    The wall is a whitelist, and that is exactly why it holds: a path nobody named
    is refused, including paths that do not exist yet. The courtesy layer was the
    *other* kind of list — things to close — and a list of things to close can only
    contain what somebody remembered to write on it.

    Measured, and this is the whole reason this class exists: the top bar's `工作`
    and the header's `升级` were both live and neither was on that list. Neither
    makes a request either. A client-side toggle and a client-side dialog need no
    server at all, so the wall had nothing to refuse — which means that for this
    entire class of surface **the courtesy layer is the only enforcement point
    there is**, and a remembered list is not good enough to be one.

    So these regions get the wall's rule instead: everything interactive inside is
    closed, and `allow` names the exceptions. A control upstream ships tomorrow is
    closed until somebody decides about it.
    """

    css: str
    allow: tuple[str, ...] = ()
    note: str = ""
    # Selectors that stay usable, expressed so a **stylesheet** can exempt them.
    # Needed because the stylesheet closes the whole region before the first
    # paint, and anything reopened later by the script is briefly grey — which is
    # the same first-paint problem this layer exists to avoid, only inverted. A
    # link has an `href`, and CSS can say "not this one".
    allow_css: tuple[str, ...] = ()
    # Which interactive elements the inversion covers. Per scope, because the
    # sidebar's links are the ones upstream adds destinations to, while its
    # buttons include a conversation's own options menu — which is labelled by
    # the conversation and cannot be on any fixed list.
    items: tuple[str, ...] = ()
    # Whether the container is itself a control. Normally a region is a box
    # around controls, but it can *be* one: measured on the mode switcher, a
    # `radiogroup` with `tabindex=0`, `cursor:pointer` and `touch-pan-y` whose
    # box is twice the width of the radio inside it. Closing only the descendants
    # left it catching clicks, and clicking 聊天 switched to 工作. Off by default
    # — closing a container closes everything inside it, which for the sidebar
    # would be the whole sidebar.
    closes_itself: bool = False


@dataclass(frozen=True)
class ModeSwitch:
    """The Chat/Work surface switcher, and why it is not a `Scope`.

    A `Scope` closes a region and names the controls that stay open. That is the
    wrong rule here for the reason the region was added in the first place: the
    switcher's **container** is itself a control. Measured: it is
    `role="radiogroup"`/`role="group"` with `tabindex=0`, `cursor:pointer` and
    `touch-pan-y`, and its box is `[757, 8, 216, 36]` while 聊天's radio is
    `[757, 8, 108, 36]`. A pointer-down anywhere in that box starts the app's
    own drag gesture, which switches to 工作 even when the pointer landed on
    聊天 — a real click on 聊天's centre measured `聊天=false 工作=true` with the
    surface cookie flipped to `work`.

    Closing the whole control removed the only way to pick a surface, which is
    only right while Work is unavailable. Now that both surfaces are reachable,
    the container's own **hit area** is what has to go, not the control:

      * the container gets `pointer-events: none`, so its padding/gap is not a
        target and a click there cannot toggle the surface;
      * the child radios/buttons get `pointer-events: auto` back (`pointer-events`
        is inherited), so 聊天 and 工作 are both clickable;
      * `guard.py` stops the container's `pointerdown`/`mousedown` before the app
        captures it — the drag gesture dies, while the ordinary `click` still
        reaches the radio the passenger chose.

    Two builds, measured on the same account within the hour, plus the English
    defaultMessage, so all three containers are named:

        role="radiogroup"  aria-label="选择聊天界面"   children role="radio"
        role="group"       aria-label="撰写器模式"     children aria-pressed
        role="group"       aria-label="Composer mode"  children aria-pressed
    """

    css: str
    items: tuple[str, ...] = ()


@dataclass(frozen=True)
class Policy:
    """What one plan may reach."""

    plan: str
    # feature name -> path patterns, for requests that change nothing.
    reads: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # feature name -> path patterns, for requests allowed to use any method.
    # Anything named here is readable too.
    writes: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Tool ids the frontend may offer. A whitelist like everything else: a tool
    # upstream adds later is dropped until somebody decides about it.
    tools: frozenset[str] | None = frozenset()
    account_wide: bool = False
    # 在公益站上，这个号的历史是否对所有乘客可见（产品承诺，不是权限放宽）。
    #
    # 合并号池之后，公益会借到商业的号。那些号上有**付费用户的对话**；如果
    # 公益镜像仍按站点级开关（`settings.public_benefit`）把历史全开，免费用户
    # 就能翻到别人的付费对话。所以"历史共享"必须跟着**号**走，而不是跟着站走。
    #
    # 默认 True 是刻意的：现有公益号不带 `pool_policy`（按 `legacy` 处理），
    # 它们今天就是共享的，默认 False 会在上线瞬间让所有人的侧边栏变空。
    public_history: bool = True
    # Features the interface must not offer. One entry per feature, carrying both
    # the structural selector (preferred) and the labels the script falls back to,
    # so the courtesy layer has exactly one thing to read.
    closed: tuple[Closed, ...] = ()
    # Regions where the rule is inverted: closed unless named. `closed` above is
    # still what explains a control that somebody has looked at; this is what
    # catches the ones nobody has.
    scopes: tuple[Scope, ...] = ()
    # Blocks taken out of the page entirely rather than dimmed. See `Removed`:
    # dimming leaves a grey slab, and it does not stop a block that reaches
    # upstream on hover.
    removed: tuple[Removed, ...] = ()
    # Blocks left at full colour but inert. See `Shown`.
    shown: tuple[Shown, ...] = ()
    # The surface switcher. Not a `Scope`: its container is itself a control,
    # and closing the whole thing is what made 聊天 unusable. See `ModeSwitch`.
    switches: tuple[ModeSwitch, ...] = ()

    def _find(self, table: dict[str, tuple[str, ...]], path: str) -> str | None:
        for feature, patterns in table.items():
            for pattern in patterns:
                if _matches(pattern, path):
                    return feature
        return None

    def match(self, path: str, method: str) -> str | None:
        """The feature this request belongs to, or None — which means refused."""
        if self.account_wide and exclusive_restricted(path, method):
            return None
        # The web client requests image previews with POST (observed 2026-11-15).
        # Allow only this action, not arbitrary writes under files/<id>; the
        # existing per-seat resource guard still checks ownership of the file id.
        # Ported from public mirror-mvp policy.py:232-237.
        if method.upper() == 'POST' and re.fullmatch(
                r'backend-api/files/file[-_][A-Za-z0-9_-]{1,123}/image_safety_preview', path):
            return '图片安全预览'
        if method.upper() in SAFE_METHODS:
            return self._find(self.reads, path) or self._find(self.writes, path)
        return self._find(self.writes, path)

    def is_models_path(self, path: str) -> bool:
        return path in ("backend-api/models", "backend-api/models/config")


# The SPA's own page routes, in every spelling it uses. A pattern ending in `/`
# is a prefix and one that does not is exact, so `images/` alone misses the
# sidebar's own link, which is `/images` — measured: that URL answered with this
# mirror's own refusal, which is how a reload of a page that "opens fine" turns
# into a wall of JSON. All the forms, generated rather than typed, so a new route
# cannot arrive with only part of itself.
#
# The third form is the router's own data request, and it is a different shape
# from the other two: navigating to a route on the client asks for
# `images.data?_routes=routes%2F%28%24lang%29.images._index`, the route module's
# loader data rather than the shell. Measured: without it, clicking 图像 in the
# sidebar answers 403 from this mirror and the route renders "Content failed to
# load" — the same symptom as a broken backend, from a path nobody had looked at.
#
# The shells are served for every route, because they are all the same shell. The
# **data** is only served for the routes this plan actually offers: a page whose
# entry is closed does not need its loader, and opening it anyway was a widening
# nothing asked for. Conversation pages need no entry here — `c/` and `g/` are
# prefixes, so `c/<id>.data` is already covered.
# Links into a passenger's own conversations. They are never closed by a region
# rule, and they are the reason the exemption has to be a selector: a
# conversation is called whatever its author called it.
USER_CONTENT_CSS = 'a[href^="/c/"],a[href^="/g/"],a[href^="/share/"]'

# The controls *inside* a passenger's own row, which are a separate selector for a
# measured reason: a conversation row is itself the link
# (`a.__menu-item[href="/c/…"]`), and its pin and options buttons are nested two
# levels down inside it. A region rule that only exempts the link closes them,
# and a passenger who cannot pin, rename or delete their own chat cannot manage
# their own chats at all — which the first version of the sidebar rule did.
#
# Exempted in the stylesheet rather than reopened by the script, so there is no
# frame in which they are grey. `:not()` takes a complex selector, which is what
# makes "a descendant of a conversation link" expressible as a rule.
USER_CONTENT_WITHIN_CSS = ('a[href^="/c/"] *,a[href^="/g/"] *,'
                           'a[href^="/share/"] *')

# **The surface is the app's own choice, and the mirror no longer makes it.**
#
# It used to send `oai-chat-surface-mode=chat` on every document. That was the
# right answer while Work was closed — a browser already holding `work` kept
# landing there, and the switcher was greyed beside it. Now that both surfaces
# are reachable, forcing `chat` is what breaks the feature: the app writes this
# cookie itself when the passenger toggles (measured: toggling issues **zero
# requests**, the app reads the cookie while booting and clears it afterwards),
# so a forced `chat` on every document means 工作 never survives a reload.
#
# The measured default is 聊天: Work boots **only** when this cookie's value is
# `work`. A first-time visitor therefore has no cookie, the app's own default
# applies, and it is 聊天. Both surfaces are then reachable through the switcher
# (`ModeSwitch`), which is the requirement. If upstream ever changes its default
# to Work, the fix is to set `chat` once on the document that has no such cookie
# — not to force it on every document as before.

# The page routes this plan actually offers. Everything else in the list below is
# served as a shell and nothing more — the entry is closed in the interface, so
# the loader data behind it is not ours to hand out.
#
# Work is offered now (the switcher makes it reachable), so its loader data is
# part of the surface. Codex stays closed: its shell is served, but the entry is
# closed and its APIs are refused.
_OFFERED_ROUTES = ("images", "work")

_PAGE_ROUTES = tuple(
    form
    for route in ("c", "g", "share", "settings", "library",
                  "images", "projects", "search", "codex", "work")
    for form in (route, route + "/")
) + tuple(route + ".data" for route in _OFFERED_ROUTES)

# **The upstream's own static bundle, and it is served without a pass.**
#
# Not a policy decision — a measured one. A pass cookie makes the response
# uncacheable at the edge, and Cloudflare therefore went to OVH for all 4.4 MB of
# this on every page load: measured `cf-cache-status: MISS` on all 17 files,
# 7.4 seconds serially, which is the bulk of "entering the chat takes 3-4
# seconds". Changing that one fact is worth more than every microsecond in this
# process.
#
# Nothing is given away by it: these are the upstream's own public files, the
# names are content hashes, and the bytes are identical for every seat and every
# plan — a bundle change is a new URL, which is why they can be cached forever
# rather than for a while. Seat-scoped answers are unaffected: they travel under
# other paths and keep their `no-store`.
#
# Same list as `_STATIC` below minus the ones a browser fetches by name.
PUBLIC_ASSETS = ("cdn/", "_next/", "assets/",
                 "unauth-mweb/assets/", "unauth-mweb/scripts/")

# The account's own page, the assets it pulls, and the root-level files it names
# individually — a prefix there would have admitted every path on the site
# starting with the same letter.
_STATIC = (
    "", "cdn/", "_next/", "assets/",
    # The upstream's **signed-out** bundle. When an account is soft-limited the
    # page comes back anonymous and names these paths instead of the usual
    # `assets/` ones; denying them left the page as unstyled HTML (measured
    # 2026-10-18: six 403s, zero CSS/JS). They are public, content-hashed files
    # with no account data — the page itself stays the upstream's anon shell.
    "unauth-mweb/assets/", "unauth-mweb/scripts/",
    "favicon.ico", "favicon.svg", "manifest.json", "robots.txt",
    # A browser asks for these on its own on some platforms. Denying them does
    # not hide anything — upstream answers 404 either way — it just puts this
    # mirror's refusals in the log next to the ones that matter.
    "apple-touch-icon.png", "apple-touch-icon-precomposed.png",
)

FREE = Policy(
    plan="free",
    reads={
        "页面与静态资源": _STATIC,
        # The SPA's own routes. They all answer with the same shell that `/` does —
        # the account data lives behind `/backend-api/*`, which is gated separately
        # — so allowing them adds no exposure that the root page had not already
        # given. Missing them is not cosmetic: a conversation URL is what a reload,
        # a bookmark or a shared link lands on, and a shell that answers 403 is a
        # page that does not come back.
        "页面路由（同一份外壳）": _PAGE_ROUTES,
        # Cloudflare's own challenge machinery, and the sentinel SDK the
        # anti-automation handshake loads. Denying either turns a solvable
        # challenge into a blank one. Note the two sentinel namespaces are
        # different things: this one is the script, `backend-api/sentinel/` is the
        # handshake it performs.
        "风控脚本": ("cdn-cgi/", "sentinel/"),
        # Exactly one auth endpoint: the profile menu's "log out" is not a feature
        # we offer, and `api/auth/` as a prefix would hand it over.
        "登录态": ("api/auth/session",),
        # What the page asks before it will render a logged-in shell.
        "引导与账号状态": (
            "backend-api/user_granular_consent",
            "backend-api/accounts/optimized/check",
            "backend-api/accounts/check/",
            "backend-api/me",
            "backend-api/user_segments",
            "backend-api/user_segments/",
            "backend-api/user_system_messages",
            "backend-api/profiles/me",
            "backend-api/amphora/",
            "backend-api/pageConfigs/",
            "backend-api/wham/",
            # Measured, both of them, and both were missed on the first pass: the
            # frontend opens a conversation through the *plural* path with an id
            # (`conversations/<id>`, distinct from the singular family that carries
            # send and stream), and the page pulls `estuary/content` before it will
            # render. A refusal here is a conversation that does not open.
            "backend-api/estuary/",
            "backend-api/conversations/",
            # The client's own interface strings. This is the other half of the
            # language: the shell arrives translated, but the parts the SPA renders
            # afterwards come from here. Refusing it does not produce an error, it
            # produces English — or raw keys — in the middle of a Chinese page.
            "backend-api/client/strings",
        ),
        # Readable, deliberately not writable: the settings dialog and the profile
        # are how the owner's account is changed, and that is a write.
        "账号设置（只读）": ("backend-api/settings/", "backend-api/prompt_library/"),
        "会话读取": ("backend-api/conversation/", "backend-api/conversations"),
        "置顶与提示": ("backend-api/pins", "backend-api/pins/", "backend-api/system_hints"),
        # The sidebar's own lists. Browsing them costs nothing that identity being
        # transparent has not already given away; *acting* is what is closed.
        "侧栏列表（只读）": (
            "backend-api/projects",
            "backend-api/projects/",
            "backend-api/gizmos/",
            "backend-api/ps/plugins/installed",
            "backend-api/aip/",
            "backend-api/apps/",
            # The frontend ignores failures here anyway; letting them through keeps
            # our traffic looking like the client it claims to be.
            "backend-api/celsius/",
            # Asked for on every page load, and it is a read.
            "backend-api/tpp/",
        ),
        # Work 的账号级能力。两者都只放行**读**：挂载文件库是按内容 id
        # `library` 判给号主席位的（见 `SEAT_RULES` 的 `files/` 一条），自动化
        # 列表按 `owner` 规则裁剪。两个都不是"打开某个席位"，而是"这个号自己
        # 的东西"。
        "Work 账号级读取": (
            "backend-api/files/library",
            "backend-api/files/library/",
            "backend-api/automations",
            "backend-api/automations/",
        ),
        "生图与最近生成": ("backend-api/my/recent/",),
        "附件下载": ("backend-api/files/download/",),
        # 读回**一个文件本身**：`files/<id>/simple` 之类。实测（2026-10-16）上传成功
        # 之后页面就取它，而它被拒——于是刚传上去的文件在界面上读不回来。
        #
        # 形状只能写成 `files/file_*`：上游的文件 id 一律 `file_` 开头（日志里量的）。
        # `files/library/…` 现在是**单独的**一条（见"Work 账号级读取"），不靠这个
        # 前缀放行；它按内容 id `library` 判给号主席位，其他席位由
        # `authorize_resources` 拒掉，所以 `files/` 这个宽前缀仍然不进来。
        "附件读回": ("backend-api/files/file_*",),
        "深度研究组件": (
            "backend-api/ps/plugins/canonical-app/",
            "backend-api/spaces/",
        ),
        "模型与工具表": ("backend-api/models",),
        # Readable, and trimmed on the way back for anybody but the owner — see
        # the `trim` rule in the seat table. It used to be refused outright, and
        # the refusal was visible: the app renders it as a failed subscription.
        "订阅（只读，按席位裁剪）": ("backend-api/subscriptions",),
        # Background reads the frontend makes on every page, none of which looked
        # like it was waiting on anything — and one of them is fatal. Measured on
        # the deployed host: the images route aborts with "Content failed to load"
        # and zero images, and the only failures in the console are five 403s from
        # this mirror, all of them reads. Which of the five actually kills the route
        # was not worth pinning down: they are all reads, and the rule this table is
        # built on is that reads are wide. Closing the feature happens in the
        # courtesy layer, where it does not take the page down with it.
        "前端后台读取": (
            "backend-api/tasks",
            "backend-api/tasks/",
            "backend-api/user_surveys/",
            "backend-api/checkout_pricing_config/",
            "backend-api/calpico/",
            "backend-api/accounts/backfill_workspace_owner_domains",
            # 打开生态应用时页面先问一次站点访问表（GET，只读）。实测 2026-10-18：
            # 被拒时组件区停在「无法打开 应用」。
            "backend-api/codex/sites/access",
        ),
    },
    writes={
        # `f/` is the frontend's own conversation surface: send, prepare, and
        # whatever else rides with them. Measured as one family.
        "发消息（流式）": ("backend-api/f/",),
        # The anti-automation handshake the send path requires. Without it the page
        # can send nothing at all.
        "风控握手": ("backend-api/sentinel/",),
        # Rename, pin, archive, delete — all on a conversation that belongs to the
        # passenger it came from (V3-3 keeps them apart).
        "会话改动": ("backend-api/conversation/", "backend-api/stop_conversation"),
        # `backend-api/files` exactly is the upload handshake; `files/library/…` is
        # the account-wide library and is not here at all — a prefix would have
        # admitted it.
        #
        # `process_upload_stream` is the step after the browser's PUT, the one
        # that tells upstream the bytes are there. Measured on 2026-10-14: with it
        # refused, the PUT answered 201 and the page still said "上传未成功", and
        # the model answered "未找到附件". Exact, like the handshake.
        # 浏览器把附件的**字节**放在哪儿。实测（2026-10-16）：握手
        # （`POST /backend-api/files`）回的 `upload_url` 指向上游自己的 blob 主机
        # （`sdmntpr<region>.oaiusercontent.com`），那是**跨源**的，而它的 CORS 只放
        # `chatgpt.com` —— 于是 PUT 发不出去，上游那一轮回「Something went wrong」。
        # 现在把握手里的那条 URL 搬到自己域上（见 `app._move_upload_url`），浏览器
        # 的 PUT 就走这里；签名在 query 里，不需要账号凭据。
        "附件上传": ("backend-api/files", "backend-api/files/process_upload_stream"),
        "上传落盘": ("__upload/",),
        # **上传的预留**：实测（2026-10-16）客户端在上传前后调一次
        # `files/upload_reservations`，而墙里没有它——被拒之后握手照旧 200、字节照旧
        # 落盘（201）、落盘确认也 200，但带着这个文件的那一发 `f/conversation`
        # 上游回 **400**：那一侧不认识这个文件。这一条就是补上「让上游知道有这个文件」
        # 的那一步。POST，所以进 writes。
        #
        # 带前缀的第二条是**同一天晚些时候**补的，而且是被第一条逼出来的：
        # 创建那一步放行之后，客户端往下走到 `upload_reservations/<file_id>/
        # claim_and_finish`（POST），而这条正好落在精确匹配之外——于是变成
        # 「创建 200、认领 403」，那一发附件**没有回复**（比原来只拒创建时更坏）。
        # 教训不是「前缀写宽点」，而是：放了第一步就必须跟着看第二步，否则
        # 走查里那条「带图的消息发得出去」会从一个失败换成另一个失败。
        "上传预留": ("backend-api/files/upload_reservations",
                     "backend-api/files/upload_reservations/"),
        # 上传之后客户端问一次「下一步能做什么」。实测（2026-10-16）它每次都拿到
        # 403——页面不报错，但这是一条纯噪音的失败请求，而这个 body 里没有任何
        # 属于这个号的内容（是通用的动作建议）。
        "上传后建议": ("backend-api/file_upload_action_suggestions",),
        # `images/` is the catalogue and the bootstrap; `image-gen/` is the part
        # the client asks **before** it draws anything. Measured 2026-10-16: it
        # is a GET to `image-gen/latency-estimate`, it was refused, and the turn
        # it belonged to produced no reply and no picture. This group only ever
        # had `images/`, because the whitelist grows out of a *walked* page's own
        # denial log — and this flow had never been walked to the end.
        "生图": ("backend-api/images/", "backend-api/image-gen/"),
        # The widget and the address-blessing call it needs.
        "深度研究": ("backend-api/ecosystem/",),
        # The batch app-metadata lookup the client posts while opening an app
        # (measured 2026-10-18: POST, refused, and the widget area then reads
        # "无法打开 应用" without any further request).
        "应用元数据（批量查询）": ("backend-api/ps/apps/",),
        # Work 界面的低风险账号读取。上游把这些做成 POST（"只读语义"），所以
        # 只能进 writes；响应里没有别的席位的对话或文件，但仍是账号级状态，
        # 所以按号主席位裁剪（见 `SEAT_RULES`）。这四条都是精确路径：宽前缀
        # 会把同族里的写操作一起放进来，而这一轮只开 Work 的那几步。
        "Work 低风险读取（只读语义）": (
            "backend-api/tpp/default-tab-recommendation",
            "backend-api/wham/onboarding/web/tiles",
            "backend-api/settings/announcement_viewed",
            "backend-api/amphora/clear_settings_cache",
        ),
        # Work 的**内容改动**。写操作本身按内容 id 判归属（`SEAT_RULES`）：
        # 项目创建/删除、自动化创建/启停/删除。精确到已知动作，不把整条
        # `automations/` 或 `gizmos/` 的写打开。
        "Work 项目改动": ("backend-api/projects", "backend-api/gizmos/"),
        "Work 自动化动作": (
            "backend-api/automations/save",
            "backend-api/automations/set_status",
            "backend-api/automations/remove",
        ),
        # What the real client sends outward. Refusing these saves nothing and makes
        # our traffic look unlike the client it claims to be. The challenge script
        # matters more than it looks: if upstream ever answers with a Cloudflare
        # challenge, this is the road the cookie that clears it arrives on.
        "遥测与风控回传": ("ces/", "cdn-cgi/", "backend-api/beacons/",
                          "backend-api/lat/"),
        # Ads sync. Upstream shows ads to this plan, and half-loading them is a
        # worse signal than passing them through.
        "广告同步": ("backend-api/bazaar/", "v1/obi/"),
    },
    tools=frozenset({
        "tools", "tools2", "search", "canvas",
        "image_gen_tool_enabled", "dalle_3",
    }),
    closed=(
        # Selected by the link's `href`, not by its words. Measured: the labels move
        # (the sidebar said 图片 one load and 图像 the next) while the routes it
        # links to stay put.
        Closed(
            note="资料库是整个账号共用的，不包含在当前套餐内",
            # NOT `[data-testid="sidebar-item-library"]` — that test id belongs to
            # the *Images* entry, which stays open. Measured, and a trap.
            css=('a[href^="/library"]', '[data-testid="sidebar-item-recall"]'),
            labels=("资料库", "Library"),
        ),
        Closed(
            note="定时任务属于账号级功能，不包含在当前套餐内",
            css=('a[href="/scheduled"]', '[data-testid="sidebar-item-tasks"]'),
            labels=("定时任务", "Scheduled"),
        ),
        Closed(
            note="插件会绑定第三方账号，不包含在当前套餐内",
            css=('a[href="/plugins"]', '[data-testid="plugins-button"]'),
            labels=("插件", "Plugins"),
        ),
        Closed(
            note="项目是整个账号共用的，不包含在当前套餐内",
            css=('a[href="/projects"]', '[data-testid="sidebar-item-projects"]'),
            labels=("项目", "Projects", "新项目", "New project"),
        ),
        Closed(
            note="Codex 是独立产品，不包含在当前套餐内",
            css=('a[href="/codex"]',),
            labels=("Codex",),
        ),
        Closed(
            note="地图不包含在当前套餐内",
            css=('a[href="/maps"]', '[data-testid="sidebar-item-places"]'),
            labels=("地图", "Maps"),
        ),
        Closed(
            note="财务属于号主账号，已关闭",
            css=('a[href="/finances"]', '[data-testid="mattress-sidebar-item"]'),
            labels=("财务", "理财", "Finance", "Finances"),
        ),
        Closed(
            # The only entry in a conversation's options menu that is closed.
            # Rename, pin, archive and delete all act on a conversation that
            # belongs to the passenger who created it (V3-3 keeps them apart), so
            # they are theirs to use — "否则用户连管理会话都做不了". Sharing is the
            # exception because it is the one action whose effect leaves the
            # mirror: a public link to this account's content, on upstream's
            # domain, which we cannot revoke.
            #
            # Closing it is this label, and the wall behind it is what actually
            # holds: `share/create` and `share/v2/create` are absent from the
            # whitelist and answer 403 (measured). The label is so that a
            # passenger sees it is closed rather than clicking into an error.
            note="分享会生成一个公开链接，不包含在当前套餐内",
            labels=("分享", "Share"),
        ),
        Closed(
            note="升级订阅属于号主账号，已关闭",
            labels=("升级订阅", "Upgrade"),
        ),
        # The profile button is deliberately *not* here — it is in `shown`, at
        # full colour and inert. Its `within` match used to live here and was
        # measured to hit only the button itself (`打开"个人资料"菜单` and
        # `Lipke Novik Plus，打开"个人资料"…`, both on that element), so dropping
        # it loses no coverage and stops the script re-dimming what `shown` is
        # there to keep bright.
        Closed(
            # The one row no selector can reach: a bare `div`, no role, no id, no
            # test id, no href, and a class (`__menu-item`) shared with every other
            # menu row. It is why the script half still exists at all.
            note="这里的功能都不包含在当前套餐内",
            labels=("更多", "More"),
        ),
        Closed(
            note="退出登录会结束整个共享会话，已关闭",
            labels=("退出登录", "Log out"),
        ),
    ),
    # The surface switcher: both surfaces reachable, and the container's own
    # hit area gone. See `ModeSwitch` for the measured bug and why this is not a
    # `Scope` — closing the control whole is what made 聊天 unusable.
    switches=(
        ModeSwitch(css='[aria-label="选择聊天界面"]'),
        ModeSwitch(css='[aria-label="撰写器模式"]'),
        # The same upstream control's English defaultMessage. Matching only its
        # Chinese translation leaves the English UI's container catching clicks.
        ModeSwitch(css='[aria-label="Composer mode"]'),
    ),
    scopes=(
        # The thread header's own actions. Everything that lands here is an
        # account-level action — the upgrade dialog today, and whatever upstream
        # puts beside it tomorrow. Nothing is allowed, so it needs no list.
        Scope(css='[data-testid="thread-header-right-actions"]',
              allow=(),
              note="升级与账号级操作不包含在当前套餐内"),
        # The sidebar, by the same rule — and this one is the point of the rule.
        # Measured: adding Plus put `站点` (`/sites`) in the sidebar and it stayed
        # bright, because the label list below only closes what somebody has
        # written down. A list of things to close cannot contain tomorrow's entry.
        #
        # Buttons are covered as well as links, and that has a cost the first
        # version got wrong: the sidebar's own furniture is made of buttons, so
        # `最近`, `搜索` and the button that reopens a collapsed sidebar all came
        # back grey. Measured after the fact: 36 interactive elements in the
        # sidebar, and the passenger could not collapse the recents list, pin a
        # conversation or open its options menu — "otherwise they cannot manage
        # their own chats at all". A whitelist that catches the furniture is
        # over-reaching, so the exemptions are named, and a conversation row's own
        # controls are reopened by the script (it finds the row, which no fixed
        # list could name, since the labels come from the passenger's titles).
        Scope(css='nav',
              # By `href`, not by the words: the sidebar said 图片 one load and
              # 图像 the next while the routes it links to stayed put — a lesson
              # this table already carries.
              allow=("ChatGPT", "新聊天", "New chat", "图像", "图片", "Images",
                     "创建图像", "最近", "搜索",
                     # Furniture. Three spellings because upstream ships more
                     # than one sidebar build and the words move between them —
                     # measured on the same account within an hour:
                     # `打开侧边栏`, then `显示侧边栏` / `隐藏侧边栏`. This is the
                     # drift the href-keyed exemptions exist to avoid, and these
                     # controls have no href to key on.
                     "打开侧边栏", "显示侧边栏", "隐藏侧边栏",
                     # A conversation's own controls, which appear in several DOM
                     # shapes and so cannot all be caught by descent. Measured:
                     # the row's pin is `置顶 <标题>` *inside* the conversation
                     # link, while another build puts `置顶聊天` and `聊天操作`
                     # outside it entirely (ancestors `span < div < div < div`,
                     # no href anywhere). All of them act on a conversation the
                     # passenger created, so all of them are theirs — named here
                     # by what they are rather than by where they sit.
                     #
                     # `聊天操作` is the options menu, and closing it is what the
                     # passenger reported: without it there is no rename, no
                     # archive, no delete.
                     "置顶聊天", "取消置顶", "Pin", "Unpin", "聊天操作"),
              allow_css=('a[href="/"]', 'a[href^="/images"]', 'a[href^="/search"]',
                         # Chrome, not features: collapsing the sidebar takes
                         # nothing away from anybody. Measured, because the first
                         # version of this rule closed it — a whitelist that
                         # catches the furniture is over-reaching, and that is
                         # worth one exemption rather than an argument.
                         '[data-testid="close-sidebar-button"]',
                         '[data-testid="sidebar-collapse-button"]',
                         USER_CONTENT_CSS,
                         USER_CONTENT_WITHIN_CSS),
              note="此功能未包含在当前套餐内",
              items=('a[href]', 'button')),
        # Every *actions* menu, by the same rule — and this is the region the
        # courtesy layer was missing entirely.
        #
        # These menus are portaled to `body`, so no other region reaches them:
        # ancestors `div[data-radix-popper-content-wrapper] < body`, measured,
        # which is why `分享` once sat there live while every sidebar rule was
        # correct. Until now a menu entry was closed only if somebody had written
        # its words down, which is the failure mode this whole class of rule
        # exists to remove.
        #
        # Measured leak that prompted it: a conversation's menu offers 移至项目
        # while 项目 is a closed feature. The wall holds (`POST projects` answers
        # 403), so nothing could be moved — but the entry was bright, and
        # clicking it showed the app's own error instead of our explanation. The
        # same shape as the `分享` bug, found by looking rather than reported.
        #
        # **A menu holding `menuitemradio` is excluded**, and that exclusion is a
        # reported bug rather than caution: the composer's reasoning-tier menu is
        # one, and this rule greyed it — measured `即时` at `opacity .45`, and
        # the three tiers at `opacity 1` but `pointer-events: none` inherited
        # from the greyed parent, so they looked usable and were not. Worse than
        # grey, and wrong either way: picking a tier is choosing which model to
        # send to, which is the passenger's own choice out of a catalogue the wall
        # has **already** filtered (`drop_tools` runs on `backend-api/models` —
        # `deep_research` is measurably absent from it). Nothing there needs a
        # second opinion from this layer.
        #
        # `menuitemradio` is ARIA's own marker for "pick one of these", so the
        # distinction is upstream's rather than ours: a radio group is a choice,
        # and a choice among things the wall already vetted is not an action.
        #
        # `allow` is what a passenger does to their own conversation. Those words
        # are upstream's and could move, which is the known cost of naming leaves
        # — but the direction of failure is now the safe one: a renamed entry
        # goes **closed**, not open, and the ones that matter are pinned by a
        # test. Everything upstream adds here tomorrow is closed until somebody
        # decides about it.
        Scope(css='[role="menu"]:not(:has([role="menuitemradio"]))',
              # What a passenger does to their *own* conversation. Two spellings
              # for the pin because this menu has shipped both, measured hours
              # apart: `置顶聊天` and plain `置顶`. The first version of this rule
              # named only the former and closed the pin on the live build — the
              # cost of naming leaves, paid immediately.
              allow=("重命名", "Rename",
                     "置顶", "置顶聊天", "取消置顶", "Pin", "Unpin",
                     "归档", "Archive",
                     # Generated artifact preview: the storage API already checks
                     # ownership. The portal menu must permit saving its original.
                     *GENERATED_FILE_DOWNLOAD_ACTIONS,
                     "删除", "Delete"),
              note="此功能未包含在当前套餐内",
              items=('a[href]', 'button', '[role="menuitem"]',
                     '[role="menuitemcheckbox"]')),
    ),
    removed=(
        Removed(
            # The suggestion block under the composer on the home page.
            #
            # Keyed on the **block**, because keying on the rows was chased
            # through three builds in one afternoon and lost every time:
            #
            #   `article` cards with a 试试 button      (first build)
            #   `li[data-suggestion-index]` rows        (second build)
            #   `div` rows with `data-composer-mode`    (third build)
            #
            # Each rule was correct for the build it was measured on and matched
            # nothing on the next, so the block came back twice after being
            # "removed". `section` with `home-suggestions` in its class is
            # upstream's own name for this whole region and it survived all three
            # row shapes — one element, all three rows inside it. A fourth row
            # restructure cannot leak through a rule that names the container.
            #
            # The row-level keys stay as a backstop: cheap, and a build that
            # renames the section but keeps a row shape is then still covered.
            #
            # Removed rather than dimmed, and both reasons were measured. Hovering
            # a row fired `backend-api/f/conversation/prepare` — the block talks
            # to upstream with nobody clicking, so `pointer-events: none` would
            # have left that running. And the suggestions are Work in three lines
            # (项目文档 / 工作区 Notion / 退订邮件): clicking one switched surface,
            # and the hover card offered a plugin to install. A grey slab
            # explaining itself to somebody who never asked for it is worse than
            # no slab, so the space is simply empty.
            #
            # Never target a bare article: upstream can use it for actual
            # messages/older pages, and for DOCX. Suggestion cards within the
            # measured section are already hidden by their parent.
            note="推荐位已移除",
            css=('section[class*="home-suggestions"]',
                 "li[data-suggestion-index]",
                 "[data-composer-mode]"),
        ),
    ),
    shown=(
        Shown(
            # The account's name and avatar, bottom-left. Full colour because a
            # live account should look live, inert because the menu behind it is
            # account-level settings this plan does not include.
            #
            # It was in `closed` and therefore dimmed, which reads as "broken"
            # rather than "not yours" — and the dimming had no upside, since
            # `pointer-events: none` is what actually closes it. Measured there
            # before the change: `opacity 0.45`, from a selector *and* from the
            # script's inline style, so both halves had to stop.
            #
            # Two keys, because this control has shipped two shapes and the first
            # version of this rule named only one of them:
            #
            #   `[data-testid="accounts-profile-button"]`  — the earlier build
            #   `button[aria-label="打开个人资料菜单"]`      — the live one, which
            #       has **no test id at all** and is an absolutely-positioned
            #       `button` overlaying the block (the visible text sits under
            #       upstream's own `pointer-events-none`, so only hit-testing
            #       finds it)
            #
            # Measured on the live build with only the test id named: the text
            # looked right — bright and inert — while a click at its centre
            # landed on that button and **opened the menu**. Caught by
            # hit-testing rather than by reading styles, which is the only way
            # this shape shows up.
            note="账号信息，仅展示",
            css=('[data-testid="accounts-profile-button"]',
                 'button[aria-label="打开个人资料菜单"]',
                 'button[aria-label^="打开"][aria-label*="个人资料"]'),
        ),
    ),

)

# Deliberately absent, and each one is a decision rather than an oversight:
#
#   POST backend-api/share/v2/create   a public link to our account's content,
#                                      fixed on upstream's domain and not
#                                      revocable by us. The single most costly
#                                      thing a passenger can click.
#   backend-api/memories               account-level and writable by anyone, so it
#                                      defeats session isolation outright. This is
#                                      the one read we refuse even though the page
#                                      may want it.
#   backend-api/files/library/…        the account-wide library: every passenger's
#                                      uploads and generated files.
#   backend-api/settings/… on a write  the owner's account, including its password.
#   backend-api/subscriptions         read *is* allowed now, and trimmed for
#                                     anybody but the owner; refusing it whole
#                                     put our refusal text on the page.
#   api/auth/signout, accounts/delete,
#   subscriptions, billing             the owner's account and money.
#   realtime audio                     there is no WebSocket relay here, so voice
#                                      would fail in a way that looks like a bug.
#
# `settings/user` and `projects` are readable and not writable, which is what the
# first live walk taught: refusing the read does not hide a feature, it puts
# "couldn't be loaded / Retry" in the middle of the sidebar.


# ---------------------------------------------------------------------------
# Seat isolation.
#
# The wall answers "may this plan reach this path". This table answers a second
# question the wall has no opinion about: **whose is what comes back**. Every
# seat shares one account, so upstream answers every request with the account's
# whole view of it — the list of all conversations, all generated images, all
# uploads — and the only place that can make any of it shorter is here.
#
# Three shapes, and each is a different moment:
#
#   list   the response is `{"items":[…]}`; drop what is not the caller's.
#   item   the path names one piece of content; refuse it if it is not theirs.
#   claim  the response is how new content is born; learn its id and write it
#          down, because nothing else ever will.
#
# Measured against the live account, and each one was the thing that made the
# difference between "sounds right" and "works":
#
#   * a new conversation's id is in none of the request, `conversation/init`, or
#     the URL — the client invents a local id and the server's own arrives once,
#     inside the send's event stream (`"conversation_id":"…"`);
#   * `local-chatgpt:<uuid>` ids are never requested from the server (counted
#     over a full session), so an unknown id really is somebody else's;
#   * `conversation/init` is a literal under the same prefix as the ids, and
#     reading it as one would refuse a call the page makes on every load.
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class SeatScoped:
    """A path whose content belongs to one seat."""

    match: str
    mode: str
    # "list": the field naming each item's content.
    # "claim": the field carrying the id upstream just assigned.
    key: str = ""
    # Segments under an `item` prefix that are literal paths, not content ids.
    literals: tuple[str, ...] = ()
    # For `owner`: the fields a rewritten empty list has to keep, so the caller
    # still recognises the document it asked for. Everything else in the body is
    # carried over untouched.
    keep: tuple[str, ...] = ()
    # For `items`: dotted paths under an item that name the content it belongs
    # to. Kept when **any** path names something this seat owns — the fallbacks
    # are the conversation a project/automation/file was born in.
    item_keys: tuple[str, ...] = ()
    # For a path that both creates and lists (`projects`, `automations/save`):
    # dotted paths in the creation response that name the id upstream assigned.
    # Claiming is skipped for methods that are not the creation itself.
    claim_keys: tuple[str, ...] = ()


SEAT_RULES = (
    SeatScoped(match="backend-api/conversations", mode="list", key="id"),
    SeatScoped(match="backend-api/conversations/", mode="item"),
    SeatScoped(match="backend-api/conversation/", mode="item",
               literals=("init", "experimental", "implicit_message_feedback")),
    # Not `id`. A generated image does not have an owner of its own — it has a
    # **conversation**, and the seat that owns the conversation owns what it
    # produced. Measured: the list item carries
    # `conversation_id: 6acc3a34-…` alongside `id: s_648fa115…`, and the `s_`
    # id appears nowhere else — not in the send stream, not in the conversation
    # payload — so there is nothing to claim it by. (It was missed at first
    # because the shape dump printed only the first fourteen fields.)
    SeatScoped(match="backend-api/my/recent/image_gen", mode="list",
               key="conversation_id"),
    SeatScoped(match="backend-api/my/recent/uploaded_images", mode="list",
               key="file_id"),
    SeatScoped(match="backend-api/f/conversation", mode="claim",
               key="conversation_id"),
    # --- 量过的窄条目，**必须排在下面那两条粗的 `aip/` `apps/` 前面** -------
    # 表是按顺序取第一个命中的，所以窄的在前、粗的在后＝「认识的按量过的办，
    # 不认识的按最保险的办」。粗的那两条用 `key="items"` 去清，而这三个接口的
    # body 里根本没有 `items`——清不动就走到「拒」，于是页面每次加载都吃一个
    # 403（实测 `/backend-api/apps/sources_dropdown` 23 次全是 403，上游是 200）。
    #
    # 形状是从上游量来的（容器里用镜像自己的取数路径取一次，只记键名）：
    #
    #   * `apps/sources_dropdown`   {"entities":{"access_sources":{}}, "modes":{…}}
    #     账号的东西在 `entities.access_sources` 里（映射，不是列表）；`modes` 是
    #     能力开关，界面要读。所以 key 用**点号路径**指到里面那一格：文档的形状
    #     一个字节都不动，只把账号那一格清空。
    #   * `aip/connectors/links/list_accessible`  {"links":[…]}
    #     键是 `links`；POST，body 少 `principals` 会 422（我试出来的）。
    #   * `aip/first-party/eligibility`          只有 health/finances 这类布尔开关
    #     和两个同名的子对象，**没有任何集合**——量下来它不带账号的内容，所以
    #     显式放行（`mode="keep"`）：这条存在的意义是挡住下面那条粗规则。
    #   * `apps/availability`  POST，体是 {"apps":[…]}（要 `app_ids`，空列表也可）
    #     页面**每次加载调 4–5 次**，全被拒——量到的键是 `apps`。
    #   * `gizmos/bootstrap`   {"gizmos":…}，键是 `gizmos`（不是 `items`）。
    #     这两条都是先把**键名**打进日志才看见的：拒绝看起来像「界面没这个功能」，
    #     所以它躲了很久。
    SeatScoped(match="backend-api/apps/sources_dropdown", mode="owner",
               key="entities.access_sources"),
    # `apps/availability` **原样放行**：它答的是「调用方点名的这些应用可不可用」，
    # 不是号主的集合——请求里带着 `app_ids`（我量过：POST，空列表也接受），回来的
    # `apps` 是关于那些 id 的可用性。放行它不泄露任何东西（同 `eligibility`）。
    #
    # 这条是 A/B 出来的：把它按账号级清空之后，**客户端干脆不上传了**——整轮里
    # 一次 `POST /backend-api/files` 都没有，图片留在本地，模型回「未见图片」。
    SeatScoped(match="backend-api/apps/availability", mode="keep"),
    # --- Work 账号级集合：按条归属 -----------------------------------------
    #
    # 这些集合是**账号级**的：上游不知道席位，实测项目 `author.user_id` 与文件
    # `created_by` 都是账号本人。所以按条裁剪只能在这里做，归属只能来自本镜像
    # 在内容**出生那一刻**记下的 id（`claim` 规则或 `claim_keys`）。
    #
    # 列表规则必须写在同前缀的 `item` 规则**前面**：表是顺序取第一个命中。
    # 未知形状一律返回空列表（`isolate.filter_items` 失败即关），绝不原样放行。
    #
    # 项目列表：一次调用只带 `items`/`cursor`。实测（2026-11-22 验收）
    # 该项目 id 在 `items[].gizmo.id`；早先的测量写成 `gizmo.gizmo.id`。
    # 两条都认——形状是上游的，不是我们能规定的，少一条就是「自己的项目
    # 看不到」而状态码还是 200。
    SeatScoped(match="backend-api/gizmos/snorlax/sidebar", mode="items",
               item_keys=("gizmo.id", "gizmo.gizmo.id")),
    # 同族的引导读取：键是 `gizmos`，不是 `items`。
    SeatScoped(match="backend-api/gizmos/bootstrap", mode="owner", key="gizmos"),
    # 单个项目：`GET/DELETE /backend-api/gizmos/<id>`。`snorlax` 与 `bootstrap`
    # 是同前缀下的字面路径，不是内容 id。
    SeatScoped(match="backend-api/gizmos/", mode="item",
               literals=("snorlax", "bootstrap")),
    # 自动化列表：`{items:[{id, conversation_id}]}`。按 `id` 判；创建响应里
    # 没有 id 时回退到它所属的会话——会话在发送流里早已认领。
    SeatScoped(match="backend-api/automations", mode="items",
               item_keys=("id", "conversation_id")),
    # 自动化的动作：创建（save）与按 id 的 set_status/remove。创建响应携带
    # `id`（回退 `conversation_id`），在这里认领。
    SeatScoped(match="backend-api/automations/", mode="item",
               literals=("save", "set_status", "remove", "list"),
               claim_keys=("id", "conversation_id")),
    # 低风险只读 POST：不带账号集合，原样放行。
    SeatScoped(match="backend-api/tpp/default-tab-recommendation", mode="keep"),
    SeatScoped(match="backend-api/wham/onboarding/web/tiles", mode="keep"),
    SeatScoped(match="backend-api/settings/announcement_viewed", mode="keep"),
    SeatScoped(match="backend-api/amphora/clear_settings_cache", mode="keep"),
    # 连接器与能力开关：**必须在下面粗的 `aip/` 规则前面**。连接器列表的键是
    # `links`（不是 `items`），eligibility 根本没有集合——两条都用粗规则会
    # 「清不动就拒」，于是页面每次加载都吃一个 403。
    SeatScoped(match="backend-api/aip/connectors/", mode="owner", key="links"),
    SeatScoped(match="backend-api/aip/first-party/eligibility", mode="keep"),
    # 文件库的列表。按 `file_id` 判；生成物没有上传握手，回退到产生它的会话/
    # 消息（`origination_thread_id` / `origination_message_id`）。
    SeatScoped(match="backend-api/files/library/storage/usage", mode="keep"),
    SeatScoped(match="backend-api/files/library/nodes", mode="items",
               item_keys=("file_id", "origination_thread_id", "origination_message_id")),
    SeatScoped(match="backend-api/files/library/recents", mode="items",
               item_keys=("file_id", "origination_thread_id", "origination_message_id")),
    SeatScoped(match="backend-api/files/library/directories", mode="items",
               item_keys=("file_id", "origination_thread_id", "origination_message_id")),
    # The bare library path is its own list (the mounted-files root), and it is
    # the one exact wall pattern that used to be read as the content id
    # `library`; naming it here keeps the wall and the seat layer agreeing.
    SeatScoped(match="backend-api/files/library", mode="items",
               item_keys=("file_id", "origination_thread_id", "origination_message_id")),
    # 库里的**单个文件**（原生下载/预览）：按 `libfile_` id 判归属。没有认领
    # 到 id 的库文件对乘客 403——失败方向是关，而不是把库打开。
    SeatScoped(match="backend-api/files/library/files/", mode="item"),
    # 其余 `files/library/…`（挂载能力等）仍是账号级**单条**读取：号主通过，
    # 其他席位 403。放在列表规则之后，列表路径不会被它截走。
    SeatScoped(match="backend-api/files/library/", mode="item"),
    # Account-level collections with no per-item attribution: the owner sees
    # them, nobody else does. Empty rather than refused, because these lists are
    # fetched on every page load and a 403 there is an error surface on a page
    # that is otherwise fine.
    #
    # The `key` is the field holding the list, and it has to be named per
    # endpoint: measured, the plugins collection calls it `plugins` and the
    # prompt library calls it `items`. A shared name would have emptied nothing
    # and looked like it worked — the seat simply still saw all four plugins.
    SeatScoped(match="backend-api/ps/plugins/installed", mode="owner", key="plugins"),
    SeatScoped(match="backend-api/aip/", mode="owner", key="items"),
    SeatScoped(match="backend-api/apps/", mode="owner", key="items"),
    # 项目**创建**：实测响应是 `{resource:{gizmo:{id}}}`（早先测量写成
    # `resource.gizmo.gizmo.id`）。两条都认，当场认领。GET 仍是账号级列表
    # （号主看得到，其他席位空集合）。
    SeatScoped(match="backend-api/projects", mode="owner", key="items",
               claim_keys=("resource.gizmo.id", "resource.gizmo.gizmo.id")),
    SeatScoped(match="backend-api/projects/", mode="owner", key="items"),
    SeatScoped(match="backend-api/prompt_library/", mode="owner", key="items"),
    # The subscription record. Refusing it does not hide anything — the entries
    # that would show it are closed in the interface — it puts an error on the
    # page: measured, the app answers this refusal with "未能加载订阅：<our own
    # refusal text>" and a line about contacting support, on every refresh.
    #
    # So the read is allowed and the billing is not: the owner's renewal dates,
    # currency and discounts are dropped, and what the interface needs to draw a
    # plan badge is kept. That list is the measured shape of `entitlement`.
    SeatScoped(match="backend-api/subscriptions", mode="trim",
               keep=("has_active_subscription", "is_active_subscription_gratis",
                     "subscription_plan")),
    # An uploaded file is not reachable through a conversation either: measured,
    # its `file_id` appears in no conversation payload. So it is claimed where it
    # is born — the upload handshake — and the key is the one that shape uses.
    SeatScoped(match="backend-api/files", mode="claim", key="file_id"),
    # 一个**文件本身**的读：实测（2026-10-16）上传成功之后，页面去取
    # `files/<id>/simple` 被拒（Free 与 Plus 都拒），于是刚传上去的文件在界面上
    # 读不回来——「上传成功但文件是坏的」就是这么来的。文件是**内容**，所以按席位判
    # 归属（上传那一刻认领过 `file_id`，见上一条）。
    #
    # `literals` 是必须的：同前缀下 `download/`、`library/`、`process_upload_stream`
    # 的第一个片段不是内容 id，按 id 读会把它们当成别人的文件拒掉。
    # `library` **不在** literals 里，这是有意的：那是全账号的库，席位读它应当
    # 按「不是你的内容」被拒（`files/library/recents` 实测就是那个 403）。
    #
    # `upload_reservations` **在** literals 里，而它是补进去的：墙上早就放行了
    # 它，这一条窄规则却在墙之前把它的第一个片段当成**内容 id**，于是「墙上
    # 允许、实际 403」。实测日志（2026-10-16）：
    # `seat seat-1 refused backend-api/files/upload_reservations`。
    # 名字长得像内容 id，就是这样咬进来的——墙和窄规则说的是同一件事的两半，
    # 而只看墙那一半的测试会一直绿。
    SeatScoped(match="backend-api/files/", mode="item",
               literals=("download", "process_upload_stream", "upload_reservations")),
)


def seat_rule(path: str) -> SeatScoped | None:
    """How this path is scoped by seat, or None when it is not scoped at all."""
    for rule in SEAT_RULES:
        if _matches(rule.match, path):
            return rule
    return None


def seat_content_id(rule: SeatScoped, path: str) -> str | None:
    """The piece of content an `item` path is about.

    None means the path names a literal rather than content — `conversation/init`
    is the one that exists — so there is nothing to own and nothing to check.
    """
    if rule.mode != "item" or not rule.match.endswith("/"):
        return None
    suffix = path[len(rule.match):]
    if rule.match == "backend-api/files/":
        for alias in ("download/", "upload_reservations/"):
            if suffix.startswith(alias):
                suffix = suffix[len(alias):]
                break
    # The web client deletes a conversation with
    # `conversation/id/<uuid>`; `id` is a verb marker, not the content id.
    # Treating it as the id made the seat guard reject every delete with
    # "this content is not yours". The same class already bit
    # `files/upload_reservations`: a literal segment that looks like an id.
    if suffix.startswith("id/"):
        suffix = suffix[3:]
    elif suffix == "id":
        return None
    segment = suffix.split("/", 1)[0]
    if not segment or segment in rule.literals:
        return None
    return segment


# Plus is a superset of Free, and it is *written* as one — derived from the free
# row rather than copied. A copy is a second place for the same list to drift,
# and this table is only as good as the measurement behind each line.
#
# Every addition below came out of this mirror's own denial log on a real Plus
# page load, which is the one thing that knows what upstream actually ships.
# Measured on the first walk: nine refusals, and these are the ones that are not
# deliberate. `subscriptions` (the owner's billing) and `p5/ws/user` (the
# account's realtime channel) stay refused on purpose, exactly as for Free.
#
# The **tool whitelist needed no change**, and that was measured rather than
# assumed: the Plus catalogue's 24 models offer precisely the tool ids the free
# row already names (`tools`, `tools2`, `search`, `canvas`,
# `image_gen_tool_enabled`). What differs between the plans is the *models*, and
# nothing here filters those — the picker shows whatever upstream offers.
PLUS = replace(
    FREE,
    plan="plus",
    reads={
        **FREE.reads,
        # The composer's own capabilities, and the suggestions shown beside it.
        "组合器与建议": (
            "backend-api/hazelnuts",
            "backend-api/composer/items",
            "backend-api/task_suggestions",
            # The capability check behind the websites surface. The check is a
            # read; publishing a site is not, and that path is not in this table.
            "backend-api/websites/access",
        ),
    },
    writes={
        **FREE.writes,
        # Reads upstream only answers to a POST. Each path names a *list*, so
        # opening the method for it is not the same as opening it elsewhere.
        "连接器列表（只读语义）": ("backend-api/aip/connectors/links/list_accessible",),
        "引导建议（只读语义）": ("backend-api/onboarding/recommendations",),
        # Recording that a composer item was used. Named exactly, not as the
        # `composer/items/` prefix: the prefix is a read on this table, and a
        # prefix here would hand over every method on everything under it.
        "组合器条目交互": ("backend-api/composer/items/interactions",),
        # Both are the Plus composer's own plumbing, and both are POSTs that
        # only report or carry composer state — no account-level effect either
        # way. `apps/availability` is polled, once per app per render, so
        # refusing it is not a quiet failure: measured, sixteen refusals on one
        # page load, each one a question about whether an app can be used.
        "组合器能力检查": ("backend-api/apps/availability",
                           "backend-api/composer/snapshots/context"),
        # 「同时给出两个回答，让用户挑一个」的提交那一步。实测（2026-11-23）：
        # 用户点「我更喜欢这个选项」时客户端 POST 这一条，而墙里没有它，于是
        # 上游一次都没被问到，浏览器里是红字「无法保存你的选择。请重试。」——
        # 同一窗口里那次 `conversations/<id>` 读取是 200，所以不是会话读不到，
        # 而是选择存不下去。
        #
        # 名字里的 paragen 容易被读成「生图」（parallel generation 的缩写），
        # 但它不是生图专用：公开的接口反推把它记作客户端 A/B 打点面，覆盖图像、
        # 文件、Canvas、搜索和这一处候选答案的选择。所以它**不能**跟着
        # `image-gen/` 那条走，只能按**精确路径**单独放行。
        #
        # 这是写操作，但写的是「本席位选了哪个候选」这一条记录；归属仍由
        # `resources_in` → `authorize_resources` 按 body 里的 `conversation_id`
        # 判，别人的会话照样拒。精确路径、不加前缀：`paragen_*` 其他动作一个
        # 都没量过，不顺手打开。
        "候选答案选择": ("backend-api/paragen_submission",),
    },
)

# Pro is **Plus's measured set**, written as a derivation so the two cannot drift
# apart while nobody has walked a Pro page. Plus already carries everything the
# product promises on Pro (deep research, image generation, uploads) — what
# differs between the plans upstream is the *models*, and nothing here filters
# those. A Pro walk will add whatever its denial log turns up, on top of this.
#
# It has to exist at all: an unknown plan falls back to the free row, so a Pro
# account without this line would lose deep research and uploads silently, and
# the symptom would read as "the feature broke" rather than "the table is
# missing a row".
PRO = replace(PLUS, plan="pro")

PLANS: dict[str, Policy] = {"free": FREE, "plus": PLUS, "pro": PRO}


def for_plan(plan: str) -> Policy:
    """The policy for one subscription plan."""
    chosen = PLANS.get(plan)
    if chosen is None:
        log.warning("no policy for plan %r; falling back to %r", plan, FREE.plan)
        return FREE
    return chosen


def for_account(plan: str, pool_policy: str = "legacy") -> Policy:
    """Only trusted control-service account metadata selects commercial policy."""
    base=for_plan(plan)
    if pool_policy not in ("legacy", "public_shared", "shared_5", "shared_3", "exclusive"):
        raise ValueError("unknown account pool policy")
    if pool_policy != "exclusive":
        # `legacy` 是公益号今天的样子（没有策略字段），默认共享；
        # `public_shared` 是合并后公益号的显式标记；商业的几种池子一律不共享。
        return replace(base, public_history=pool_policy in ("legacy", "public_shared"))
    return replace(base,
        account_wide=True, public_history=False, tools=None,
        reads={**base.reads, "独享 Webchat 页面": tuple(
            path for name in ("plugins", "projects", "scheduled", "library", "memories", "explore", "settings")
            for path in (name, name + "/", name + ".data")),
            "独享个性化目录": ("backend-api/personality_types", "backend-api/personality_trait_types")},
        writes={**base.writes, "独享 Webchat 功能族": tuple(
            path for name in ("conversation", "conversations", "files", "memories", "projects", "gizmos",
                              "ps/plugins", "aip", "apps", "share", "pins", "tasks", "schedules", "prompt_library")
            for path in ("backend-api/" + name, "backend-api/" + name + "/")),
            "独享偏好": ("backend-api/settings/account_user_setting", "backend-api/user_system_messages",
                         "backend-api/personality_settings_impression")},
        closed=(
            # Work 已经开放（切换器可用了），Codex 仍然关着：独立产品，
            # 这一轮不碰它的 API。
            Closed(note="Codex 暂不开放", css=('a[href^="/codex"]',), labels=("Codex",)),
            Closed(note="账号所有权与认证由运营方管理", labels=("账户安全与登录", "Security", "安全", "更改密码", "Change password", "更改邮箱", "Change email", "删除账户", "Delete account", "退出登录", "Log out", "升级订阅", "Upgrade")),
        ),
        scopes=tuple(scope for scope in base.scopes if scope.closes_itself),
        removed=(), shown=())


def exclusive_restricted(path: str, method: str) -> bool:
    """Deny control/ownership surfaces before broad Webchat content families.

    Unknown write families remain absent, rather than trusting an MFA prompt.
    Account authentication is never delegated to the browser.
    """
    if method.upper() in SAFE_METHODS and (
        path in ('api/auth/session', 'backend-api/wham/usage',
                 'backend-api/wham/accounts/check', 'backend-api/settings/user',
                 'backend-api/settings/is_adult', 'backend-api/accounts/optimized/check')
        or re.fullmatch(r'backend-api/accounts/check/[A-Za-z0-9_-]+', path)
    ):
        return False
    # Work 的账号级低风险读取。上游把它们做成 POST（只读语义），而它们所在的
    # 宽族（`wham`、`settings`）对独享号是关闭的。按**精确路径**放行；响应
    # 仍由 `SEAT_RULES` 按号主席位裁剪，所以这不是把整个族打开。
    if path in (
        'backend-api/tpp/default-tab-recommendation',
        'backend-api/wham/onboarding/web/tiles',
        'backend-api/settings/announcement_viewed',
        'backend-api/amphora/clear_settings_cache',
    ):
        return False
    parts = path.lower().strip('/').split('/')
    # `work` 不再在这里：Work 面已经打开，`/work` 页面路由要放行。它的 API
    # 仍靠白名单（`backend-api/work/**` 没有条目）保持关闭，和 Codex 不同。
    if any(part in {'codex','wham','auth','oauth','security','credentials',
                    'password','email','mfa','passkeys','billing','payments','checkout','export'} for part in parts):
        # The frontend bootstrap reads these, but neither exposes a credential.
        return True
    if path.startswith('backend-api/accounts/'):
        return path not in ('backend-api/accounts/optimized/check', 'backend-api/accounts/check/', 'backend-api/accounts/backfill_workspace_owner_domains')
    if path.startswith('backend-api/settings/'):
        return path not in ('backend-api/settings/account_user_setting', 'backend-api/settings/beta_features')
    return False


def _prune(node: object, allowed: frozenset[str]) -> list[str]:
    """Remove tool ids that are not allowed, wherever the document lists them."""
    removed: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "enabled_tools" and isinstance(value, list):
                node[key] = [tool for tool in value if tool in allowed]
                removed.extend(str(tool) for tool in value if tool not in allowed)
            else:
                removed.extend(_prune(value, allowed))
    elif isinstance(node, list):
        for item in node:
            removed.extend(_prune(item, allowed))
    return removed


def drop_tools(text: str, allowed: frozenset[str]) -> str:
    """Filter a model document down to the tools this plan may offer.

    Two shapes carry the same key and both are read by the frontend: the
    catalogue (`/backend-api/models`, a list of models) and the single-model
    config (`/models/config`). Walking for the key covers both — and covers a
    third shape upstream adds later, which a per-shape function would not.
    """
    try:
        document = json.loads(text)
    except ValueError:
        # A body we cannot parse is left exactly as it came. Rewriting by hand
        # what we failed to parse is how a page ends up broken in a place that
        # has nothing to do with this feature.
        return text
    removed = _prune(document, allowed)
    if removed:
        log.info("tool filter dropped %s", sorted(set(removed)))
    return json.dumps(document, separators=(",", ":"), ensure_ascii=False)


def resources_in(path: str, query, body: bytes) -> set[str]:
    """Extract resource references before authentication refresh, quota or egress.

    Message text is opaque. Only protocol resource fields and attachment objects
    are inspected; client message/parent IDs are not upstream resources.
    """
    import json
    import re
    resources: set[str] = set()
    if path.rstrip('/') == 'backend-api/estuary/content':
        # Download descriptors point here with an upstream bearer signature.
        # The signature authorizes upstream storage, never another mirror seat.
        ids = query.getlist('id')
        if len(ids) != 1 or not re.fullmatch(r'[A-Za-z0-9_-]{1,128}', ids[0]):
            raise ValueError('invalid signed file reference')
        resources.add(ids[0])
    rule = seat_rule(path)
    if rule is not None and rule.mode == "item":
        content = seat_content_id(rule, path)
        if content:
            resources.add(content)
    fields = {"conversation_id", "conversationId", "file_id", "fileId",
              "upload_reservation_id", "reservation_id", "automation_id"}

    def mention(value: str) -> bool:
        """A reference worth attributing.

        `local-chatgpt:` ids are invented by the client and never reach the
        server (see the note above `SEAT_RULES`), so they are not resources:
        the send that opens a new conversation carries one, and reading it as
        somebody else's conversation refused that send outright — measured
        2026-10-18: upload fine, image bytes fine, `f/conversation` refused
        with 「此内容不属于当前席位」.
        """
        return bool(value) and not value.startswith("local-chatgpt:")
    collections = {"attachments", "files", "file_ids", "upload_reservations"}

    def walk(value, attachment=False):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in fields or (attachment and key == "id"):
                    if isinstance(item, str) and mention(item):
                        resources.add(item)
                elif key == "asset_pointer" and isinstance(item, str):
                    scheme, _, rest = item.partition("://")
                    if scheme in ("file-service", "sediment") and rest:
                        # `sediment:` is the spelling the 2026-10 build sends
                        # where earlier ones said `file-service:`; measured
                        # 2026-10-18, first send with an image, refused as an
                        # unreadable reference.
                        resources.add(rest.split("/", 1)[0])
                    elif item.startswith("local-chatgpt:"):
                        # Same namespace as the conversation ids: invented by the
                        # client, never asked of the server.
                        pass
                    elif item:
                        raise ValueError(
                            "unrecognized attachment reference: " + item[:24])
                elif isinstance(item, (dict, list)):
                    walk(item, attachment or key in collections)
        elif isinstance(value, list):
            for item in value:
                if attachment and isinstance(item, str):
                    resources.add(item)
                else:
                    walk(item, attachment)

    for key, value in query.multi_items():
        if key in fields and mention(value):
            resources.add(value)
    if body and (path.startswith("backend-api/") or path.startswith("api/")):
        try:
            document = json.loads(body)
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("unreadable resource references") from exc
        walk(document)
        # Automation actions name the automation in the body rather than in the
        # path. Their ids are not content ids anywhere else, so the generic
        # walk (which only reads `id` inside attachment collections) would miss
        # them and set_status/remove would reach another seat's automation.
        if path in ("backend-api/automations/set_status",
                    "backend-api/automations/remove") and isinstance(document, dict):
            for key in ("id", "automation_id"):
                value = document.get(key)
                if isinstance(value, str) and mention(value):
                    resources.add(value)
    return resources


def authorize_resources(book, seat: str, resources: set[str]) -> bool:
    return all(book.owns(resource, seat) for resource in resources)


def authorize_stop(path, method, query, body, book, seat):
    """Live frontend Stop endpoint; require an exact owned conversation."""
    if path != 'backend-api/stop_conversation':
        return True
    if method != 'POST' or query:
        return False
    try:
        document = json.loads(body)
    except (ValueError, UnicodeError):
        return False
    if not isinstance(document, dict):
        return False
    conversation = document.get('conversation_id')
    return (isinstance(conversation, str) and bool(conversation)
            and not conversation.startswith('local-chatgpt:') and book.owns(conversation, seat))


def authorize_share(path, method, body, book, seat):
    """A public link may only be created for this authorized tenant's conversation."""
    if path not in ('backend-api/share/create','backend-api/share/v2/create','backend-api/share/post'):
        return True
    if method!='POST':return False
    try:document=json.loads(body)
    except (ValueError,UnicodeError):return False
    if not isinstance(document,dict):return False
    if path == 'backend-api/share/post':
        attachments = document.get('attachments_to_create')
        if set(document) != {'attachments_to_create'} or not isinstance(attachments, list) or not 1 <= len(attachments) <= 20:
            return False
        for attachment in attachments:
            if not isinstance(attachment, dict) or set(attachment) != {'conversation_id', 'kind', 'message_ids'}:
                return False
            cid = attachment['conversation_id']
            ids = attachment['message_ids']
            if (attachment['kind'] != 'message_slice' or not isinstance(cid, str) or not cid
                    or not book.owns(cid, seat) or not isinstance(ids, list) or not 1 <= len(ids) <= 100
                    or not all(isinstance(value, str) and re.fullmatch(r'[A-Za-z0-9_-]{1,128}', value) for value in ids)):
                return False
        return True
    cid=document.get('conversation_id')
    return isinstance(cid,str) and bool(cid) and book.owns(cid,seat)


def authorize_preferences(path, method, query, body):
    """Validate measured Webchat mutations; never grant generic account writes."""
    if path not in ('backend-api/settings/account_user_setting', 'backend-api/user_system_messages') or method in SAFE_METHODS:
        return True
    if method != 'PATCH':
        return False
    if path == 'backend-api/settings/account_user_setting':
        pairs=list(query.multi_items())
        return (not body and len(pairs)==2 and {k for k,v in pairs}=={'feature','value'}
                and query.get('feature')=='m3m' and query.get('value') in ('true','false'))
    if query:
        return False
    def unique(pairs):
        result={}
        for key,value in pairs:
            if key in result:raise ValueError('duplicate field')
            result[key]=value
        return result
    try:
        data=json.loads(body,object_pairs_hook=unique)
    except (ValueError,UnicodeDecodeError):
        return False
    allowed={'traits_model_message','name_user_message','role_user_message','other_user_message'}
    return (isinstance(data,dict) and bool(data) and set(data)<=allowed
            and all(isinstance(v,str) and len(v)<=16000 for v in data.values()))
