"""The complete set of response rewrites. Everything else is byte-for-byte.

There are three, and only three:

  1. absolute URLs on the official hosts are pulled back onto our origin,
  2. `Set-Cookie` loses its Domain attribute,
  3. hop-by-hop headers are dropped (transport hygiene, not a rewrite).

The DOM, the identity, the conversation history and the message payloads are all
passed through untouched. Every rewrite added here is a new way for an upstream
change to break us, so the bar for adding one is a reproduced failure with a
failing test beside it.

Why the JS bundles are rewritten too: the frontend computes its API base
relative to `location.origin` when it believes it is on the official site
(`Wue()`), but it also hardcodes absolute official URLs for other paths
(`b3t()` returns `https://chatgpt.com/backend-anon`, submit, telemetry). Those
hardcoded ones escape us unless they are rewritten, and escaping means the
browser hits the official site cross-origin.
"""
from __future__ import annotations

import json
import re
from urllib.parse import urlsplit

from .config import (
    BAZAAR_HOST,
    OFFICIAL_HOST_RE,
    RUNNER_HOST,
    RUNNER_LABEL,
    SANDBOX_HOST,
    SANDBOX_PREFIX,
)

# Protocol-relative, absolute, websocket, and the JSON-escaped form of the
# slashes (`https:\/\/chatgpt.com`), which appears inside serialised payloads.
_OFFICIAL_URL = re.compile(
    rf"(?P<lead>https?:|wss:)?(?P<slashes>//|\\/\\/)(?:{OFFICIAL_HOST_RE}|ws\.chatgpt\.com)(?=[/:?#\"'`\s\\]|$)"
)

# Content types whose bodies can carry an official absolute URL. Streams are
# never in this set: rewriting a `text/event-stream` would have to buffer it,
# and buffering a stream is the classic way to make a chat page answer nothing.
REWRITABLE_PREFIXES = (
    "text/html",
    "text/css",
    "text/javascript",
    "text/plain",
    "text/x-component",
    "application/json",
    "application/javascript",
    "application/x-javascript",
    "application/manifest+json",
)

# RFC 7230 hop-by-hop headers plus the ones that stop being true once we are the
# ones speaking to the client.
HOP_BY_HOP = frozenset({
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "transfer-encoding", "upgrade",
})

# Request headers we must recompute rather than forward.
#
# Deliberately short. Everything else the browser sends goes through untouched,
# including `Accept-Encoding` and the `sec-ch-ua` / `sec-fetch-*` families —
# because a Chrome TLS fingerprint paired with headers a Chrome would not send is
# itself the signal that earns a Cloudflare challenge. Measured, not theorised:
# overriding `Accept-Encoding` to `identity` was enough to turn a 200 into a
# 403 challenge on this very account, and the repair was to stop overriding it.
#
# `origin` and `referer` are in the drop set because they name *our* host, and
# they are re-added explicitly once the destination is known — `referer` whenever
# the client sent one, `origin` only on a write. Leaving them to the copy loop
# would forward `Origin: http://our-host` to the upstream verbatim.
#
# `authorization` is dropped for a different reason: the browser holds only a
# stand-in token, and the real one is stamped on by the gate. It has to be
# dropped rather than overwritten, because HTTP/2 header names arrive lowercased
# — leaving it to the copy loop produces *two* Authorization headers, and
# Cloudflare answers a duplicated header with a bare 400.
#
# The `cf-*` / `x-forwarded-*` / `cdn-loop` family is that same argument taken a
# step further. They are headers a *proxy* adds to describe the hop it just made,
# not headers the browser sent — a real Chrome reaching chatgpt.com sends none of
# them — so relaying them makes our request look like something it is not, and one
# of them is not merely suspicious but fatal. Measured on this deployment, same
# URL and same session, a few seconds apart:
#
#     baseline                        200
#     + CF-Connecting-IP: 1.2.3.4     403     <- upstream Cloudflare refuses
#     + X-Forwarded-For: 1.2.3.4      200
#     + CDN-Loop / CF-Ray             200
#
# The 403 is the whole page, and it is what this set actually cost: once the
# domain sits behind Cloudflare, every request reaching the origin carries
# `CF-Connecting-IP` naming the real passenger; the mirror relayed it to
# chatgpt.com; chatgpt.com's own Cloudflare saw a client address that could not
# be ours and answered 403 instead of the app. Fifteen of seventeen page loads
# in one hour came back that way.
REQUEST_DROP = frozenset({
    "x-chatshare-binding",  # document expectation is local-only, never upstream
    "host", "content-length", "cookie", "origin", "referer", "authorization",
    "cf-connecting-ip", "cf-ew-via", "cf-ipcountry", "cf-ray", "cf-request-id",
    "cf-visitor", "cf-worker", "true-client-ip", "cdn-loop",
    "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto",
    # 跳板/OVH 自己加的内部代理头；浏览器从不发送。留在出站请求里等于告诉
    # 上游「这一跳后面还有代理」。
    "x-real-ip",
})


