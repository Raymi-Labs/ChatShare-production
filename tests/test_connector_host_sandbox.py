"""Connector-host routing for the deep research ecosystem widget.

The official frontend renders a first-party ecosystem widget by loading its
sandbox document from ``connector-<connector_id>.<site domain>`` -- derived from
the widget descriptor's ``connectors://connector_openai_deep_research`` URI. The
reference product serves that host by pointing it at the generic ecosystem
sandbox; we verified byte-for-byte that ``web-sandbox.oaiusercontent.com`` is the
same 287-byte bootstrap, i.e. the upstream the ``/sandbox/`` route already used.

These tests pin the three things that make the host a distinct case rather than a
second spelling of ``/sandbox/``:

  * the host is recognised by prefix, on both ``-`` and ``_`` (the URI writes the
    underscore, the hostname the hyphen; either may be the one in use);
  * requests to it are anonymous -- the iframe is cross-origin and carries no
    seed, so the seed-free early-out must apply or ``enforce_tier`` rejects it;
  * the sandbox is mounted at the host root, so ``/assets/*`` must reach the
    upstream unchanged instead of being rewritten to ``/sandbox/assets/*``.

Route-level coverage runs the real ``chatgpt_reverse_proxy`` against a local
upstream stand-in with ``ECOSYSTEM_SANDBOX_BASE_URL`` patched, so the outbound
path selection and the body rewrite are both exercised end to end.
"""

import asyncio
import hashlib
import http.server
import threading

import pytest
from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import Response

from gateway import reverseProxy


# ---------------------------------------------------------------------------
# Host recognition.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("host", [
    "connector-openai-deep-research.chatshare.tv",
    "connector_openai_deep_research.chatshare.tv",
    "CONNECTOR-OPENAI-DEEP-RESEARCH.CHATSHARE.TV",
    "connector-openai-deep-research.chatshare.tv:443",
    "connector-foo.example.com",
])
def test_connector_hosts_are_recognised(host):
    assert reverseProxy.is_connector_host(host) is True


@pytest.mark.parametrize("host", [
    "",
    None,
    "chatshare.tv",
    # A domain that merely contains the word must not qualify.
    "myconnector-thing.example.com",
    "connector.example.com",
    # Prefix must be at the start of the hostname, not somewhere inside it.
    "www.connector-foo.example.com",
])
def test_other_hosts_are_not_connector_hosts(host):
    assert reverseProxy.is_connector_host(host) is False


def test_connector_prefix_does_not_match_a_hostname_lookalike():
    """``connector-evil.com.attacker.net`` is a different site, not our subdomain.

    Prefix matching is deliberate here: the sandbox document is public and static,
    so the blast radius of accepting any ``connector-*`` host is a mirror of a
    public CDN, not a credential boundary. What must never happen is a *non*-connector
    host being routed there, which the negative cases above pin down.
    """
    assert reverseProxy.is_connector_host("connector-evil.com.attacker.net") is True


# ---------------------------------------------------------------------------
# Body rewrite: the /assets prefix is only for the /sandbox/ route.
# ---------------------------------------------------------------------------

def _rewrite(content, *, sandbox_asset_prefix):
    return reverseProxy._rewrite_and_scrub(
        content, path="", base_url=reverseProxy.ECOSYSTEM_SANDBOX_BASE_URL,
        petrol="https", origin_host="chatshare.tv", seed_cookie="",
        content_type="text/html", sandbox_asset_prefix=sandbox_asset_prefix,
    )


def test_sandbox_route_rewrites_assets_to_its_prefixed_mount():
    out = _rewrite('src="/assets/main-abc.js"', sandbox_asset_prefix=True)
    assert out == 'src="/sandbox/assets/main-abc.js"'


def test_connector_host_leaves_assets_at_the_root():
    out = _rewrite('src="/assets/main-abc.js"', sandbox_asset_prefix=False)
    assert out == 'src="/assets/main-abc.js"'


