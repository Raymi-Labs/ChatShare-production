"""Replies a passenger without a proxy can read.

Measured on 2026-10-14: from a mainland connection with no proxy, every reply
showed "此回复无法加载" although it had been generated and stored. Upstream
renders replies through a widget whose runner is a sandboxed iframe loaded from
`https://cdn.platform.openai.com/deployments/dil/v14/runner.html`, and that host
answers 403 to mainland addresses. Moving that one host through a proxy and
nothing else turned the same page readable, in two rounds out of two.

So the host moves onto `dil.<our host>`, and these are the properties that
have to hold for that to be both working and safe.
"""
from __future__ import annotations

import pytest
from curl_cffi.requests import AsyncSession
from starlette.requests import Request

from mirror import rewrite, seats
from mirror.app import create_app, route_of
from mirror.config import RUNNER_HOST, Settings
from mirror.upstream import Gate
from tests.conftest import ACCOUNT, _serve, as_seat, make_pool
from tests.fake_upstream import OUR_COOKIE, FakeUpstream

RUNNER = ('<!doctype html><html><head>'
          '<meta http-equiv="Content-Security-Policy" content="default-src \'none\'; '
          "script-src 'sha256-AAAA' 'self' https://cdn.platform.openai.com/assets/dil/\">"
          '<script>parent.postMessage({kind:"ready"},"*")</script>'
          '<script type="module" src="/assets/dil/runner-X.js"></script>'
          "</head></html>").encode()
MODULE = b"export const ready = true;"


@pytest.fixture
async def runner_mirror():
    """A mirror reached by name, so the subdomain can be told from the page.

    `public_origin` is set the way production sets it; requests name the host
    they are for in the Host header, which is what a browser does.
    """
    upstream = FakeUpstream()
    await upstream.start()
    upstream.pages["/deployments/dil/v14/runner.html"] = ("text/html", RUNNER)
    upstream.pages["/assets/dil/runner-X.js"] = ("application/javascript", MODULE)
    upstream.extra_headers["/deployments/dil/v14/runner.html"] = [
        ("set-cookie", "__cf_bm=from-the-runner-host; Domain=openai.com; Path=/")]
    settings = Settings(
        upstream_origin=upstream.origin, proxy=None,
        cookies={"__Secure-next-auth.session-token": OUR_COOKIE},
        user_agent="MirrorTest/1.0", originator="chatgpt.com",
        sandbox_origin=upstream.origin, runner_origin=upstream.origin,
        public_origin="https://chat.example",
    )
    pool = make_pool(settings)
    async with _serve(create_app(pool)) as (base, _):
        async with AsyncSession() as client:
            yield client, base, upstream, pool
    await pool.aclose()
    await upstream.stop()


RUNNER_HOST_HEADER = {"Host": "dil.chat.example"}


# ---------------------------------------------------------------- the page


def test_the_bundle_points_the_runner_at_our_subdomain():
    """The exact shape the bundle carries, measured: a template literal."""
    bundle = "r=`https://cdn.platform.openai.com/deployments/dil/v14/runner.html`,i=r"
    out = rewrite.rewrite_text(bundle, "https://chat.example")
    assert "https://dil.chat.example/deployments/dil/v14/runner.html" in out
    assert RUNNER_HOST not in out


def test_the_page_policy_lets_the_frame_load():
    """The page's own CSP names the runner host in frame-src and script-src.
    Left alone, the browser would refuse our subdomain before asking for it."""
    policy = "frame-src 'self' https://cdn.platform.openai.com; script-src-elem https://cdn.platform.openai.com"
    out = rewrite.rewrite_policy(policy, "https://chat.example")
    assert "frame-src 'self' https://dil.chat.example" in out
    assert RUNNER_HOST not in out


def test_lookalike_hosts_are_not_moved():
    for text in ("https://cdn.platform.openai.com.evil.test/x",
                 "https://cdn.platform.openai.community/x",
                 "https://xcdn.platform.openai.com/x"):
        assert rewrite.rewrite_text(text, "https://chat.example") == text, text