# Absolute URLs are not the only place the official host appears. The frontend
# also decides things from *bare* hostname literals, and the consequence is not
# cosmetic:
#
#     r(){ return location.hostname === "chatgpt.com"
#              || location.hostname.endsWith(".chatgpt.com") }
#     a(){ return localStorage["codex.browser.apiBaseUrl"]
#              || (r() ? "/backend-api" : "/__codex-api") }
#
# With a URL-only rewrite both comparisons are false, the API base becomes
# `/__codex-api`, and the page asks upstream for a path that does not exist —
# which is what "We couldn't load your account" actually is. The lie has to be
# told uniformly: from the page's point of view it *is* on the official origin,
# so every literal naming it moves too.
#
# The lookarounds keep the match to a whole hostname. The leading group swallows
# any subdomain, so `us.chatgpt.com` moves as one piece; the boundaries reject
# `notchatgpt.com` (preceded by a letter) and `chatgpt.com.evil.test` (followed
# by one), while still matching the bare suffix literal `".chatgpt.com"`.
_OFFICIAL_BARE = re.compile(
    r"(?<![A-Za-z0-9-])(?:[A-Za-z0-9-]+\.)*(?:chatgpt\.com|chat\.openai\.com)(?![A-Za-z0-9.-])"
)

# The deep research widget's own host, in URL form and as a bare hostname. Both
# shapes turn up: the descriptor and the app metadata carry it as a full URL,
# while bundle constants tend to name the bare domain.
_SANDBOX_BASE = rf"(?:[A-Za-z0-9-]+\.)*{re.escape(SANDBOX_HOST)}"
_SANDBOX_URL = re.compile(rf"(?P<lead>https?:|wss:)?(?P<slashes>//|\\/\\/){_SANDBOX_BASE}")
_SANDBOX_BARE = re.compile(rf"(?<![A-Za-z0-9-]){_SANDBOX_BASE}(?![A-Za-z0-9.-])")

# The sandbox domain as a **suffix**, which is a different shape from the host
# and was missed for exactly that reason. The page decides whether a frame or a
# message belongs to the sandbox by matching the *domain*:
#
#     t.hostname.endsWith(`.oaiusercontent.com`)
#     /^[a-z0-9-]+\.oaiusercontent\.com$/i.test(t.hostname)
#
# The second is precisely the `<label>.<sandbox host>` shape — which is what our
# widget's hostname is, except that it ends in our domain. Left alone, the page
# does not recognise its own widget: measured, the handshake arrived and nothing
# answered it, and the deep research panel stayed a 24-pixel grey bar.
#
# `files.oaiusercontent.com` is deliberately **not** rewritten and must not be:
# it is a real upload host the browser talks to directly, and our name does not
# serve it. The lookbehind is what separates the two — a label before the dot
# means a subdomain of theirs, while a quote or a backslash means a predicate
# about the domain.
_SANDBOX_SUFFIX = re.compile(
    r"(?<![A-Za-z0-9-])(?P<dot>\\?\.)oaiusercontent(?P<dot2>\\?\.)com")

# The ad/OBI sync host, URL form only. Deliberately *not* a bare-hostname rule:
# nothing compares this host against `location.hostname`, so the only thing that
# needs moving is the absolute URL the fetch is built from — and a bare rewrite
# would additionally corrupt any prose or key that happens to name it.
_BAZAAR_URL = re.compile(rf"(?P<lead>https?:)?(?P<slashes>//|\\/\\/){re.escape(BAZAAR_HOST)}")