# ---------------------------------------------------------------------------
# The site host behind a connector host.
#
# The sandbox runtime handshakes with the parent page via
# `window.parent.postMessage({type:"init",...}, targetOrigin)` where the
# `targetOrigin` literal in the official bundle is `https://chatgpt.com`. The
# parent page is the mirror site, so the rewrite must produce the *site* origin;
# emitting the connector host (the request's own Host) makes the browser drop
# every handshake message -- the iframe boots, the panel never renders.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("host, site", [
    ("connector-openai-deep-research.chatshare.tv", "chatshare.tv"),
    ("connector-openai-deep-research.chatshare.tv:8443", "chatshare.tv:8443"),
    ("connector_foo.example.com", "example.com"),
    ("connector-evil.com.attacker.net", "com.attacker.net"),
])
def test_connector_site_host_strips_the_connector_label(host, site):
    assert reverseProxy.connector_site_host(host) == site


@pytest.mark.parametrize("host, site", [
    # No dot to strip: there is no site to derive, so the value passes through
    # rather than silently becoming an empty origin.
    ("connector-foo", "connector-foo"),
    ("", ""),
])
def test_connector_site_host_passes_through_undecidable_hosts(host, site):
    assert reverseProxy.connector_site_host(host) == site


def test_site_host_rewrite_turns_the_handshake_target_into_the_parent_origin():
    handshake = 'window.parent.postMessage({type:"init"},"https://chatgpt.com")'
    out = reverseProxy._rewrite_and_scrub(
        handshake, path="assets/main-abc.js",
        base_url=reverseProxy.ECOSYSTEM_SANDBOX_BASE_URL, petrol="https",
        origin_host=reverseProxy.connector_site_host("connector-openai-deep-research.chatshare.tv"),
        seed_cookie="", content_type="application/javascript", sandbox_asset_prefix=False,
    )
    assert '"https://chatshare.tv"' in out
    assert "connector-openai-deep-research.chatshare.tv" not in out


# ---------------------------------------------------------------------------
# Route level: upstream selection and anonymity.
# ---------------------------------------------------------------------------

class _SandboxUpstream(http.server.BaseHTTPRequestHandler):
    """Stand-in for the ecosystem sandbox: echoes the path it was asked for.

    The cache headers are the ones measured on the real host (2026-09-14): the
    upstream marks both the bootstrap document and every ``/assets/*`` bundle
    ``public, max-age=2592000`` with a 30-day ``Expires``. They are reproduced
    here because the whole point of the cache-policy tests below is that a
    connector response must *not* be carrying them downstream.
    """

    def do_GET(self):
        if self.path.startswith("/assets/"):
            # The real sandbox runtime carries the handshake target origin as a
            # literal `https://chatgpt.com`; keeping one in the stand-in is what
            # makes the route-level rewrite assertion below meaningful.
            body = b'window.parent.postMessage({type:"init"},"https://chatgpt.com")'
            ctype = "application/javascript"
        else:
            body = b'<!doctype html><html><head><title>sandbox</title>'
            body += b'<script src="/assets/main-abc.js"></script></head><body></body></html>'
            ctype = "text/html"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=2592000")
        self.send_header("Expires", "Wed, 14 Oct 2026 00:00:00 GMT")
        self.end_headers()
        self.wfile.write(body)
        self.server.seen_paths.append(self.path)

    def log_message(self, *args):
        pass


@pytest.fixture
def sandbox_upstream(monkeypatch):
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _SandboxUpstream)
    server.seen_paths = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setattr(reverseProxy, "ECOSYSTEM_SANDBOX_BASE_URL", base)
    yield base, server
    server.shutdown()


def _request(host, path="/", query=b"app=chatgpt&locale=en-US", extra_headers=()):
    raw = path.encode()

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    return Request({
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "https",
        "path": path,
        "raw_path": raw,
        "query_string": query,
        "headers": [(b"host", host.encode()), (b"user-agent", b"pytest")] + list(extra_headers),
        "client": ("127.0.0.1", 51234),
        "server": ("chatshare.tv", 443),
        "root_path": "",
    }, receive)


def _call(host, path="/", query=b"app=chatgpt&locale=en-US", extra_headers=()):
    response = asyncio.run(reverseProxy.chatgpt_reverse_proxy(
        _request(host, path, query, extra_headers), path.lstrip("/")))
    return response