def test_the_subdomain_is_not_mistaken_for_a_sandbox_label():
    settings = Settings(upstream_origin="u", proxy=None, cookies={}, user_agent="t",
                        originator="o", public_origin="https://chat.example")

    def kind_of(host: str) -> str:
        request = Request({"type": "http", "method": "GET", "path": "/", "query_string": b"",
                           "headers": [(b"host", host.encode())]})
        return route_of(request, settings, "x")[0]

    assert kind_of("dil.chat.example") == "runner"
    assert kind_of("connector-openai-deep-research.chat.example") == "sandbox"
    # The research component iframe is served from a three-level name on the
    # chat domain; it is the same sandbox application, not a new host to learn.
    assert kind_of("mcp-app-conn_123.chat.example") == "sandbox"
    assert kind_of("chat.example") == "chat"
    # A runner label on some other domain is not ours to serve: it is neither
    # the runner nor a label under our apex, so it is refused rather than
    # handed the credential-free sandbox (N8, 2026-11-20).
    assert kind_of("dil.elsewhere.example") == "deny"


# ---------------------------------------------------------------- the subdomain


async def test_the_runner_and_its_module_are_served(runner_mirror):
    client, base, upstream, _ = runner_mirror
    page = await client.get(f"{base}/deployments/dil/v14/runner.html", headers=RUNNER_HOST_HEADER)
    assert page.status_code == 200
    # The inline scripts are byte-identical, so the hashes the policy pins
    # them by still match. Only the policy's named host moved.
    assert b'<script>parent.postMessage({kind:"ready"},"*")</script>' in page.content
    assert b"https://dil.chat.example/assets/dil/" in page.content
    assert RUNNER_HOST.encode() not in page.content

    module = await client.get(f"{base}/assets/dil/runner-X.js", headers=RUNNER_HOST_HEADER)
    assert module.status_code == 200 and module.content == MODULE


async def test_nothing_of_the_account_goes_to_the_runner_host(runner_mirror):
    """It is a public file. The session cookie, the token and the seat pass are
    the account's, and have no business at a host they were not issued for."""
    client, base, upstream, _ = runner_mirror
    await client.get(f"{base}/deployments/dil/v14/runner.html",
                     headers={**RUNNER_HOST_HEADER, **as_seat(seats.OWNER),
                              "Authorization": "Bearer stand-in"})
    seen = upstream.seen[-1]
    assert "cookie" not in seen.headers
    assert "authorization" not in seen.headers


async def test_what_the_runner_host_sets_stays_out_of_the_account(runner_mirror):
    """Its `__cf_bm` has the same name as the account's own. Learned into the
    jar it would replace it, on every request the account makes afterwards.

    Two jars are checked, and the second one is the reason this test is worth
    re-reading: the runner is fetched on the **credential-free** connection
    (`Pool.public_gate`), and a jar that learns here would be sent on the *next*
    request that uses that same connection — which is the deep research sandbox,
    a third party's host. The account's own jar is the other half.
    """
    client, base, _, pool = runner_mirror
    account = await pool.worker(ACCOUNT)
    before = account.gate.jar.snapshot()
    public_before = pool.public_gate.jar.snapshot()
    await client.get(f"{base}/deployments/dil/v14/runner.html", headers=RUNNER_HOST_HEADER)
    assert account.gate.jar.snapshot() == before
    assert pool.public_gate.jar.snapshot() == public_before, \
        "runner 主机设的 cookie 进了公共连接的罐子，下一次就是发给沙箱的"


async def test_the_subdomain_is_not_a_way_to_reach_anything_else(runner_mirror):
    """No pass is needed here, so it must not be a door: the runner's two paths
    and nothing else, reads only."""
    client, base, upstream, _ = runner_mirror
    before = len(upstream.seen)
    for path in ("backend-api/conversations", "", "c/abc", "deployments/other/x"):
        answer = await client.get(f"{base}/{path}", headers=RUNNER_HOST_HEADER)
        assert answer.status_code == 404, path
    posted = await client.post(f"{base}/deployments/dil/v14/runner.html",
                               headers=RUNNER_HOST_HEADER, data=b"x")
    assert posted.status_code == 404
    assert len(upstream.seen) == before, "a refused path still went upstream"


async def test_the_page_itself_still_needs_a_pass(runner_mirror):
    """The exemption is for the runner's name only. The chat host is unchanged."""
    client, base, _, _ = runner_mirror
    page = await client.get(f"{base}/", headers={"Host": "chat.example"}, allow_redirects=False)
    assert page.status_code in (302, 401)