# The reply widget's runner host, URL form only, for the same reason as the ad
# host. It moves to `<RUNNER_LABEL>.<our host>` rather than to our origin: the
# runner is the root of its own origin (see config.RUNNER_HOST).
_RUNNER_URL = re.compile(
    rf"(?P<lead>https?:)?(?P<slashes>//|\\/\\/){re.escape(RUNNER_HOST)}(?![A-Za-z0-9.-])")

# What `_sub_near` searches for. Each one is a substring of every host its
# pattern can match — the bare host of `www.`/`us.`-prefixed forms is the same
# literal — so no match can begin outside a window found with these.
_OFFICIAL_NEEDLES = ("chatgpt.com", "chat.openai.com")
_SANDBOX_NEEDLES = (SANDBOX_HOST,)
# The suffix rule matches a domain, not a host, so its needle is the domain.
_SANDBOX_SUFFIX_NEEDLES = ("oaiusercontent",)
_BAZAAR_NEEDLES = (BAZAAR_HOST,)
_RUNNER_NEEDLES = (RUNNER_HOST,)

# Asset references inside the sandbox's own bootstrap are root-relative
# (`src="/assets/main-*.js"`). Served under the prefix they have to move with it,
# or the browser asks our root for them, gets a 404, and the module never runs.
_ASSET_REF = re.compile(r"(?<=[\"'(])/assets")


def _sub_near(text: str, pattern: re.Pattern[str], replacement, needles: tuple[str, ...],
              pad: int = 512) -> str:
    """Apply a host rewrite only where a match could begin.

    The four passes below are each a full scan of the body, and the scan is the
    entire cost. Measured on one real bundle, 5.5 MB: 149 + 147 + 117 + 117 =
    **757 ms of CPU per asset**, with the GIL held for all of it — Python's `re`
    does not release it — so every other request in the process waits. With six
    bundles in flight, an API call that answers in 150 ms was measured at 3.4
    seconds. That is the whole of this mirror's DOMContentLoaded gap against the
    official site.

    And almost all of it was wasted. The bundle that cost 757 ms contains thirteen
    occurrences of `chatgpt.com` and **not one is a hostname** — they are i18n
    message ids:

        `chatgpt.composer.unified_menu.upload…`

    which the boundary assertions in the patterns correctly refuse to match, so
    the passes rewrote nothing at all. `needs_rewrite`'s substring gate cannot
    tell the difference; a match can. Every match necessarily *contains* the host
    it is looking for, so the regex only has to look near one — and `str.find` is
    C-speed, while a bundle carries a handful of occurrences. A 5.5 MB scan
    becomes a few hundred bytes.
    """
    pieces: list[str] = []
    cursor = 0
    while True:
        position = -1
        for needle in needles:
            found = text.find(needle, cursor)
            if found >= 0 and (position < 0 or found < position):
                position = found
        if position < 0:
            break
        lo = max(cursor, position - pad)
        # A match may begin before the needle: a URL carries `https://` in front
        # of it, and the bare form carries a subdomain chain. Widening back to the
        # start of the token keeps the window from cutting one of those in half.
        while lo > cursor and (text[lo - 1].isalnum() or text[lo - 1] in ".-"):
            lo -= 1
        hi = min(len(text), position + pad)
        pieces.append(text[cursor:lo])
        pieces.append(pattern.sub(replacement, text[lo:hi]))
        cursor = hi
    pieces.append(text[cursor:])
    return "".join(pieces)


# Exact upstream sandbox-validator shape, including its credential rejection
# and label-boundary check. Do not alter unrelated URL validators in a bundle.
_SANDBOX_VALIDATOR = re.compile(
    r'""!==(?P<url>[A-Za-z_$][\w$]*)\.port\|\|""!==(?P=url)\.username'
    r'\|\|""!==(?P=url)\.password\?null:\((?P<temp>[A-Za-z_$][\w$]*)='
    r'(?P=url)\.hostname,\[(?P<domain>[A-Za-z_$][\w$]*)\]\.some\('
    r'(?P<item>[A-Za-z_$][\w$]*)=>(?P=temp)===(?P=item)\|\|'
    r'(?P=temp)\.endsWith\(`\.\$\{(?P=item)\}`\)\)\)'
)