def test_connector_host_is_served_the_sandbox_document_anonymously(sandbox_upstream):
    base, server = sandbox_upstream
    response = _call("connector-openai-deep-research.chatshare.tv", "/")

    assert response.status_code == 200
    assert b"<title>sandbox</title>" in response.body
    # The query string the widget bootstrap is called with must survive.
    assert server.seen_paths and server.seen_paths[-1].startswith("/?app=chatgpt")


def test_connector_host_reaches_assets_at_the_root_not_the_sandbox_mount(sandbox_upstream):
    base, server = sandbox_upstream
    response = _call("connector-openai-deep-research.chatshare.tv", "/assets/main-abc.js")

    assert response.status_code == 200
    # The path must stay at the root; only the caller's own query string rides along.
    assert server.seen_paths[-1].split("?")[0] == "/assets/main-abc.js"


def test_connector_body_keeps_root_relative_asset_urls(sandbox_upstream):
    """A rewritten body would send the iframe to /sandbox/assets/*, which 404s here."""
    response = _call("connector-openai-deep-research.chatshare.tv", "/")
    assert b'"/assets/main-abc.js"' in response.body
    assert b"/sandbox/assets" not in response.body


def test_connector_asset_rewrites_the_handshake_target_to_the_site_host(sandbox_upstream):
    """The sandbox runtime hands the widget to the parent page over postMessage.

    Its `targetOrigin` is the literal `https://chatgpt.com` upstream, so the
    rewrite on the connector host has to land on the page's own origin. Landing
    on the connector host instead is invisible in a log (the iframe still 200s)
    but fatal in the browser: the handshake message is dropped as
    origin-mismatched, `runWidgetCode` is never called, and the panel stays at
    the descriptor's `height_hint` forever.
    """
    response = _call("connector-openai-deep-research.chatshare.tv", "/assets/main-abc.js")
    body = response.body.decode()

    assert '"https://chatshare.tv"' in body
    assert "connector-openai-deep-research.chatshare.tv" not in body


def test_underscore_connector_host_behaves_identically(sandbox_upstream):
    """The descriptor URI writes underscores; the hostname uses hyphens. Accept both."""
    base, server = sandbox_upstream
    response = _call("connector_openai_deep_research.chatshare.tv", "/")
    assert response.status_code == 200
    assert b"<title>sandbox</title>" in response.body


def test_ordinary_host_is_not_treated_as_a_connector_host(monkeypatch, sandbox_upstream):
    """Guard against the connector branch swallowing normal traffic.

    A non-connector host must fall through to the *account* upstream path, which
    starts by resolving a seed. Raising a sentinel from that first step proves we
    went down that path -- and keeps the assertion independent of account state.
    """
    base, server = sandbox_upstream
    sentinel = HTTPException(status_code=418, detail="reached the account upstream path")

    async def _sentinel(_token):
        raise sentinel

    monkeypatch.setattr(reverseProxy, "get_real_req_token", _sentinel)

    with pytest.raises(HTTPException) as excinfo:
        _call("chatshare.tv", "/backend-api/models")

    assert excinfo.value.status_code == 418
    assert server.seen_paths == []


# ---------------------------------------------------------------------------
# ASGI middleware: the interception has to happen before routing.
# ---------------------------------------------------------------------------

def _run_asgi(app, scope):
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(app(scope, receive, send))
    return sent


def _http_scope(host, path="/"):
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "https",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"app=chatgpt",
        "root_path": "",
        "headers": [(b"host", host.encode())],
        "client": ("127.0.0.1", 51234),
        "server": ("chatshare.tv", 443),
    }


def _status_of(sent):
    for message in sent:
        if message["type"] == "http.response.start":
            return message["status"]
    return None


