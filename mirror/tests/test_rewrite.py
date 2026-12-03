"""The rewrite rules, tested as rules rather than as code paths.

The dangerous direction is over-rewriting: a rule that is too eager corrupts a
body, and a corrupted body breaks the page in a way that looks like an upstream
outage. So the negative cases here matter as much as the positive ones.
"""
from __future__ import annotations

import time

import pytest
from mirror.cookies import domain_stripped
from mirror.rewrite import (
    needs_rewrite,
    prefix_sandbox_assets,
    restore_sandbox_origin,
    rewritable,
    rewrite_policy,
    rewrite_text,
)

ORIGIN = "https://plus.example.tv"

# The production shape: the widget document is served at `<label>.<apex>`, the
# realtime socket and our injected scripts live at the apex.
APEX = "https://mirror.chatshare.tv"


@pytest.mark.parametrize("raw", [
    "https://chatgpt.com/c/abc",
    "http://chatgpt.com/c/abc",
    "https://www.chatgpt.com/",
    "https://us.chatgpt.com/backend-api",
    "https://chat.openai.com/auth/login",
    "wss://chatgpt.com/backend-api/ws",
    "//chatgpt.com/favicon.ico",
    '{"next":"https:\\/\\/chatgpt.com\\/c\\/def"}',
])
def test_official_urls_move_to_our_origin(raw: str) -> None:
    out = rewrite_text(raw, ORIGIN)
    assert "chatgpt.com" not in out and "chat.openai.com" not in out
    assert "plus.example.tv" in out


def test_bare_hostname_literals_move_too() -> None:
    """The API base is chosen by comparing `location.hostname` against the
    literal `chatgpt.com`. Leaving that literal alone sends the page to
    `/__codex-api`, a path upstream does not have — the failure surfaces as
    "We couldn't load your account" rather than as a 404 anyone would notice.

    **Bare literals get the hostname, without a port.** `location.hostname` never
    carries one, so writing ours in would make the comparison false forever —
    which is exactly the same broken page, wearing a different hat.
    """
    ported = "https://plus.example.tv:8443"
    assert rewrite_text('location.hostname==="chatgpt.com"', ported) == \
        'location.hostname==="plus.example.tv"'
    assert rewrite_text('hostname.endsWith(".chatgpt.com")', ported) == \
        'hostname.endsWith(".plus.example.tv")'
    assert rewrite_text("'https://' + 'chatgpt.com'", ported) == "'https://' + 'plus.example.tv'"
    # A URL, on the other hand, does need the port.
    assert rewrite_text("https://chatgpt.com/x", ported) == "https://plus.example.tv:8443/x"


def test_bare_rewrite_does_not_eat_other_hosts() -> None:
    for raw in ("notchatgpt.com", "cdn.oaistatic.com", "files.oaiusercontent.com",
                "openai.com", "chatgpt.com.evil.test"):
        assert rewrite_text(raw, ORIGIN) == raw, raw


def test_other_hosts_are_left_alone() -> None:
    """Only the hosts the frontend treats as itself. A CDN or a signed file URL
    on another host is reachable directly and rewriting it would break it."""
    for raw in (
        "https://cdn.oaistatic.com/assets/app.js",
        "https://files.oaiusercontent.com/file-abc?se=2026",
        "https://openai.com/policies",
        "https://notchatgpt.com/x",
    ):
        assert rewrite_text(raw, ORIGIN) == raw


def test_sandbox_hosts_move_to_our_host() -> None:
    """Deep research is an iframe app on its own host. It has to be served from
    our origin, otherwise the widget's hardcoded postMessage targetOrigin never
    matches its parent and every message is dropped silently.

    Only the **host** is rewritten. The frontend keeps the hostname and prepends
    the connector's own label to it, discarding any path — so a prefix written
    here would never survive to the browser.
    """
    for raw in (
        "https://web-sandbox.oaiusercontent.com/?app=chatgpt",
        "https://connector-openai-deep-research.web-sandbox.oaiusercontent.com/?app=chatgpt",
        "web-sandbox.oaiusercontent.com",
    ):
        out = rewrite_text(raw, "http://127.0.0.1:8899")
        assert "oaiusercontent.com" not in out, raw
        assert "127.0.0.1:8899" in out, raw
        assert "sandbox" not in out.split("://")[-1], raw