# Observed F6 skybridge validator in 955979.a4287e5621.js (2026-10-21).
# Match only this shape and its nearby original sandbox declaration; never
# rewrite a general URL port validator.
_SKYBRIDGE_VALIDATOR = (
    '""!==n.port||""!==n.username||""!==n.password||!function(e){'
    'let{allowStaging:t=!1}=arguments.length>1&&void 0!==arguments[1]?arguments[1]:{},'
    'n=[s];return t&&n.push(l),n.some(t=>e===t||e.endsWith(`.${t}`))}'
    '(n.hostname,{allowStaging:t})'
)


def _rewrite_sandbox_validator(text: str, origin: str) -> str:
    parsed = urlsplit(origin)
    if parsed.port is None:
        return text
    port = "" if (parsed.scheme, parsed.port) in (("https", 443), ("http", 80)) else str(parsed.port)

    def replace(match: re.Match[str]) -> str:
        # Bind this validator to a nearby sandbox constant, before host rewrites.
        declaration = re.compile(
            rf'(?<![\w$]){re.escape(match["domain"])}="{re.escape(SANDBOX_HOST)}"'
        )
        if not declaration.search(text[max(0, match.start() - 4096):match.start()]):
            return match[0]
        result = match[0].replace(f'""!=={match["url"]}.port', f'"{port}"!=={match["url"]}.port', 1)
        return result.replace(f'{match["url"]}.hostname', f'{match["url"]}.host', 1)

    text = _SANDBOX_VALIDATOR.sub(replace, text)
    start = text.find(_SKYBRIDGE_VALIDATOR)
    if start >= 0 and f's="{SANDBOX_HOST}"' in text[max(0, start - 4096):start]:
        rewritten = _SKYBRIDGE_VALIDATOR.replace('""!==n.port', f'"{port}"!==n.port', 1)
        rewritten = rewritten.replace('(n.hostname,', '(n.host,', 1)
        text = text[:start] + rewritten + text[start + len(_SKYBRIDGE_VALIDATOR):]
    return text


def rewrite_text(text: str, origin: str, runner_site: str = "") -> str:
    """Point everything that names the official origin at `origin`.

    WebSocket schemes are preserved: a `wss://` endpoint cannot be expressed as
    an `https://` one. Every other scheme is normalised to our own origin's
    scheme, because that is where the browser actually is. Sending an `https://`
    URL to a client we are serving over http (or the reverse) is a broken link
    at best and mixed content at worst.

    Two shapes need two different targets, and mixing them up is invisible until
    it breaks something far away:

      * a **URL** needs host *and port* — `http://127.0.0.1:8899`;
      * a **bare hostname** is compared against `location.hostname`, which never
        carries a port, so it must be rewritten to the hostname alone. Writing
        `"127.0.0.1:8899"` into a `location.hostname === "…"` comparison makes it
        false forever, the frontend picks `/__codex-api`, and the page reports
        that it cannot load the account.
    """
    host = origin.split("://", 1)[1]
    hostname = host.split(":", 1)[0]

    def replace(match: re.Match[str]) -> str:
        lead = match.group("lead")
        if not lead:
            return f"{match.group('slashes')}{host}"
        scheme = lead[:-1].lower()
        if scheme in ("ws", "wss"):
            return f"{scheme}://{host}"
        return origin

    def replace_suffix(match: re.Match[str]) -> str:
        # The escaped form is a regex in the page's own source; producing an
        # unescaped host there would leave `.` matching any character, which is
        # a predicate that says yes to the wrong things.
        if match.group("dot") == r"\.":
            return "\\." + hostname.replace(".", "\\.")
        return "." + hostname

    def replace_sandbox(match: re.Match[str]) -> str:
        # Only the **host** is useful here. The frontend keeps the sandbox
        # origin's hostname and prepends the connector's own label to it
        # (`<label>.<host>/`), discarding any path we might add — so a prefix
        # written here would never survive. See `receive_subdomain` in app.py
        # for what happens once that labelled name reaches us.
        if match.group("lead"):
            return origin
        return f"{match.group('slashes')}{host}"

    def replace_runner(match: re.Match[str]) -> str:
        # The name is configured when the public origin is not one level under a
        # domain we own (see `Settings.runner_public`); otherwise the label form
        # derived from the public host is what a browser would have built.
        site = runner_site or f"{RUNNER_LABEL}.{host}"
        if not match.group("lead"):
            return f"{match.group('slashes')}{site}"
        # The slashes are kept as they came: inside a JSON string they are
        # escaped, and unescaping them here would change that string's bytes.
        return f"{origin.split('://', 1)[0]}:{match.group('slashes')}{site}"

    if SANDBOX_HOST in text:
        text = _rewrite_sandbox_validator(text, origin)
    text = _sub_near(text, _OFFICIAL_URL, replace, _OFFICIAL_NEEDLES)
    text = _sub_near(text, _SANDBOX_URL, replace_sandbox, _SANDBOX_NEEDLES)
    text = _sub_near(text, _OFFICIAL_BARE, hostname, _OFFICIAL_NEEDLES)
    text = _sub_near(text, _SANDBOX_BARE, host, _SANDBOX_NEEDLES)
    # After the host rules, so `web-sandbox.oaiusercontent.com` has already moved
    # and only the suffix predicates are left.
    text = _sub_near(text, _SANDBOX_SUFFIX, replace_suffix, _SANDBOX_SUFFIX_NEEDLES)
    text = _sub_near(text, _RUNNER_URL, replace_runner, _RUNNER_NEEDLES)
    return _sub_near(text, _BAZAAR_URL, replace, _BAZAAR_NEEDLES)


