"""M0 configuration: one upstream origin, one egress, one credential bundle.

Read from the environment plus the harvested credential file. There is exactly
one account here on purpose. Multi-account routing is a later milestone; the one
invariant that has to hold from the first line of code is that a conversation is
pinned to a single account, and with one account that is trivially true.

No secret is ever logged by this module.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import stat
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from .identity import Client

DEFAULT_CREDS = pathlib.Path.home() / ".chatshare" / "creds" / "latest.json"

SESSION_COOKIE = "__Secure-next-auth.session-token"

# Hosts the official frontend recognises as "itself". Copied out of the bundle
# rather than guessed:
#     QQe = new Set(["chatgpt.com","www.chatgpt.com","chat.openai.com"])
#     Wue() = location.origin === "https://chatgpt.com" || "https://us.chatgpt.com"
# Every absolute URL on one of these hosts has to be pulled back onto our
# origin, or the browser leaves us and talks to the official site directly.
OFFICIAL_HOST_RE = r"(?:www\.|us\.)?chatgpt\.com|chat\.openai\.com"

# Deep research is not part of the chat page. It is an official ecosystem widget
# — a separate little app loaded in an iframe from its own host. That host is a
# subdomain of `web-sandbox.oaiusercontent.com`, and we serve it back under
# `<our-origin>/sandbox` so the widget and the page that embeds it share an
# origin. They have to: the widget announces itself to its parent with a
# hardcoded `postMessage` targetOrigin, and when that does not match the parent's
# real origin the browser drops every message **silently** — the guide page
# loads, the runtime runs, and the panel just never grows out of its placeholder
# height.
SANDBOX_HOST = "web-sandbox.oaiusercontent.com"
SANDBOX_PREFIX = "/sandbox"

# A third official host, and the one that does not announce itself: the ad/OBI
# sync endpoint. Nothing in the bundle's host list mentions it, so the host regex
# above never covered it and it stayed in the page as an absolute URL —
# `fetch("https://bzr.openai.com/v1/obi/sync", {mode:"cors", credentials:"include"})`.
# From the official origin that is a cross-origin call the host permits. From
# ours it is a cross-origin call the host does not, so it rejects, the rejection
# is unhandled in the bundle, and **the app never boots**: measured, zero API
# calls and no composer, with "Content failed to load" as the only symptom.
BAZAAR_HOST = "bzr.openai.com"
BAZAAR_ORIGIN = f"https://{BAZAAR_HOST}"

# A fourth, and the one that decides whether a passenger without a proxy can
# read a reply at all. Measured on 2026-10-14: upstream renders ordinary replies
# through a widget ("DIL") that runs in a hidden, sandboxed iframe loaded from
#
#     https://cdn.platform.openai.com/deployments/dil/v14/runner.html
#
# and that host answers **403 to mainland China addresses** — from a direct
# connection here it is 403, from the server and through a proxy it is 200. The
# frame never starts, and every reply shows "此回复无法加载" although it was
# generated and is stored. Routing that one host through a proxy and nothing
# else turned the same page from "无法加载" into readable replies, twice.
#
# So it moves onto our own name, like the others, but onto a **subdomain** of
# ours rather than a path: the runner loads its module from `/assets/dil/…` by a
# root-relative URL and permits scripts from `'self'`, so it has to be the root
# of some origin, and our root already belongs to the chat page.
RUNNER_HOST = "cdn.platform.openai.com"
RUNNER_ORIGIN = f"https://{RUNNER_HOST}"
RUNNER_LABEL = "dil"


@dataclass(frozen=True)
class Settings:
    upstream_origin: str
    proxy: str | None
    cookies: dict[str, str]
    user_agent: str
    originator: str
    cookie_expires: dict[str, float] | None = None
    access_token: str = ""
    account_id: str = ""
    # Logging v2: slot of the account these settings serve (empty if none).
    slot_id: str = ""
    plan_type: str = ""
    # Where the server-only state lives: the ownership ledger and the seat
    # allowances, one file per upstream account under it. Server-side and
    # writable, and *not* under anything the deploy script syncs — `rsync
    # --delete` has already eaten a server-only directory once on this host
    # (see DEPLOY.md).
    state_dir: str = ""
    # Debug switch: features whose per-seat share is not enforced (comma list,
    # or "all"). The seat then rides the account's own remaining number, which
    # is what an operator wants while testing the feature itself. Empty is the
    # product behaviour: the share is enforced.
    quota_off: str = ""
    # Whether Work's fixed 20%-per-seat estimate may refuse a send. Off by
    # default: the estimate locked a paying seat out for days while upstream
    # reported 0% used, so it keeps counting and polling but does not block
    # until `MIRROR_WORK_QUOTA_ENFORCE=1` turns enforcement back on.
    work_quota_enforce: bool = False
    # Public-benefit admission mode. The public site turns this on with
    # `MIRROR_PUBLIC_BENEFIT=1`; it is off for the commercial site.
    #
    # This is the same carpool the commercial build calls "control": the public
    # site's `carpool_origin` / `carpool_key` / `carpool_public` / `carpool_ready`
    # / `carpool_door` are this build's `control_origin` / `control_key` /
    # `control_public` / `control_ready` / `control_door`. Do not add a second
    # set of settings — the deployment keeps setting `MIRROR_CONTROL*`.
    public_benefit: bool = False
    managed_sessions: bool = False
    support_download_enabled: bool = False
    support_download_operator_key: str = field(default='', repr=False)
    capabilities: tuple = ()
    # What the connection looks like at the TLS level, as a `curl_cffi`
    # impersonation target ("chrome", "chrome124", "safari17_0", …). Empty is
    # `chrome`, which is what every account used while there was one account.
    #
    # Per account, because that is when it starts to matter: two accounts leaving
    # one machine with the same TLS fingerprint and the same user agent are two
    # accounts upstream can link, and linking them is how a pool loses both. The
    # value is an operator's choice (it has to match the browser the credentials
    # were harvested from), so it comes from the pool record rather than from
    # anything this process decides.
    fingerprint: str = ""
    # The language we present upstream. Measured: the page's locale is chosen from
    # this header — the same URL with `zh-CN` comes back `<html lang="zh-CN">` with
    # a Chinese bootstrap, and `ja-JP` comes back Japanese. Our passengers are
    # Chinese, so the browser's own preference is replaced, not forwarded.
    locale: str = "zh-CN,zh;q=0.9"
    # The client identity a slot-backed account presents upstream: UA, locale,
    # timezone, page geometry. `None` means "no VM metadata": that account keeps
    # the old forwarding behaviour (see `identity.py`).
    client: Client | None = None
    sandbox_origin: str = f"https://{SANDBOX_HOST}"
    # 实时通道的**上游主机**。它和 HTTP 不是同一台：上游 /celsius/ws/user
    # 返回的 websocket_url 指向 `wss://ws.chatgpt.com/...`。空值退回
    # upstream_origin，保持测试里本地回显服务器可用。
    ws_origin: str = ""
    # 转发到上游的实时通道上空闲多久发一次协议级 ping。实测（2026-11-04，验收
    # 镜像、同一出口）：不保活的连接约 62.9 秒被路径回收；每 20 秒 ping 的
    # 连接活到 146.4 秒的实验截止。0 表示关闭，用于对照和回退。这是**预防**，
    # 不是存活检测：curl_cffi 自己回 pong，recv() 不把控制帧交给应用。
    ws_keepalive_seconds: float = 20.0
    # Where the reply widget's runner really lives. A setting only so the tests
    # can point it at their fake; production never changes it. See RUNNER_HOST.
    runner_origin: str = RUNNER_ORIGIN
    # The hostname **our** runner answers on. Empty derives it from the public
    # origin as `<label>.<that host>`, which is right only when the public origin
    # is one level under a domain we own.
    #
    # Ours is not: the chat page is `chat.chatshare.tv`, so the derived name
    # would be `dil.chat.chatshare.tv` — two levels, and Cloudflare's free
    # certificate covers one. Two levels therefore cannot go through Cloudflare,
    # and measured from a mainland connection the difference is the whole
    # problem: 12–15 KB/s direct against 577 KB/s–3.3 MB/s through the edge.
    runner_public: str = ""
    # The origin the browser actually uses, when it differs from the Host header
    # we are reached at. Needed because the frontend loads the deep research
    # widget from `<label>.<sandbox host>`, so requests arrive at names like
    # `connector-openai-deep-research.<our host>` — a reception desk, not the
    # site. Without this we cannot tell the reception desk from the real thing.
    public_origin: str | None = None
    # The carpool site, and the key for talking to it server-to-server. A
    # passenger arrives at `/enter?t=<ticket>` and this process trades the ticket
    # for a seat over that origin — the browser never sees the seat.
    #
    # Both empty is the local-development shape: no carpool site, and the
    # stand-in seat page (below) is how a seat is chosen.
    control_origin: str = ""
    control_key: str = ""
    # The carpool site as a *browser* reaches it, for every link and redirect
    # this process hands out. Separate from `control_origin` because production
    # reaches the site over the host loopback, and a link to that in a page is a
    # link to nowhere — the "回到 ChatShare" button pointed at a private address
    # until this existed. Empty means the two are the same.
    control_public: str = ""
    # Customer authorization entry, independent of the control admin UI.
    entry_url: str = ""
    # Whether the stand-in seat page is served. It lets anybody click any seat,
    # which is exactly right for walking the isolation locally and exactly wrong
    # in production, so production turns it off explicitly.
    seat_page: bool = True

    def __post_init__(self):
        if self.entry_url:
            url = urlsplit(self.entry_url)
            if (url.scheme not in ('http', 'https') or not url.hostname
                    or url.username or url.password or url.query or url.fragment
                    or any(c.isspace() or ord(c) < 32 for c in self.entry_url)):
                raise ValueError("MIRROR_ENTRY_URL must be an absolute HTTP(S) URL without credentials, query or fragment")

    @property
    def authorization_entry(self) -> str:
        return self.entry_url or (self.control_door + "/admin/access" if self.control_door else "")

    @property
    def runner_site(self) -> str:
        """The hostname our runner subdomain answers on."""
        if self.runner_public:
            return urlsplit(self.runner_public).netloc.lower() or self.runner_public.lower()
        if not self.public_origin:
            return ""
        host = urlsplit(self.public_origin).netloc.lower()
        return f"{RUNNER_LABEL}.{host}" if host else ""

    @property
    def control_ready(self) -> bool:
        return bool(self.control_origin and self.control_key)

    @property
    def control_door(self) -> str:
        return self.control_public or self.control_origin


def session_cookies(secret: str) -> dict[str, str]:
    """Unwrap a stored session token into the cookies upstream expects.

    The stored form is `sess-<chunk0>|||<chunk1>` because that is what the
    harvester writes. NextAuth splits JWEs larger than 4KB across `.<i>` cookie
    names, so the split is not cosmetic: a 4.7 KB token sent whole under the
    bare name is a token upstream cannot read, and the symptom is a page that
    comes back as **logged out** rather than as an error.

    **Public, and used by both ways credentials arrive** — the file on a
    single-account machine, and the per-account answer from the site. They
    drifted once: the pool path took only the cookie jar and dropped this, so
    the mirror presented one cookie (`oai-did`) and every page upstream rendered
    was the signed-out one. One function, both callers.
    """
    if secret.startswith("sess-"):
        secret = secret[len("sess-"):]
    pieces = [piece for piece in secret.split("|||") if piece]
    if not pieces:
        return {}
    if len(pieces) == 1:
        return {SESSION_COOKIE: pieces[0]}
    return {f"{SESSION_COOKIE}.{index}": piece for index, piece in enumerate(pieces)}


def _ws_keepalive_seconds(raw: str | None) -> float:
    """How often to ping the upstream realtime socket. See Settings."""
    if raw is None or not raw.strip():
        return 20.0
    try:
        value = float(raw)
    except ValueError:
        # A typo must not silently disable a protection the operator asked for.
        return 20.0
    if value <= 0:
        return 0.0
    return min(value, 300.0)


def load_settings() -> Settings:
    """读进程级设置。

    ## 凭据文件现在是可选的，而且只在单号形态下才读

    多号之后凭据随号走（`accounts.py`），进程自己不再需要一份。所以：

      * 文件在 → 读它，这台机器跑单号形态（笔记本、测试、还没迁的那个部署）；
      * 文件不在、但配了业务站 → 池子形态，凭据一个个从业务站取；
      * **两个都没有 → 报错**。不是「跑起来但谁也进不去」：那种失败会在
        第一个乘客点「进入聊天」的时候才出现，而那时它看起来像聊天坏了。
    """
    path = pathlib.Path(os.environ.get("MIRROR_CREDS", DEFAULT_CREDS))
    # Two names for one thing. The commercial deployment sets `MIRROR_CONTROL*`;
    # the public deployment has always set `MIRROR_CARPOOL*`. The unified image
    # must be a drop-in for both, so it accepts either — and failing to accept
    # both is not a cosmetic problem: measured 2026-11-20, the public compose
    # file set only MIRROR_CARPOOL and the unified image refused to start with
    # "no upstream account available".
    control_origin = (os.environ.get("MIRROR_CONTROL")
                      or os.environ.get("MIRROR_CARPOOL") or "").rstrip("/")
    control_key = (os.environ.get("MIRROR_CONTROL_KEY")
                   or os.environ.get("MIRROR_CARPOOL_KEY") or "")
    control_public = (os.environ.get("MIRROR_CONTROL_PUBLIC")
                      or os.environ.get("MIRROR_CARPOOL_PUBLIC") or "")
    if control_origin:
        if not control_key:
            raise ValueError("MIRROR_CONTROL_KEY (or MIRROR_CARPOOL_KEY) is required "
                             "with MIRROR_CONTROL (or MIRROR_CARPOOL)")
        record = {}
    elif path.exists():
        record = json.loads(path.read_text(encoding="utf-8"))
    else:
        raise FileNotFoundError(
            f"{path} 不存在，也没有配 MIRROR_CONTROL——没有任何上游号可用")

    cookies = {str(k): str(v) for k, v in (record.get("jar") or {}).items() if v}
    cookies.update(session_cookies(record.get("session_token_v2", "")))
    public_benefit = os.environ.get("MIRROR_PUBLIC_BENEFIT") == "1"
    state_dir = (os.environ.get("MIRROR_STATE") or "").rstrip("/")
    support_flag = os.environ.get('MIRROR_SUPPORT_DOWNLOAD')
    support_key = os.environ.get('MIRROR_SUPPORT_DOWNLOAD_OPERATOR_KEY', '') if support_flag == '1' else ''
    if control_origin and not public_benefit and state_dir and support_flag is None:
        support_key = _mounted_support_key(pathlib.Path(state_dir) / 'support-download.key')
    from .capabilities import load as load_capabilities
    return Settings(
        upstream_origin=os.environ.get("MIRROR_UPSTREAM", "https://chatgpt.com"),
        ws_origin=(os.environ.get("MIRROR_WS_ORIGIN") or "wss://ws.chatgpt.com"),
        ws_keepalive_seconds=_ws_keepalive_seconds(
            os.environ.get("MIRROR_WS_KEEPALIVE_SECONDS")),
        proxy=os.environ.get("MIRROR_PROXY") or None,
        cookies=cookies,
        # The UA is pinned, not forwarded from the browser: cf_clearance is
        # bound to the user agent string that earned it.
        user_agent=record.get("user_agent") or "",
        originator=record.get("originator") or "chatgpt.com",
        access_token=record.get("access_token") or "",
        account_id=record.get("account_id") or "",
        plan_type=(record.get("plan_type") or "").lower(),
        locale=os.environ.get("MIRROR_LOCALE") or "zh-CN,zh;q=0.9",
        public_origin=(os.environ.get("MIRROR_PUBLIC_ORIGIN") or "").rstrip("/") or None,
        state_dir=state_dir,
        # Public benefit has no per-visitor allowance: the site's own lease is
        # the quota (public does this at config.py:266). Managed commercial
        # sessions keep doing what they did when this flag is off.
        quota_off=("all" if (public_benefit or control_origin)
                   else os.environ.get("MIRROR_QUOTA_OFF") or ""),
        work_quota_enforce=(os.environ.get("MIRROR_WORK_QUOTA_ENFORCE") or "").strip().lower()
        in ("1", "true", "yes"),
        public_benefit=public_benefit,
        managed_sessions=bool(control_origin),
        support_download_enabled=support_flag == '1' or (support_flag is None and bool(support_key)),
        support_download_operator_key=support_key,
        capabilities=load_capabilities(os.environ.get("MIRROR_CAPABILITIES", "")),
        control_origin=control_origin,
        control_key=control_key,
        control_public=control_public.rstrip("/"),
        entry_url=(os.environ.get("MIRROR_ENTRY_URL") or "").strip(),
        runner_public=(os.environ.get("MIRROR_RUNNER_PUBLIC") or "").strip(),
        # Opt-out rather than opt-in: a fresh checkout should be walkable, and
        # production states its intent in the compose file.
        seat_page=(os.environ.get("MIRROR_SEAT_PAGE") or ("0" if control_origin else "1")) not in ("0", "false", "no"),
    )


def _mounted_support_key(path: pathlib.Path) -> str:
    """Explicit operator opt-in through a private file on the existing state mount."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            info = os.fstat(fd)
            if (not stat.S_ISREG(info.st_mode) or not 32 <= info.st_size <= 130 or info.st_uid != os.geteuid()
                    or stat.S_IMODE(info.st_mode) not in (0o400, 0o600)):
                return ''
            key = os.read(fd, 130).strip()
        finally:
            os.close(fd)
    except OSError:
        return ''
    return key.decode('ascii') if re.fullmatch(rb'[A-Za-z0-9_-]{32,128}', key) else ''