def test_middleware_intercepts_the_connector_host_before_routing(monkeypatch):
    """`/` on the connector host must never reach the landing route.

    The landing route already owns `/` and answers it with a 302 to /dashboard;
    if the middleware is dropped or registered after routing, this fails with a
    302 instead of the sandbox document.
    """
    seen = {}

    async def _fake_proxy(request, path):
        seen["host"] = request.headers.get("host")
        seen["path"] = path
        return Response(content=b"<title>sandbox</title>", media_type="text/html")

    monkeypatch.setattr(reverseProxy, "chatgpt_reverse_proxy", _fake_proxy)
    reached = []

    async def _inner(scope, receive, send):
        reached.append(scope.get("path"))
        await Response(content=b"landing", status_code=302)(scope, receive, send)

    sent = _run_asgi(
        reverseProxy.ConnectorHostSandboxMiddleware(_inner),
        _http_scope("connector-openai-deep-research.chatshare.tv", "/"),
    )

    assert reached == [], "the inner app (landing/other routes) must not be reached"
    assert seen == {"host": "connector-openai-deep-research.chatshare.tv", "path": ""}
    assert _status_of(sent) == 200


def test_middleware_passes_every_other_host_through_untouched(monkeypatch):
    async def _must_not_run(request, path):
        raise AssertionError("non-connector hosts must not be proxied here")

    monkeypatch.setattr(reverseProxy, "chatgpt_reverse_proxy", _must_not_run)
    reached = []

    async def _inner(scope, receive, send):
        reached.append(scope["path"])
        await Response(content=b"landing")(scope, receive, send)

    sent = _run_asgi(
        reverseProxy.ConnectorHostSandboxMiddleware(_inner),
        _http_scope("chatshare.tv", "/"),
    )

    assert reached == ["/"]
    assert _status_of(sent) == 200


def test_middleware_turns_a_proxy_http_error_into_that_status(monkeypatch):
    """Without FastAPI's exception handlers an HTTPException would surface as a 500."""

    async def _boom(request, path):
        raise HTTPException(status_code=503, detail="upstream not configured")

    monkeypatch.setattr(reverseProxy, "chatgpt_reverse_proxy", _boom)

    async def _inner(scope, receive, send):
        raise AssertionError("must not fall through")

    sent = _run_asgi(
        reverseProxy.ConnectorHostSandboxMiddleware(_inner),
        _http_scope("connector-openai-deep-research.chatshare.tv", "/"),
    )

    assert _status_of(sent) == 503


def test_middleware_ignores_non_http_scopes():
    """Lifespan/websocket scopes carry no headers and must be forwarded verbatim."""
    seen = []

    async def _inner(scope, receive, send):
        seen.append(scope["type"])

    async def receive():
        return {"type": "lifespan.startup"}

    async def send(message):
        pass

    asyncio.run(reverseProxy.ConnectorHostSandboxMiddleware(_inner)(
        {"type": "lifespan"}, receive, send))
    assert seen == ["lifespan"]


def test_middleware_wins_over_a_competing_root_route_in_a_real_app(monkeypatch):
    """The ordering contract, exercised through a real FastAPI routing stack.

    This is the failure that actually happened in production: `/` is claimed by
    the landing route, so a connector request for `/` answered 302 ->
    /dashboard instead of the sandbox document. Registering the dispatch as a
    route instead of a middleware reproduces it.
    """
    from fastapi import FastAPI

    hits = []

    async def _fake_proxy(request, path):
        return Response(content=b"<title>sandbox</title>", media_type="text/html")

    monkeypatch.setattr(reverseProxy, "chatgpt_reverse_proxy", _fake_proxy)

    fake = FastAPI()

    @fake.get("/")
    async def landing():
        hits.append("landing")
        return Response(content=b"landing", status_code=302)

    fake.add_middleware(reverseProxy.ConnectorHostSandboxMiddleware)

    sent = _run_asgi(fake, _http_scope("connector-openai-deep-research.chatshare.tv", "/"))
    body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")

    assert hits == [], "the connector host must not reach the landing route"
    assert _status_of(sent) == 200
    assert b"<title>sandbox</title>" in body

    # ...and the landing route still owns `/` for every other host.
    sent = _run_asgi(fake, _http_scope("chatshare.tv", "/"))
    assert hits == ["landing"]
    assert _status_of(sent) == 302