def test_file_hosts_are_not_swept_up_with_the_sandbox() -> None:
    """`files.oaiusercontent.com` carries signed download URLs. Nothing to do
    with the sandbox, and rewriting it would break every attachment."""
    for raw in ("https://files.oaiusercontent.com/file-abc?se=2026",
                "files.oaiusercontent.com"):
        assert rewrite_text(raw, ORIGIN) == raw


def test_sandbox_assets_get_the_prefix() -> None:
    body = '<script type="module" crossorigin src="/assets/main-BfZiUNUl.js"></script>'
    out = prefix_sandbox_assets(body)
    assert 'src="/sandbox/assets/main-BfZiUNUl.js"' in out


def test_policy_scheme_moves_with_the_host() -> None:
    """A CSP host-source carries a scheme. Moving the host alone leaves
    `https://*.<us>`, which does not match the http frame we serve — and the
    browser enforces that by refusing the frame before any request is made, so
    nothing downstream can notice."""
    policy = ("frame-src 'self' https://*.web-sandbox.oaiusercontent.com "
              "https://web-sandbox.oaiusercontent.com wss://*.chatgpt.com")
    out = rewrite_policy(policy, "http://127.0.0.1:8899")
    assert "oaiusercontent.com" not in out
    assert "http://*.127.0.0.1:8899" in out
    assert "http://127.0.0.1:8899" in out
    # A websocket source has no http equivalent and must keep its scheme.
    assert "wss://*.127.0.0.1:8899" in out


def test_bodies_get_the_sandbox_host_back() -> None:
    """Responses point the sandbox at us; bodies going upstream must name the
    real host again. Upstream blesses the widget URL before the frontend will
    render it, and it blesses only its own hosts."""
    origin = "http://127.0.0.1:8899"
    # The labelled form the frontend builds from the sandbox hostname — restored
    # with its label, because that is the shape upstream recognises.
    assert restore_sandbox_origin(
        '{"url":"http://connector-openai-deep-research.127.0.0.1:8899/"}', origin
    ) == '{"url":"https://connector-openai-deep-research.web-sandbox.oaiusercontent.com/"}'
    # The path form we serve under.
    assert restore_sandbox_origin('{"url":"http://127.0.0.1:8899/sandbox/"}', origin) \
        == '{"url":"https://web-sandbox.oaiusercontent.com/"}'
    # Our own origin is not a sandbox address and is left alone.
    assert restore_sandbox_origin('{"url":"http://127.0.0.1:8899/backend-api/me"}', origin) \
        == '{"url":"http://127.0.0.1:8899/backend-api/me"}'


def test_prose_mentioning_the_host_is_also_moved() -> None:
    """Accepted over-reach, recorded here rather than hidden.

    A bare-hostname rewrite cannot tell a JS comparison from a user's message
    that happens to contain the host name. The alternative is a page that cannot
    find its own API, so the prose case is the price. Streams are never
    rewritten, so it can only surface in an echoed JSON payload.
    """
    assert rewrite_text("I use chatgpt.com daily", ORIGIN) == "I use plus.example.tv daily"


def test_websocket_scheme_survives_but_others_follow_our_origin() -> None:
    """A wss:// endpoint has no https:// equivalent, so the scheme is kept.
    Everything else is normalised to our own scheme — the browser is here, not
    on the official origin, and mixed content would be blocked."""
    assert rewrite_text("wss://chatgpt.com/ws", ORIGIN) == "wss://plus.example.tv/ws"
    assert rewrite_text("ws://chatgpt.com/ws", ORIGIN) == "ws://plus.example.tv/ws"
    assert rewrite_text("http://chatgpt.com/c", ORIGIN) == "https://plus.example.tv/c"
    assert rewrite_text("//chatgpt.com/x", ORIGIN) == "//plus.example.tv/x"


def test_the_bound_subscribe_socket_url_comes_back_to_our_host() -> None:
    """The bound `subscribe` response carries the realtime socket in
    `meta.websocket_url` / `_meta.websocket_url`. Left on `ws.chatgpt.com`, the
    widget would open the upstream socket directly and bypass this mirror — so
    the URL has to move with everything else, scheme intact."""
    raw = ('{"_meta":{"websocket_url":"wss://ws.chatgpt.com/p3/ws/user/u1?verify=x"},'
           '"meta":{"websocket_url":"wss://ws.chatgpt.com/p3/ws/user/u1?verify=x"}}')
    out = rewrite_text(raw, ORIGIN)
    assert "ws.chatgpt.com" not in out
    assert out.count("wss://plus.example.tv/p3/ws/user/u1?verify=x") == 2