def prefix_sandbox_assets(text: str) -> str:
    """Move the sandbox's root-relative asset references under the prefix."""
    return _ASSET_REF.sub(SANDBOX_PREFIX + "/assets", text)


# Cheap needles that tell whether a body is worth rewriting at all. A substring
# scan is C-speed and runs in one pass; the four regex passes below are the
# expensive part. Most of the ~250 assets a page pulls contain no official host,
# and paying full rewrite cost on every one of them is pure latency.
_NEEDLES = (b"chatgpt.com", b"chat.openai.com", b"web-sandbox", b"bzr.openai.com",
            RUNNER_HOST.encode())


def needs_rewrite(raw: bytes) -> bool:
    return any(needle in raw for needle in _NEEDLES)


def rewrite_policy(value: str, origin: str, runner_site: str = "") -> str:
    """A Content-Security-Policy names the hosts a page is allowed to reach.

    Moving the host is not enough. A CSP host-source carries a scheme too, so
    `https://*.web-sandbox.oaiusercontent.com` becomes `https://*.<us>` — which
    does not match the http frame we actually serve, and the browser enforces
    the mismatch by refusing the frame before any request is made. The scheme has
    to move with the host.

    WebSocket schemes are left alone: `wss://` has no http equivalent.

    **A wildcard over their content domain is kept, not moved.** The suffix
    rule exists for the page's own predicates, and applied to a policy it turns
    `*.oaiusercontent.com` into `*.<us>` — which quietly withdraws permission
    from every real host under it. Uploads go straight from the browser to
    `sdmntpr<region>.oaiusercontent.com`; measured on 2026-10-14, every upload
    PUT was refused by the page's own policy (`connect-src`), with or without a
    proxy, until the original source was put back beside ours.
    """
    return ";".join(_rewrite_directive(part, origin, runner_site)
                    for part in value.split(";"))


# Their content domain as a wildcard source in a policy: `*.oaiusercontent.com`,
# with or without a scheme. Not the sandbox host, which is ours to move.
_CONTENT_WILDCARD = re.compile(r"^(?:https?://)?\*\.oaiusercontent\.com/?$")


def _rewrite_directive(part: str, origin: str, runner_site: str = "") -> str:
    kept = [token for token in part.split() if _CONTENT_WILDCARD.match(token)]
    value = _rewrite_policy_text(part, origin, runner_site)
    value = value + "".join(f" {token}" for token in kept)
    name = part.strip().split(None, 1)[0].lower() if part.strip() else ""
    if name == "connect-src":
        value = _with_websocket_sources(value, origin)
    return value