def test_a_configured_runner_host_replaces_the_derived_one():
    """The derived name is `<label>.<public host>`, which is right only when the
    public host is one level under a domain we own. Ours is `chat.chatshare.tv`,
    so the derived name would be two levels — and two levels cannot go through
    Cloudflare on a free certificate, which is the difference between 12 KB/s
    and megabytes per second from a mainland connection."""
    settings = Settings(upstream_origin="u", proxy=None, cookies={}, user_agent="t",
                        originator="o", public_origin="https://chat.chatshare.tv",
                        runner_public="dil.chatshare.tv")
    assert settings.runner_site == "dil.chatshare.tv"

    def kind_of(host: str) -> str:
        request = Request({"type": "http", "method": "GET", "path": "/", "query_string": b"",
                           "headers": [(b"host", host.encode())]})
        return route_of(request, settings, "x")[0]

    assert kind_of("dil.chatshare.tv") == "runner"
    # The derived name is no longer the runner: nothing serves it.
    assert kind_of("dil.chat.chatshare.tv") == "sandbox"

    bundle = "r=`https://cdn.platform.openai.com/deployments/dil/v14/runner.html`,i=r"
    out = rewrite.rewrite_text(bundle, "https://chat.chatshare.tv", "dil.chatshare.tv")
    assert "https://dil.chatshare.tv/deployments/dil/v14/runner.html" in out
    assert RUNNER_HOST not in out

    policy = "script-src-elem https://cdn.platform.openai.com"
    assert "dil.chatshare.tv" in rewrite.rewrite_policy(policy, "https://chat.chatshare.tv",
                                                        "dil.chatshare.tv")
    # And the request body that goes upstream names the real host again.
    body = '{"u":"https://dil.chatshare.tv/deployments/dil/v14/runner.html"}'
    assert ("https://cdn.platform.openai.com/deployments/dil/v14/runner.html"
            in rewrite.restore_sandbox_origin(body, "https://chat.chatshare.tv", "dil.chatshare.tv"))


async def test_the_configured_runner_host_is_what_gets_served():
    """End to end through the app: the configured name is the door, the derived
    one is not.

    Two upstreams, because one cannot tell the two routes apart: the runner
    route forwards to the runner's host and the sandbox route to the sandbox's,
    and with a single fake both would answer the same file.
    """
    runner_up = FakeUpstream()
    sandbox_up = FakeUpstream()
    await runner_up.start()
    await sandbox_up.start()
    runner_up.pages["/deployments/dil/v14/runner.html"] = ("text/html", RUNNER)
    settings = Settings(upstream_origin=sandbox_up.origin, proxy=None,
                        cookies={"__Secure-next-auth.session-token": OUR_COOKIE},
                        user_agent="MirrorTest/1.0", originator="chatgpt.com",
                        sandbox_origin=sandbox_up.origin, runner_origin=runner_up.origin,
                        public_origin="https://chat.example", runner_public="dil.example")
    gate = Gate(settings)
    try:
        async with _serve(create_app(make_pool(settings))) as (base, _):
            async with AsyncSession() as client:
                served = await client.get(f"{base}/deployments/dil/v14/runner.html",
                                          headers={"Host": "dil.example"})
                assert served.status_code == 200
                assert b"https://dil.example/assets/dil/" in served.content
                # The derived name is nobody's: it falls through to the sandbox,
                # which has no such path.
                other = await client.get(f"{base}/deployments/dil/v14/runner.html",
                                         headers={"Host": "dil.chat.example"})
                assert other.status_code == 404
    finally:
        await gate.aclose()
        await runner_up.stop()
        await sandbox_up.stop()


async def test_the_module_is_cached_and_the_entry_page_is_not_for_long(runner_mirror):
    """The module's name carries its own hash, so it can be kept for a year; the
    entry page has to be revalidated. Measured: the module arrives with no
    `cache-control` at all, and 185 KB refetched at 12 KB/s is the fifteen
    seconds before a reply can render on a connection without a proxy."""
    client, base, _, _ = runner_mirror
    page = await client.get(f"{base}/deployments/dil/v14/runner.html", headers=RUNNER_HOST_HEADER)
    assert "max-age=300" in page.headers["cache-control"]
    module = await client.get(f"{base}/assets/dil/runner-X.js", headers=RUNNER_HOST_HEADER)
    assert module.headers["cache-control"] == "public, max-age=31536000, immutable"