def test_streams_and_binaries_are_never_rewritten() -> None:
    assert not rewritable("text/event-stream")
    assert not rewritable("image/png")
    assert not rewritable("font/woff2")
    assert rewritable("text/html; charset=utf-8")
    assert rewritable("application/json")


def test_set_cookie_loses_its_domain() -> None:
    out = domain_stripped("__Secure-next-auth.session-token=x; Domain=chatgpt.com; Path=/; Secure")
    assert "Domain" not in out and "domain=" not in out
    assert "Path=/" in out and "Secure" in out
    assert out.startswith("__Secure-next-auth.session-token=x")


def test_set_cookie_without_domain_is_untouched() -> None:
    raw = "__Host-next-auth.csrf-token=abc; Path=/; Secure"
    assert domain_stripped(raw) == raw


def test_only_bodies_naming_an_official_host_are_worth_rewriting() -> None:
    """A page pulls ~250 assets and the vast majority contain no official host at
    all. Paying four regex passes over every one of them is pure latency, so the
    body is screened with a C-speed substring scan first. Nothing here is
    cosmetic — disabling the screen is a silent 4x slowdown, which is why the
    rule is asserted directly rather than left to the end-to-end tests."""
    assert not needs_rewrite(b'{"a":1}')
    assert needs_rewrite(b"const h='chatgpt.com'")
    assert needs_rewrite(b"chat.openai.com")
    assert needs_rewrite(b"https://web-sandbox.oaiusercontent.com/")
    # `files.oaiusercontent.com` is a signed download host, not the sandbox.
    assert not needs_rewrite(b"https://files.oaiusercontent.com/file-abc")


def test_a_needle_that_is_not_a_hostname_costs_nothing_and_changes_nothing() -> None:
    """The measurement that made the four passes window-scoped.

    The largest bundles on this page are 5.5 MB and carry `chatgpt.com` thirteen
    times — every one of them an i18n message id (`chatgpt.composer.…`), which the
    patterns' boundary assertions correctly refuse to match. The substring gate
    sent them down the full path anyway: 757 ms of CPU per asset, GIL held, and
    not one byte changed. Six bundles in flight put an API call that normally
    answers in 150 ms at 3.4 seconds, which was the whole of the gap against the
    official site.
    """
    i18n = "".join(f"`chatgpt.composer.section_{i}.label`" for i in range(500))
    assert rewrite_text(i18n, ORIGIN) == i18n
    # And the same body with one real host in the middle still moves that host.
    body = i18n + 'fetch("https://chatgpt.com/backend-api/me")' + i18n
    out = rewrite_text(body, ORIGIN)
    assert 'fetch("https://plus.example.tv/backend-api/me")' in out
    assert "`chatgpt.composer.section_499.label`" in out


def test_the_window_never_cuts_a_match_short() -> None:
    """A match begins before its host — `https://` in front of a URL, a subdomain
    chain in front of a bare one — so the window widens back to the start of the
    token. Without that, a long chain ahead of the host would be rewritten from
    its middle and leave the head behind."""
    long_chain = ".".join("sub" * 1 for _ in range(3)) + ".chatgpt.com"
    assert rewrite_text(f'"{long_chain}"', ORIGIN) == '"plus.example.tv"'
    deep = ("a" * 300) + ".chatgpt.com"
    assert rewrite_text(f'"{deep}"', ORIGIN) == '"plus.example.tv"'