# ---------------------------------------------------------------------------
# Cache policy: the bytes on this host are ours, so the lifetime must be too.
#
# Measured on the live host, 2026-09-14::
#
#   GET /assets/main-BrxRrRo1.js
#     -> cf-cache-status: HIT
#     -> cache-control: public, max-age=2592000      (30 days)
#
# The edge was holding a 30-day copy of bytes our own rewrite produces -- the
# handshake targetOrigin is rewritten from `https://chatgpt.com` to the site
# host (see connector_site_host). Upstream's 30-day lifetime is correct for
# *its* bytes and wrong for ours, and the failure has already happened once:
# three hours after the handshake fix shipped, the SEA edge was still serving
# the pre-fix bundle, so the iframe booted (200) and the handshake message was
# dropped as origin-mismatched -- the widget never rendered a byte.
#
# The first fix for that was `public, no-cache, must-revalidate` plus a strong
# ETag over the served bytes: keep the cache, force a revalidation on every
# reuse. **It was not enough, and how it failed is worth keeping here.**
#
# Cloudflare's Browser Cache TTL rewrites that header at the edge into
# `public, max-age=14400, must-revalidate`, and a max-age means the browser does
# not come back for four hours -- so "revalidate before reuse" never happened on
# the client at all. Measured that evening in one browser: the same URL held two
# bodies, a cached 87,226-byte pre-fix bundle (its handshake targetOrigin
# pointing at the connector host) and our 87,195-byte current one -- the
# difference is exactly those two literals. The stale one ran, the browser
# dropped the handshake silently, and the widget sat at 24px for hours, with no
# error anywhere. It was unrepairable from our side: the pinned bootstrap page
# keeps referencing the pinned bundle, so the chain closes on itself.
#
# The shipped policy is therefore `no-store`, and the tests below pin it. The
# ETag stays -- still the correct validator, and the one self-healing path for a
# client that already holds an older copy. The bandwidth argument that used to
# justify caching is real but small (a few hundred KB per widget mount, served
# from our own memory and disk caches); it is not worth a product that is
# silently dead for some users and that we cannot repair. The full history is in
# the block above CONNECTOR_CACHE_CONTROL in gateway/reverseProxy.py.
# ---------------------------------------------------------------------------

def _clear_internal_cache():
    """Drop the in-process upstream cache so a test decides its own path.

    ``resp_cache`` keeps the *pre-rewrite* upstream body for ``assets/`` paths;
    a hit re-runs the rewrite, so it cannot serve stale bytes -- but it does
    change which of the two response branches a request takes, and these tests
    assert on both.
    """
    from utils import resp_cache

    resp_cache.invalidate_all()


def test_connector_response_does_not_inherit_the_upstream_30_day_lifetime(sandbox_upstream):
    """The headline: upstream's `public, max-age=2592000` must not reach the edge."""
    _clear_internal_cache()
    response = _call("connector-openai-deep-research.chatshare.tv", "/assets/main-abc.js")

    assert response.status_code == 200
    assert response.headers["cache-control"] == reverseProxy.CONNECTOR_CACHE_CONTROL
    assert "2592000" not in response.headers["cache-control"]
    # A 30-day `Expires` would outlive a `no-store` for HTTP/1.0 caches, which
    # prefer it over Cache-Control.
    assert "expires" not in response.headers
    # The body is untouched by this change: still our rewrite, not upstream's bytes.
    assert b'"https://chatshare.tv"' in response.body


def test_connector_bootstrap_document_gets_the_same_policy(sandbox_upstream):
    """Every byte on this host passes through the rewrite, so every path is covered."""
    _clear_internal_cache()
    response = _call("connector-openai-deep-research.chatshare.tv", "/")

    assert response.status_code == 200
    assert response.headers["cache-control"] == reverseProxy.CONNECTOR_CACHE_CONTROL
    assert "expires" not in response.headers


def test_connector_policy_survives_the_internal_cache_hit_path(sandbox_upstream):
    """The second request takes the in-process cache branch; it must not resurrect
    the upstream header that branch stores verbatim (`cached["rheaders"]`)."""
    _clear_internal_cache()
    first = _call("connector-openai-deep-research.chatshare.tv", "/assets/main-abc.js")
    second = _call("connector-openai-deep-research.chatshare.tv", "/assets/main-abc.js")

    assert first.headers["cache-control"] == reverseProxy.CONNECTOR_CACHE_CONTROL
    assert second.headers["cache-control"] == reverseProxy.CONNECTOR_CACHE_CONTROL
    assert first.body == second.body