def _with_websocket_sources(value: str, origin: str) -> str:
    """Allow the page's own WebSocket under `connect-src`.

    `'self'` does **not** cover `wss://<our host>`: CSP compares schemes, and an
    https document's self is https only. Upstream's policy lists our host with
    `https://` (and a scheme-less `*.<host>`, which inherits the document
    scheme), so every `wss://<our host>/p3/ws/...` connection is refused before
    it starts — measured 2026-11-21 in the deep research widget, which then sits
    on a spinner forever with an empty body.

    Added beside the existing sources rather than replacing them: other real
    origins in the policy (sentry, mapbox, storage) keep their entries.
    """
    tokens = value.split()
    _, host = origin.split("://", 1)
    hostname = host.split(":", 1)[0]
    for source in (f"wss://{host}", f"wss://*.{hostname}"):
        if source not in tokens:
            tokens.append(source)
    return " ".join(tokens)


def _rewrite_policy_text(value: str, origin: str, runner_site: str = "") -> str:
    value = rewrite_text(value, origin, runner_site)
    scheme, host = origin.split("://", 1)
    hostname = host.split(":", 1)[0]
    if host != hostname:
        # A wildcard host-source arrives through the bare-hostname rule, which
        # strips the port on purpose (it exists for `location.hostname`
        # comparisons). In a policy it is a URL and needs the port back.
        value = re.sub(rf"\*\.{re.escape(hostname)}(?![:0-9])", f"*.{host}", value)
    for other in ("https", "http"):
        if other == scheme:
            continue
        value = value.replace(f"{other}://*.{host}", f"{scheme}://*.{host}")
        value = value.replace(f"{other}://{host}", f"{scheme}://{host}")
    return value


def restore_sandbox_origin(text: str, origin: str, runner_site: str = "") -> str:
    """The inverse mapping, applied to request bodies.

    Responses point the sandbox at us; bodies that go upstream have to name the
    real host again. This is not cosmetic: the frontend asks upstream to bless
    the widget URL (`POST /backend-api/ecosystem/url_safe`) before it will render
    it, and upstream blesses only its own hosts — our rewritten address comes
    back `{"safe": false}` and the panel is refused with "could not display".

    Two shapes have to go back, and both are real:

      * the path form we serve under (`<origin>/sandbox`),
      * the **labelled** form the frontend builds from the sandbox hostname
        (`<label>.<our host>`) — restored with its label intact, because that is
        the shape upstream recognises.

    So the sandbox host is mapped in **both** directions, which is one rule
    rather than a special case for one endpoint.
    """
    if not text:
        return text
    host = origin.split("://", 1)[1]
    # The runner's subdomain goes back to the runner's host, not into the
    # sandbox's label space with the others.
    site = runner_site or f"{RUNNER_LABEL}.{host}"
    text = re.sub(rf"https?://{re.escape(site)}(?=[/:?\"'\s]|$)",
                  f"https://{RUNNER_HOST}", text)
    restored = f"https://{SANDBOX_HOST}"
    for local in (f"{origin.rstrip('/')}{SANDBOX_PREFIX}", f"{host}{SANDBOX_PREFIX}"):
        text = text.replace(local, restored)
    labelled = re.compile(
        rf"https?://([A-Za-z0-9-]+)\.{re.escape(host)}(?=[/:?\"'\s]|$)"
    )
    return labelled.sub(rf"https://\1.{SANDBOX_HOST}", text)


def rewritable(content_type: str) -> bool:
    base = (content_type or "").split(";", 1)[0].strip().lower()
    return base.startswith(REWRITABLE_PREFIXES)


def is_stream(content_type: str) -> bool:
    return (content_type or "").split(";", 1)[0].strip().lower() == "text/event-stream"


def public_share_permalink(raw: bytes, origin: str) -> bytes:
    """Keep a created public post on its credential-free upstream public URL.

    Ordinary APIs/assets stay on the mirror. Only the exact permalink field of
    the measured share/post response is restored, never arbitrary body strings.
    """
    try:
        document = json.loads(raw)
    except (ValueError, UnicodeError):
        return raw
    post = document.get("post") if isinstance(document, dict) else None
    value = post.get("permalink") if isinstance(post, dict) else None
    if not isinstance(value, str):
        return raw
    prefix = origin.rstrip("/") + "/s/"
    if not value.startswith(prefix) or not re.fullmatch(r"t_[A-Za-z0-9_-]{1,128}", value[len(prefix):]):
        return raw
    post["permalink"] = "https://chatgpt.com/s/" + value[len(prefix):]
    return json.dumps(document, ensure_ascii=False).encode("utf-8")