def test_the_ad_sync_host_comes_home_too() -> None:
    """The host that does not announce itself, and the one whose absence was
    fatal. `bzr.openai.com` is not in the bundle's own list of official hosts, so
    nothing covered it and it stayed in the page as an absolute URL. That fetch
    is cross-origin from our origin, that host has no CORS entry for us, the
    rejection is unhandled in the bundle, and the app never booted — measured as
    zero API calls, no composer, and a bare "Content failed to load".

    Only the URL form moves. Nothing compares this host against
    `location.hostname`, so the bare form needs no rule — and adding one would
    rewrite prose and keys that merely name the host.
    """
    assert rewrite_text('fetch("https://bzr.openai.com/v1/obi/sync")', ORIGIN) \
        == 'fetch("https://plus.example.tv/v1/obi/sync")'
    assert rewrite_text('"//bzr.openai.com/v1/obi/sync"', ORIGIN) \
        == '"//plus.example.tv/v1/obi/sync"'
    # Bare mentions are left alone, unlike the official hosts.
    assert rewrite_text('note = "bzr.openai.com"', ORIGIN) == 'note = "bzr.openai.com"'
    assert needs_rewrite(b'x = "https://bzr.openai.com/v1/obi/sync"')


def test_the_sandbox_domain_as_a_suffix_moves_too() -> None:
    """The page decides whether a frame or a message is the sandbox by matching
    the *domain*, not the host:

        t.hostname.endsWith(`.oaiusercontent.com`)
        /^[a-z0-9-]+\\.oaiusercontent\\.com$/i.test(t.hostname)

    The second is exactly the `<label>.<sandbox host>` shape our widget's
    hostname has — except that it ends in our domain. Measured on the real
    domain: the widget loaded, sent its handshake, nothing answered it, and the
    deep research panel stayed 24 pixels tall.

    `files.oaiusercontent.com` must survive: it is a real upload host the
    browser talks to directly, and our name does not serve it.
    """
    assert rewrite_text("t.hostname.endsWith(`.oaiusercontent.com`)", ORIGIN) \
        == "t.hostname.endsWith(`.plus.example.tv`)"
    assert rewrite_text(r"/^[a-z0-9-]+\.oaiusercontent\.com$/i", ORIGIN) \
        == r"/^[a-z0-9-]+\.plus\.example\.tv$/i"
    # A label in front makes it theirs, not a predicate about the domain.
    assert rewrite_text('"files.oaiusercontent.com"', ORIGIN) \
        == '"files.oaiusercontent.com"'
    assert rewrite_text("upload to files.oaiusercontent.com failed", ORIGIN) \
        == "upload to files.oaiusercontent.com failed"


def test_policy_keeps_their_content_hosts_reachable() -> None:
    """Uploads go straight from the browser to `sdmntpr<region>.oaiusercontent.com`,
    allowed by `*.oaiusercontent.com` in connect-src. Moved to `*.<us>` by the
    suffix rule, that source stopped allowing anything real: measured on the
    live page, every upload PUT was refused by our own policy, with or without
    a proxy. The sandbox host still moves; it is ours to serve."""
    policy = ("default-src 'self'; connect-src *.oaiusercontent.com https://*.chatgpt.com; "
              "frame-src https://*.web-sandbox.oaiusercontent.com; img-src https://*.oaiusercontent.com")
    out = {part.split()[0]: part.split()[1:]
           for part in rewrite_policy(policy, "https://chat.example").split(";") if part.strip()}
    assert "*.oaiusercontent.com" in out["connect-src"]
    assert "https://*.oaiusercontent.com" in out["img-src"]
    # Kept only where upstream had it: a directive that never named it gains nothing.
    assert not any("oaiusercontent" in token for token in out["default-src"])
    assert not any("oaiusercontent" in token for token in out["frame-src"])
    assert "https://*.chat.example" in out["frame-src"]


def test_websocket_subdomain_keeps_public_origin_port() -> None:
    origin = 'https://pb-chat.example.test:18443'
    source = 'wss://ws.chatgpt.com/p32/ws/test?ticket=synthetic'
    assert rewrite_text(source, origin) == (
        'wss://pb-chat.example.test:18443/p32/ws/test?ticket=synthetic'
    )
    assert rewrite_text('location.hostname === "chatgpt.com"', origin) == (
        'location.hostname === "pb-chat.example.test"'
    )