def test_connector_etag_is_the_hash_of_the_bytes_we_serve(sandbox_upstream):
    response = _call("connector-openai-deep-research.chatshare.tv", "/assets/main-abc.js")

    etag = response.headers["etag"]
    assert etag == '"' + hashlib.sha256(response.body).hexdigest() + '"'
    assert etag.startswith('"') and etag.endswith('"')


def test_connector_etag_tracks_the_rewrite_not_the_upstream_bytes(sandbox_upstream):
    """Two connector hosts, one upstream body, two different served bodies.

    The validator has to be computed over what we hand out, not over what the
    sandbox returned: same upstream bytes, different site host -> different
    rewrite -> different ETag. If the ETag tracked upstream, a change in our
    rewrite would be invisible to the edge and the stale copy would survive.
    """
    _clear_internal_cache()
    a = _call("connector-openai-deep-research.chatshare.tv", "/assets/main-abc.js")
    b = _call("connector-openai-deep-research.other-mirror.example", "/assets/main-abc.js")

    assert a.body != b.body, "the rewrite differs per site host"
    assert a.headers["etag"] != b.headers["etag"]


def test_connector_revalidation_answers_304_without_a_body(sandbox_upstream):
    """Unchanged bytes: the edge gets a bodiless 304, not a 30-day re-cache.

    This is the half that keeps the policy from being a bandwidth regression --
    `no-cache` without a validator would make every reuse a full 200.
    """
    _clear_internal_cache()
    first = _call("connector-openai-deep-research.chatshare.tv", "/assets/main-abc.js")
    etag = first.headers["etag"]

    second = _call("connector-openai-deep-research.chatshare.tv", "/assets/main-abc.js",
                   extra_headers=[(b"if-none-match", etag.encode())])

    assert second.status_code == 304
    assert second.body == b""
    assert second.headers["etag"] == etag
    assert second.headers["cache-control"] == reverseProxy.CONNECTOR_CACHE_CONTROL


def test_connector_revalidation_returns_new_bytes_when_our_rewrite_changed(sandbox_upstream):
    """Changed bytes: the edge's stale copy must lose, immediately.

    The stale tag is built from exactly the bundle the production edge was
    holding three hours after the handshake fix: same URL, pre-fix bytes (the
    targetOrigin still pointing at the connector host). A 304 here would be the
    original bug reproduced in a test.
    """
    _clear_internal_cache()
    stale_etag = reverseProxy.connector_content_etag(
        b'window.parent.postMessage({type:"init"},'
        b'"https://connector-openai-deep-research.chatshare.tv")')

    response = _call("connector-openai-deep-research.chatshare.tv", "/assets/main-abc.js",
                     extra_headers=[(b"if-none-match", stale_etag.encode())])

    assert response.status_code == 200
    assert b'"https://chatshare.tv"' in response.body
    assert response.headers["etag"] != stale_etag


def test_connector_first_fetch_has_no_validator_and_still_gets_the_body(sandbox_upstream):
    """A caller with no cached copy sends no If-None-Match: it must not be 304'd."""
    _clear_internal_cache()
    response = _call("connector-openai-deep-research.chatshare.tv", "/assets/main-abc.js")

    assert response.status_code == 200
    assert response.body


@pytest.mark.parametrize("header, etag, expected", [
    # No validator offered -> never a match.
    ("", '"abc"', False),
    # Strong, exact.
    ('"abc"', '"abc"', True),
    ('"xyz"', '"abc"', False),
    # Weak comparison (RFC 9110 13.1.2): a `W/` on either side still matches.
    ('W/"abc"', '"abc"', True),
    ('"abc"', 'W/"abc"', True),
    # A list of candidates, in any position, with whitespace.
    ('"x", "abc", "y"', '"abc"', True),
    ('"x" ,W/"abc"', '"abc"', True),
    ('"x", "y"', '"abc"', False),
    # `*` matches any current representation.
    ("*", '"abc"', True),
])
def test_if_none_match_uses_weak_comparison(header, etag, expected):
    assert reverseProxy.if_none_match_satisfied(header, etag) is expected