def test_sandbox_origin_validator_requires_configured_port_and_domain():
    import json
    import subprocess
    source = '''const s="web-sandbox.oaiusercontent.com";
    function validate(value){let n=new URL(value),t;let a="https:"!==n.protocol||""!==n.port||""!==n.username||""!==n.password?null:(t=n.hostname,[s].some(e=>t===e||t.endsWith(`.${e}`)))?n:null;return a?a.origin:null;}
    '''
    rewritten = rewrite_text(source, 'https://pb-chat.example.test:18443')
    urls = ['https://mcp-app-test.pb-chat.example.test:18443/',
            'https://mcp-app-test.pb-chat.example.test/',
            'https://mcp-app-test.pb-chat.example.test:18444/',
            'https://pb-chat.example.test.evil.test:18443/',
            'https://evilpb-chat.example.test:18443/',
            'https://user@pb-chat.example.test:18443/',
            'http://pb-chat.example.test:18443/']
    result = subprocess.run(['node', '-e', rewritten + '\nconsole.log(JSON.stringify(' +
                             json.dumps(urls) + '.map(validate)))'], capture_output=True, text=True, check=True)
    assert json.loads(result.stdout) == ['https://mcp-app-test.pb-chat.example.test:18443', None, None, None, None, None, None]


def test_unrelated_origin_validator_is_not_changed():
    source = 'const s="other.example";const n=new URL(value);const x=""!==n.port||""!==n.username||""!==n.password?null:(t=n.hostname,[s].some(e=>t===e||t.endsWith(`.${e}`)))?n:null;'
    assert rewrite_text(source, 'https://pb-chat.example.test:18443') == source


def test_default_port_sandbox_validator_keeps_port_restriction():
    source = 'const s="web-sandbox.oaiusercontent.com";const n=new URL(value);const x=""!==n.port||""!==n.username||""!==n.password?null:(t=n.hostname,[s].some(e=>t===e||t.endsWith(`.${e}`)))?n:null;'
    assert rewrite_text(source, ORIGIN) == source.replace('web-sandbox.oaiusercontent.com', 'plus.example.tv')


_SKYBRIDGE_SOURCE = '''const s="web-sandbox.oaiusercontent.com",l="staging-web-sandbox.oaiusercontent.com",i="codex-sandbox";
function b(e){return new URL(e)}
function validate(e){let{allowStaging:t}=arguments.length>1&&void 0!==arguments[1]?arguments[1]:{},n=b(e);return null==n||"https:"!==n.protocol&&n.protocol!==`${i}:`||""!==n.port||""!==n.username||""!==n.password||!function(e){let{allowStaging:t=!1}=arguments.length>1&&void 0!==arguments[1]?arguments[1]:{},n=[s];return t&&n.push(l),n.some(t=>e===t||e.endsWith(`.${t}`))}(n.hostname,{allowStaging:t})?null:n.origin}
'''


def test_skybridge_validator_only_accepts_configured_port_and_domain():
    import json
    import subprocess
    urls = ['https://codex-inline-visualization-0123456789abcdef.pb-chat.example.test:18443/',
            'https://pb-chat.example.test/', 'https://pb-chat.example.test:18444/',
            'https://pb-chat.example.test.evil.test:18443/',
            'https://evilpb-chat.example.test:18443/',
            'https://user:password@pb-chat.example.test:18443/',
            'http://pb-chat.example.test:18443/']
    source = rewrite_text(_SKYBRIDGE_SOURCE, 'https://pb-chat.example.test:18443')
    result = subprocess.run(['node', '-e', source + '\nconsole.log(JSON.stringify(' +
                             json.dumps(urls) + '.map(x=>validate(x))))'], capture_output=True, text=True, check=True)
    assert json.loads(result.stdout) == [urls[0].rstrip('/'), None, None, None, None, None, None]


def test_skybridge_default_port_and_unrelated_validator_are_unchanged():
    assert rewrite_text(_SKYBRIDGE_SOURCE, ORIGIN) == _SKYBRIDGE_SOURCE.replace(
        'web-sandbox.oaiusercontent.com', 'plus.example.tv', 1)
    unrelated = _SKYBRIDGE_SOURCE.replace('web-sandbox.oaiusercontent.com', 'other.example')
    assert rewrite_text(unrelated, 'https://pb-chat.example.test:18443') == unrelated


# ------------------------------------------------- the relay's origin gate
#
# Accepting where the socket may come from must not move who may open one: the
# pass, `__cs_binding`, account authorization and per-seat filtering all still
# run. These tests pin the widening and its negative case.


def _apex_settings():
    from mirror.config import Settings
    return Settings(upstream_origin="https://chatgpt.com", proxy=None, cookies={},
                    user_agent="test", originator="", public_origin=APEX)