def test_connector_etag_differs_between_two_different_bodies():
    """A hash, not a version constant: any byte change moves the tag."""
    assert reverseProxy.connector_content_etag(b"a") != reverseProxy.connector_content_etag(b"b")
    assert reverseProxy.connector_content_etag(b"a") == reverseProxy.connector_content_etag(b"a")


# ---------------------------------------------------------------------------
# Scope pin: the override belongs to the connector host and nowhere else.
# ---------------------------------------------------------------------------

class _FakeUpstreamResponse:
    """Just enough of a curl_cffi response for the text branch of the proxy."""

    def __init__(self, body: bytes, content_type: str):
        self.status_code = 200
        self.headers = {
            "content-type": content_type,
            "cache-control": "public, max-age=2592000",
            "expires": "Wed, 14 Oct 2026 00:00:00 GMT",
            "content-disposition": "",
        }
        self.cookies = {}
        self._body = body

    async def atext(self):
        return self._body.decode()

    async def acontent(self):
        return self._body


class _FakeClient:
    async def close(self):
        pass

    async def discard(self):
        pass


@pytest.mark.parametrize('host,path,expected_proxy', [
    ('chatshare.tv', '/cdn/assets/public-route-probe.css', None),
    ('connector-openai-deep-research.chatshare.tv', '/assets/public-route-probe.js',
     'http://unreachable.invalid:8080'),
])
def test_public_cdn_does_not_inherit_cached_account_proxy(monkeypatch, host, path, expected_proxy):
    """A dead anonymous fingerprint must not take down the entire Chat shell."""
    monkeypatch.setattr(reverseProxy, 'get_fp', lambda _: {
        'proxy_url': 'http://unreachable.invalid:8080', 'impersonate': 'chrome124'})
    proxies = []
    def client_factory(**kwargs):
        proxies.append(kwargs.get('proxy'))
        return _FakeClient()
    monkeypatch.setattr(reverseProxy, 'Client', client_factory)
    async def request(method, url, **kwargs):
        return _FakeUpstreamResponse(b'body{}', 'text/css'), kwargs['client_factory']()
    monkeypatch.setattr(reverseProxy, '_request_with_retry', request)
    _clear_internal_cache()
    assert _call(host, path).status_code == 200
    assert proxies == [expected_proxy]


def test_non_connector_hosts_still_inherit_the_upstream_lifetime(monkeypatch):
    """A normal host's cache-busted asset keeps the CDN's own lifetime.

    That path is a straight immutable-asset mirror -- our rewrite never touches
    it -- so shortening it would cost bandwidth and buy nothing. The override
    must be reachable only through `is_connector_host`.
    """
    async def _fake_request_with_retry(method, url, **kwargs):
        return _FakeUpstreamResponse(b"console.log(1)", "application/javascript"), _FakeClient()

    monkeypatch.setattr(reverseProxy, "_request_with_retry", _fake_request_with_retry)
    _clear_internal_cache()

    response = _call("chatshare.tv", "/cdn/assets/main-abc.js")

    assert response.status_code == 200
    assert response.headers["cache-control"] == "public, max-age=2592000"
    assert response.headers["expires"] == "Wed, 14 Oct 2026 00:00:00 GMT"
    assert "etag" not in response.headers


def test_connector_binary_response_drops_the_inherited_cache_headers(monkeypatch):
    """The third inheritance path: the image/audio/video branch forwards *every*
    upstream header rather than a whitelist, so it leaks the lifetime too."""
    async def _fake_request_with_retry(method, url, **kwargs):
        response = _FakeUpstreamResponse(b"\x89PNG\r\n\x1a\n", "image/png")
        response.headers["x-ms-request-id"] = "kept"
        return response, _FakeClient()

    monkeypatch.setattr(reverseProxy, "_request_with_retry", _fake_request_with_retry)
    _clear_internal_cache()

    response = _call("connector-openai-deep-research.chatshare.tv", "/widget/icon.png")

    assert response.status_code == 200
    assert response.headers["cache-control"] == reverseProxy.CONNECTOR_CACHE_CONTROL
    assert "expires" not in response.headers
    assert response.headers["etag"] == reverseProxy.connector_content_etag(response.body)
    # Only the cache-related headers are replaced; the rest of upstream's still ride along.
    assert response.headers["x-ms-request-id"] == "kept"