def test_a_sandbox_label_origin_is_accepted_and_foreign_origins_are_not() -> None:
    from mirror.app import _sandbox_label_origin
    settings = _apex_settings()
    assert _sandbox_label_origin(
        "https://connector-openai-deep-research.mirror.chatshare.tv", settings)
    assert _sandbox_label_origin("https://mcp-app-conn_123.mirror.chatshare.tv", settings)
    for origin in (
        "https://untrusted.test",                  # foreign domain
        "https://mirror.chatshare.tv.evil.test",   # suffix look-alike
        "https://mirror.chatshare.tv",             # the apex is the exact-match branch
        "https://dil.mirror.chatshare.tv",         # the runner is not a sandbox
        "", "not a url",
    ):
        assert not _sandbox_label_origin(origin, settings), origin


async def test_sandbox_label_origin_opens_the_socket_with_a_valid_pass(monkeypatch):
    """The widget's document connects from its label origin; with a valid seat
    pass the relay proceeds to upstream instead of closing at 4403."""
    from contextlib import asynccontextmanager

    from curl_cffi.requests import WebSocketClosed
    from mirror.upstream import Gate
    from starlette.websockets import WebSocket

    from mirror import app as mirror_app
    from mirror import seats
    from tests.conftest import ACCOUNT
    from tests.final_harness import setup
    pool, client, calls, _ = setup(monkeypatch)
    key = seats.pass_key('')
    token, _ = seats.issue_pass(key, ACCOUNT, 'A', time.time() + 300)
    opened = []

    class Remote:
        close_code = 1000
        async def recv(self):
            raise WebSocketClosed("closed")
        async def send_str(self, text): pass
        async def send_bytes(self, data): pass

    @asynccontextmanager
    async def opening_ws(gate, uri, headers):
        opened.append(uri)
        yield Remote()

    monkeypatch.setattr(Gate, 'ws_connect', opening_ws)
    sent = []
    async def receive(): return {'type': 'websocket.connect'}
    async def send(message): sent.append(message)
    scope = {'type': 'websocket', 'scheme': 'wss', 'path': '/p3/ws/user/private-id',
             'query_string': b'', 'root_path': '',
             'headers': [(b'host', b'mirror.test'),
                         (b'origin', b'https://connector-openai-deep-research.mirror.test'),
                         (b'cookie', (seats.COOKIE + '=' + token).encode())],
             'server': ('mirror.test', 443), 'client': ('127.0.0.1', 1), 'subprotocols': []}
    try:
        await mirror_app._relay_websocket(
            WebSocket(scope, receive, send), 'p3/ws/user/private-id', pool, key)
    finally:
        await client.aclose()
        await pool.aclose()
    assert opened == ['ws://127.0.0.1:1/p3/ws/user/private-id']
    assert sent[0]['type'] == 'websocket.accept'
    assert not any(message.get('code') == 4403 for message in sent)


async def test_a_foreign_origin_is_still_rejected_even_with_a_valid_pass(monkeypatch):
    """The negative case: a valid pass does not turn a foreign Origin into ours."""
    from starlette.websockets import WebSocket

    from mirror import app as mirror_app
    from mirror import seats
    from tests.conftest import ACCOUNT
    from tests.final_harness import setup
    pool, client, calls, _ = setup(monkeypatch)
    key = seats.pass_key('')
    token, _ = seats.issue_pass(key, ACCOUNT, 'A', time.time() + 300)
    sent = []
    async def receive(): return {'type': 'websocket.connect'}
    async def send(message): sent.append(message)
    scope = {'type': 'websocket', 'scheme': 'wss', 'path': '/p3/ws/user/private-id',
             'query_string': b'', 'root_path': '',
             'headers': [(b'host', b'mirror.test'),
                         (b'origin', b'https://untrusted.test'),
                         (b'cookie', (seats.COOKIE + '=' + token).encode())],
             'server': ('mirror.test', 443), 'client': ('127.0.0.1', 1), 'subprotocols': []}
    try:
        await mirror_app._relay_websocket(
            WebSocket(scope, receive, send), 'p3/ws/user/private-id', pool, key)
    finally:
        await client.aclose()
        await pool.aclose()
    assert sent == [{'type': 'websocket.close', 'code': 4403, 'reason': ''}]
    assert not calls
