"""End-to-end through a real socket: our app under uvicorn, a fake upstream, and
a real HTTP client.

Real sockets rather than an in-process ASGI shortcut, because the two things most
likely to go wrong in M0 — incremental delivery of a stream, and what upstream
actually receives — are exactly the things an in-process harness would normalise
away.
"""
from __future__ import annotations

import asyncio
import logging
import time

from curl_cffi.requests import AsyncSession
from starlette.requests import Request

from mirror import seats
from mirror.app import _is_session_cookie, _send_stream, create_app, route_of
from mirror.config import Settings
from mirror.upstream import Gate
from tests.conftest import as_seat
from tests.fake_upstream import OUR_COOKIE, REAL_TOKEN, STREAM_GAP, STREAM_TOKENS, FakeUpstream


async def _drain(source, sink, status=200):
    async for _ in _send_stream(source, sink, status):
        pass


async def _chunks(rows, delay=0.0):
    for row in rows:
        if delay:
            await asyncio.sleep(delay)
        yield row


async def test_a_send_only_succeeds_after_the_completion_marker() -> None:
    """200 响应头不是成功；流正常结束且出现 [DONE] 才是。"""
    seen: list[tuple[bool, str]] = []
    await _drain(_chunks([b"data: {\"v\":1}\n\n", b"data: [DONE]\n\n"]),
                 lambda ok, detail: seen.append((ok, detail)))
    assert seen == [(True, "stream completed")]

    seen.clear()
    from mirror.app import IncompleteStream
    with __import__('pytest').raises(IncompleteStream):
        await _drain(_chunks([b"data: {\"v\":1}\n\n"]),
                     lambda ok, detail: seen.append((ok, detail)))
    assert seen and seen[-1][0] is False
    assert "without completion" in seen[-1][1]


async def test_a_stalled_send_stream_is_a_failure(monkeypatch) -> None:
    """开流之后卡住（没有新字节）不能算成功，也不能无限等下去。"""
    import mirror.app as app_module
    monkeypatch.setattr(app_module, "STREAM_IDLE_SECONDS", 0.05)
    seen: list[tuple[bool, str]] = []

    async def slow():
        yield b"data: {\"v\":1}\n\n"
        await asyncio.sleep(0.3)
        yield b"data: [DONE]\n\n"

    with __import__("pytest").raises(asyncio.TimeoutError):
        await _drain(slow(), lambda ok, detail: seen.append((ok, detail)))
    assert seen and seen[-1][0] is False
    assert "idle" in seen[-1][1]


async def test_completion_is_independent_of_transport_chunk_boundaries():
    # A completion event can have metadata after its type. libcurl may deliver
    # it with the next frame; the marker need not be in the last 64 bytes.
    event = (b'data: {"type":"message_stream_complete","metadata":"'
             + b'x' * 200 + b'"}\n\n')
    for chunks in ([event], [event[:30], event[30:]], [bytes([b]) for b in event]):
        seen = []
        await _drain(_chunks(chunks), lambda ok, detail: seen.append((ok, detail)))
        assert seen == [(True, "stream completed")]


def test_every_session_cookie_chunk_is_recognised() -> None:
    """JWE 按 4096 字节切块，块数由长度决定；写死 .0/.1 会漏掉后面的块。"""
    for name in ("__Secure-next-auth.session-token",
                 "__Secure-next-auth.session-token.0",
                 "__Secure-next-auth.session-token.2",
                 "__Secure-next-auth.session-token.11"):
        assert _is_session_cookie(name), name
    for name in ("__Secure-next-auth.session-tokenx",
                 "__Secure-next-auth.session-token.a",
                 "session-token"):
        assert not _is_session_cookie(name), name


async def test_page_comes_back_on_our_origin(proxy):
    client, base, port, _ = proxy
    response = await client.get(f"{base}/")
    assert response.status_code == 200
    body = response.text

    assert "chatgpt.com" not in body
    assert f"127.0.0.1:{port}/cdn/assets/app.js" in body
    assert f"127.0.0.1:{port}/c/abc" in body
    # Protocol-relative URLs keep their shape, only the host moves.
    assert f"//127.0.0.1:{port}/favicon.ico" in body


async def test_cookies_are_rehosted(proxy):
    client, base, _, _ = proxy
    response = await client.get(f"{base}/")
    set_cookie = response.headers.get("set-cookie", "")
    assert "Domain" not in set_cookie
    assert "Path=/" in set_cookie


async def test_the_page_always_boots_into_the_chat_surface(proxy):
    """The report: "我刷新之后，它会自动停留在工作，而不是聊天".

    Measured, and the measurement is the whole reason this lives in a header:
    toggling the surface switcher issues **zero requests**. The app writes
    `oai-chat-surface-mode` itself, reads it while booting, and clears it after.
    So nothing reaches a server, the wall has nothing to refuse, and the greyed
    switcher only removes the *control* — a browser already holding `work` kept
    landing in the Work surface on every load. Setting it to `chat` on each
    document means a stale value cannot survive one page load.

    Verified by hand before it was written: setting the cookie to `chat` and
    reloading flipped the switcher from `工作=true` to `聊天=true`.
    """
    client, base, _, _ = proxy
    response = await client.get(f"{base}/")
    cookies = response.headers.get_list("set-cookie")
    ours = [value for value in cookies if "oai-chat-surface-mode" in value]
    assert ours, "文档上没有表面 cookie"
    assert "oai-chat-surface-mode=chat" in ours[-1]
    # Last, so that if upstream ever sets it too, ours is the value the browser
    # keeps.
    assert "oai-chat-surface-mode" in cookies[-1], "我们那条必须在最后"


async def test_the_surface_cookie_stops_at_the_document(proxy):
    """It belongs to the chat page. The widget is a different application under
    our origin and an API response is not a page at all — setting a boot
    preference on either would be editing something that is not ours."""
    client, base, _, _ = proxy
    widget = await client.get(f"{base}/sandbox/sandbox-page")
    assert not [v for v in widget.headers.get_list("set-cookie")
                if "oai-chat-surface-mode" in v]
    api = await client.get(f"{base}/backend-api/me")
    assert not [v for v in api.headers.get_list("set-cookie")
                if "oai-chat-surface-mode" in v]


async def test_the_document_is_always_revalidated(proxy):
    """The report: "我刚才试了一下，根本就没有变化。现在线上部署的那个服务还是老样子."

    The deploy had in fact happened — the server was serving the new rules, and
    `curl` saw them. The browser was not: it held `guard.js?v=b563af5292` while
    the server offered `v=36507cb98c`, and the new rules were simply absent from
    the document that browser was running. Clearing the cache fixed it.

    The cause was that the document carried **no `cache-control` at all**, so
    Chrome cached the HTML heuristically. That is not a cosmetic staleness: the
    courtesy layer travels inside the document — the stylesheet inline, and the
    script URL that is the only thing busting the script's own long cache — so a
    stale document is stale enforcement. A passenger would have had no way to
    know, and no reason to clear anything.

    `no-cache` rather than `no-store`, so the copy may be kept and merely has to
    be revalidated; upstream's validators still save the transfer.
    """
    client, base, _, _ = proxy
    response = await client.get(f"{base}/")
    assert response.status_code == 200
    directive = response.headers.get("cache-control", "")
    assert "no-cache" in directive, f"文档可以被浏览器缓存: {directive!r}"
    # And the thing that makes it matter is in there.
    assert "/__chatshare/guard.js" in response.text


async def test_an_asset_is_still_cacheable(proxy):
    """The document is revalidated; the megabytes are not. Measured once that a
    cold load moves 26.4 MB, so making everything uncacheable to fix a stale
    stylesheet would trade one visible bug for a slow page on every load."""
    client, base, _, _ = proxy
    asset = await client.get(f"{base}/cdn/assets/app.js")
    assert "no-cache" not in asset.headers.get("cache-control", "")

    script = await client.get(f"{base}/__chatshare/guard.js")
    assert "max-age=31536000" in script.headers["cache-control"], \
        "脚本靠 URL 指纹失效，不靠短 TTL"


async def test_owner_identity_reaches_the_browser(proxy):
    """V3-1 was cancelled on purpose, so the account's own name and address now
    come through. Asserted rather than assumed: the same response is where the
    credential is taken out, so a change to one is a change to both."""
    client, base, _, _ = proxy
    body = (await client.get(f"{base}/backend-api/me")).text
    assert "owner@example.com" in body
    assert "user-real" in body


async def test_the_real_token_never_reaches_the_browser(proxy):
    """The one thing the screen is for. Without this the browser holds the
    account's bearer token, and every gate built on top of the mirror is
    bypassable from devtools."""
    client, base, _, _ = proxy
    body = (await client.get(f"{base}/api/auth/session")).text
    assert REAL_TOKEN.decode() not in body
    assert '"accessToken":"eyJ' in body, "换成形状对的替身，不是留空"
    assert '"sessionToken":""' in body
    assert "203.0.113.9" not in body, "出口地址也不下发"


async def test_csp_allows_our_own_sandbox(proxy):
    """The policy names hosts the page is allowed to frame, and it allows the
    deep research sandbox by name. Forwarded untouched it forbids *our* sandbox,
    and the browser enforces that by refusing the frame before any request is
    made — leaving nothing downstream to notice.

    The scheme moves with the host: `https://*.web-sandbox.…` becomes
    `https://*.<us>`, which would not match the http frame we actually serve.
    """
    client, base, _, _ = proxy
    csp = (await client.get(f"{base}/")).headers["content-security-policy"]
    assert "chatgpt.com" not in csp
    assert "oaiusercontent.com" not in csp
    assert f"{base}" in csp
    assert f"http://*.{base.split('://')[1]}" in csp


async def test_bundle_is_rewritten_too(proxy):
    """The frontend decides its API base from these literals. Unrewritten, the
    browser would talk to the official site cross-origin."""
    client, base, port, _ = proxy
    response = await client.get(f"{base}/cdn/assets/app.js")
    assert "chatgpt.com" not in response.text
    assert f"location.origin===`http://127.0.0.1:{port}`" in response.text


async def test_json_urls_are_rewritten_including_escaped_form(proxy):
    """`response.json()` succeeding is half the assertion: the rewritten body has
    to still be parseable, or the page breaks instead of merely linking wrong."""
    client, base, port, _ = proxy
    response = await client.get(f"{base}/backend-api/me")
    payload = response.json()
    assert payload["plan_type"] == "free"
    assert payload["avatar"] == f"http://127.0.0.1:{port}/avatar/u1.png"
    assert payload["escaped"] == f"http://127.0.0.1:{port}/c/def"
    assert "chatgpt.com" not in response.text


async def test_redirects_are_rewritten_not_followed(proxy):
    client, base, port, _ = proxy
    response = await client.get(f"{base}/backend-api/ecosystem/redirect",
                                allow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == f"http://127.0.0.1:{port}/after"


async def test_a_path_outside_the_whitelist_never_reaches_upstream(proxy):
    """The wall, and the difference between a wall and a courtesy message: the
    request must not be forwarded *at all*. A refusal that upstream had also
    served would still have spent the account's trust, and for something like
    `share/v2/create` would already have had its effect."""
    client, base, _, upstream = proxy
    before = list(upstream.seen)
    response = await client.post(f"{base}/backend-api/share/v2/create", json={})
    assert response.status_code == 403
    assert response.headers.get("x-chatshare-denied") == "1"
    assert upstream.seen == before, "上游收到了本该被墙掉的请求"
    assert "should_never_exist" not in response.text


async def test_an_upstream_error_leaves_a_trace(proxy, caplog):
    """A passenger's "Content failed to load / Try Again" is either our wall or
    upstream answering badly, and the denial log only covers the first. This is the
    one failure that cannot be diagnosed after the fact: it is intermittent, and
    without a line in the log there is nothing to look at the next time it happens.

    The path is one the whitelist admits, so the test is about the upstream status
    rather than about our own refusal.
    """
    client, base, _, _ = proxy
    with caplog.at_level(logging.WARNING, logger="mirror"):
        response = await client.get(f"{base}/backend-api/ecosystem/boom")
    assert response.status_code == 500, "上游的状态要如实转给浏览器"
    assert any("upstream status=500" in record.getMessage() for record in caplog.records), \
        [record.getMessage() for record in caplog.records]


async def test_the_page_still_gets_what_it_needs(proxy):
    """A whitelist that refuses the page's own shell is not a whitelist, it is an
    outage. These are the paths a real load actually makes."""
    client, base, _, _ = proxy
    for path in ("", "backend-api/me", "api/auth/session", "cdn/assets/app.js"):
        response = await client.get(f"{base}/{path}")
        assert response.status_code == 200, path
        assert "x-chatshare-denied" not in response.headers, path


async def test_a_readable_path_cannot_be_written(proxy):
    """The shape the first live walk produced, and the reason it exists: refusing
    the read of `settings/user` did not hide a feature, it put "couldn't be
    loaded / Retry" in the middle of the sidebar. Reading renders the page;
    writing changes the owner's account, and only the read is in the table."""
    client, base, _, upstream = proxy
    before = list(upstream.seen)

    read = await client.get(f"{base}/backend-api/settings/user")
    assert "x-chatshare-denied" not in read.headers, "读被拦了，页面要报错"

    write = await client.patch(f"{base}/backend-api/settings/user", json={"x": 1})
    assert write.status_code == 403
    assert write.headers.get("x-chatshare-denied") == "1"
    assert len(upstream.seen) == len(before) + 1, "只有那次读该到上游"
    assert [seen for seen in upstream.seen if seen.method == "PATCH"] == []


async def test_the_tool_catalogue_is_filtered_on_the_way_back(proxy):
    """Same whitelist, read a second time: what the wall would refuse, the
    frontend is not told to offer. Otherwise the passenger clicks a button that
    can only ever fail."""
    client, base, _, _ = proxy
    payload = (await client.get(f"{base}/backend-api/models")).json()
    assert payload["models"][0]["enabled_tools"] == ["tools", "search"]
    assert payload["models"][1]["enabled_tools"] == ["tools"]


async def test_the_browser_cookie_is_replaced_by_ours(proxy):
    """The session is ours and the destination is rewritten. That includes the
    seat pass: it means something to this process and nothing upstream, and an
    owner pass is a credential that has no business leaving the box."""
    client, base, _, upstream = proxy
    owner = as_seat(seats.OWNER)["Cookie"]
    await client.get(f"{base}/backend-api/me",
                     headers={"Cookie": f"user-smuggled=1; {owner}",
                              "Referer": f"{base}/c/abc?x=1"})
    seen = upstream.seen[-1]
    assert seen.headers["cookie"] == f"__Secure-next-auth.session-token={OUR_COOKIE}; oai-locale=zh-CN"
    assert "user-smuggled" not in seen.headers["cookie"]
    assert seats.COOKIE not in seen.headers["cookie"]
    assert seen.headers["referer"] == f"{upstream.origin}/c/abc?x=1"
    assert seen.headers["host"] == f"127.0.0.1:{upstream.port}"


async def test_origin_is_dropped_on_safe_methods(proxy):
    """Measured on the live account: the same asset URL returns 400 with an
    `Origin` and 200 without. A browser only attaches `Origin` to a plain GET
    because Vite's `crossorigin` module preloads force CORS mode — it asserts
    nothing, and the asset host rejects it."""
    client, base, _, upstream = proxy
    await client.get(f"{base}/backend-api/me", headers={"Origin": base})
    assert "origin" not in upstream.seen[-1].headers


async def test_origin_is_rewritten_on_writes(proxy):
    """On a write it is a real same-origin claim, so it is rewritten rather than
    dropped — this is exactly what a browser on the official origin would send."""
    client, base, _, upstream = proxy
    await client.post(f"{base}/backend-api/f/conversation",
                      headers={"Origin": base}, json={})
    assert upstream.seen[-1].headers["origin"] == upstream.origin


async def test_origin_and_referer_are_not_invented(proxy):
    """A top-level navigation carries neither. Adding them would be a header a
    real Chrome does not produce, and Cloudflare treats that as a signal."""
    client, base, _, upstream = proxy
    await client.get(f"{base}/")
    seen = upstream.seen[-1]
    assert "origin" not in seen.headers
    assert "referer" not in seen.headers


async def test_accept_encoding_is_forwarded_not_overridden(proxy):
    """Forcing `identity` cost us a 403 challenge on the live account: a Chrome
    TLS fingerprint that refuses compression is self-contradictory."""
    client, base, _, upstream = proxy
    await client.get(f"{base}/", headers={"Accept-Encoding": "gzip, deflate, br, zstd"})
    assert upstream.seen[-1].headers["accept-encoding"] == "gzip, deflate, br, zstd"


async def test_proxy_hop_headers_never_reach_upstream(proxy):
    """Measured on the deployed host, and it cost fifteen of seventeen page loads
    in an hour: put this domain behind Cloudflare and every request reaching the
    origin carries `CF-Connecting-IP` naming the real passenger. The mirror
    relayed it to chatgpt.com, chatgpt.com's own Cloudflare saw a client address
    that could not be ours, and answered **403 instead of the app** — a blank
    error page where the SPA should be.

    Same URL, same session, seconds apart:

        baseline                        200
        + CF-Connecting-IP: 1.2.3.4     403
        + X-Forwarded-For: 1.2.3.4      200
        + CDN-Loop / CF-Ray             200

    They are hop descriptions, not something a browser sends, so the whole
    family goes: relaying any of them makes our request look like something it
    is not, which is the same reason `Origin` is dropped above.
    """
    client, base, _, upstream = proxy
    await client.get(f"{base}/", headers={
        "CF-Connecting-IP": "1.2.3.4",
        "CF-IPCountry": "US",
        "CF-Ray": "abc123-SJC",
        "CF-Visitor": '{"scheme":"https"}',
        "CDN-Loop": "cloudflare",
        "X-Forwarded-For": "1.2.3.4",
        "X-Forwarded-Proto": "https",
    })
    seen = upstream.seen[-1]
    for name in ("cf-connecting-ip", "cf-ipcountry", "cf-ray", "cf-visitor",
                 "cdn-loop", "x-forwarded-for", "x-forwarded-proto"):
        assert name not in seen.headers, name


async def test_sandbox_is_served_from_our_own_origin(proxy):
    """The whole point of the prefix: the widget must share an origin with the
    page that embeds it, or its hardcoded `postMessage` targetOrigin never
    matches and the browser drops every message without a trace."""
    client, base, _, upstream = proxy
    response = await client.get(f"{base}/sandbox/sandbox-page")
    assert response.status_code == 200
    body = response.text

    # The prefix was stripped before forwarding, and it really went to the
    # sandbox upstream rather than to the chat upstream.
    assert upstream.seen[-1].target == "/sandbox-page"
    # Its root-relative asset reference moved under the prefix with it, or the
    # browser would ask our root, get a 404, and never run the module.
    assert 'src="/sandbox/assets/main-BfZiUNUl.js"' in body
    # And the targetOrigin now names the origin the parent is actually on.
    assert f'targetOrigin="{base}"' in body
    assert "chatgpt.com" not in body


async def test_labelled_subdomain_is_served_in_place(proxy):
    """The widget is loaded from `<label>.<sandbox host>`. Those names all land
    here and are served **in place** — whatever wrote that name into the frame
    also addresses it by that name when posting to it, so redirecting it to the
    main origin would leave the two ends talking about different origins and
    both directions of the handshake would be dropped."""
    client, base, port, upstream = proxy
    settings = Settings(
        upstream_origin=upstream.origin, proxy=None,
        cookies={}, user_agent="MirrorTest/1.0", originator="chatgpt.com",
        sandbox_origin=upstream.origin,
        public_origin=f"http://localhost:{port}",
    )
    labelled = Request({
        "type": "http", "method": "GET", "path": "/", "query_string": b"app=chatgpt",
        "headers": [(b"host", f"connector-openai-deep-research.localhost:{port}".encode())],
    })
    assert route_of(labelled, settings, "") == ("sandbox", "", False)

    main = Request({
        "type": "http", "method": "GET", "path": "/", "query_string": b"",
        "headers": [(b"host", f"localhost:{port}".encode())],
    })
    assert route_of(main, settings, "backend-api/me") == ("chat", "backend-api/me", False)
    # The explicit prefix still works, and there the assets do need moving.
    assert route_of(main, settings, "sandbox/assets/a.js") == ("sandbox", "assets/a.js", True)


async def test_stream_arrives_incrementally(proxy):
    """The whole point of the mirror. If the response were buffered anywhere on
    the way, every frame would land at once at the end — and the page would look
    like it simply never answers."""
    client, base, _, _ = proxy
    started = time.monotonic()
    arrivals: list[float] = []
    body = b""

    response = await client.post(f"{base}/backend-api/f/conversation",
                                 json={"message": "hi"}, stream=True)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/event-stream")
    assert response.headers.get("x-accel-buffering") == "no"
    async for chunk in response.aiter_content():
        arrivals.append(time.monotonic() - started)
        body += chunk

    assert b"[DONE]" in body
    assert len(arrivals) >= len(STREAM_TOKENS)
    spread = arrivals[-1] - arrivals[0]
    assert spread > STREAM_GAP * (len(STREAM_TOKENS) - 1) * 0.6, (
        f"frames arrived together ({spread:.3f}s apart), the stream was buffered"
    )


async def test_stream_frames_are_not_rewritten(proxy):
    """Rewriting a stream means buffering it. Frame bodies are passed through
    byte-for-byte even though they contain an official URL."""
    client, base, _, _ = proxy
    response = await client.post(f"{base}/backend-api/f/conversation", json={}, stream=True)
    body = b""
    async for chunk in response.aiter_content():
        body += chunk
    assert b"https://chatgpt.com/c/abc" in body


async def test_widget_descriptor_is_cached(proxy):
    """The one response big enough to be worth caching: 13.8 MB, byte-identical
    across requests, and refetched on every conversation open. The second read
    must not go upstream at all."""
    client, base, _, upstream = proxy
    first = await client.get(f"{base}/backend-api/ecosystem/widget?uri=connectors%3A%2F%2Fx")
    seen_after_first = len(upstream.seen)
    second = await client.get(f"{base}/backend-api/ecosystem/widget?uri=connectors%3A%2F%2Fx")
    assert first.status_code == second.status_code
    assert first.content == second.content
    assert len(upstream.seen) == seen_after_first, "second read went upstream"

    # A different account must not be served another account's descriptor.
    await client.get(f"{base}/backend-api/ecosystem/widget?uri=connectors%3A%2F%2Fx",
                     headers={"Authorization": "Bearer someone-else"})
    assert len(upstream.seen) == seen_after_first + 1

    # Anything else is never cached.
    a = len(upstream.seen)
    await client.get(f"{base}/backend-api/me")
    await client.get(f"{base}/backend-api/me")
    assert len(upstream.seen) == a + 2


def test_only_one_authorization_header_goes_upstream():
    """HTTP/2 header names arrive **lowercased**. Letting the copy loop keep the
    browser's `authorization` and then adding our own produces two Authorization
    headers on the same request — and Cloudflare answers a duplicated header with
    a bare 400 that looks like an upstream outage. Found exactly that way: every
    API call started returning 400 the moment the gate began stamping the real
    token on.
    """
    from mirror.config import Settings
    from mirror.upstream import Gate

    gate = Gate(Settings(upstream_origin="https://chatgpt.com", proxy=None,
                         cookies={}, user_agent="t", originator="chatgpt.com"))
    headers = gate.outbound_headers(
        {"authorization": "Bearer stand-in-from-browser", "accept": "*/*"},
        "GET", "https://chatgpt.com", "Bearer the-real-one",
    )
    names = [name.lower() for name in headers]
    assert names.count("authorization") == 1
    assert headers[[k for k in headers if k.lower() == "authorization"][0]] == "Bearer the-real-one"


def test_an_alternate_upstream_is_told_what_the_real_browser_says() -> None:
    """`Host` is where the request goes; `Origin` is what it claims to be, and the
    two differ for a second upstream. Measured against the ad sync host whose
    absence stopped the app booting — same request, only the Origin changing:

        (no Origin)                    403
        Origin: https://chatgpt.com    400   <- accepted
        Origin: https://bzr.openai.com 403
        Origin: https://<our host>     403
    """
    from mirror.upstream import Gate

    gate = Gate(Settings(upstream_origin="https://chatgpt.com", proxy=None,
                         cookies={}, user_agent="t", originator="chatgpt.com"))
    headers = gate.outbound_headers(
        {"origin": "https://bzr.example", "referer": "https://bzr.example/v1/obi/sync"},
        "POST", "https://bzr.openai.com", None,
        claim_origin="https://chatgpt.com",
    )
    assert headers["Host"] == "bzr.openai.com", "目的地是 bzr"
    assert headers["Origin"] == "https://chatgpt.com", "身份是 chatgpt.com"
    assert headers["Referer"] == "https://chatgpt.com/v1/obi/sync"


def test_internal_proxy_headers_never_reach_upstream() -> None:
    """x-real-ip 是跳板/OVH 自己加的；浏览器从不发，上游也不该看到。"""
    from mirror.upstream import Gate

    gate = Gate(Settings(upstream_origin="https://chatgpt.com", proxy=None,
                         cookies={}, user_agent="t", originator="chatgpt.com"))
    headers = gate.outbound_headers(
        {"x-real-ip": "203.0.113.9", "x-forwarded-for": "203.0.113.9"},
        "GET", "https://chatgpt.com")
    names = {name.lower() for name in headers}
    assert "x-real-ip" not in names and "x-forwarded-for" not in names


def test_an_alternate_upstream_gets_no_account_credentials() -> None:
    """Cookie、bearer 和档案身份只属于号的 upstream，不属于 bzr。"""
    from mirror.upstream import Gate

    gate = Gate(Settings(upstream_origin="https://chatgpt.com", proxy=None,
                         cookies={"secret": "jar-value"},
                         user_agent="t", originator="chatgpt.com"))
    headers = gate.outbound_headers(
        {"cookie": "browser=seat", "authorization": "Bearer stand-in",
         "origin": "https://bzr.example"},
        "POST", "https://bzr.openai.com", "Bearer real-token",
        claim_origin="https://chatgpt.com", credentials=False,
    )
    names = {name.lower() for name in headers}
    assert "cookie" not in names and "authorization" not in names
    # 目的地和身份声明仍然要对，否则 bzr 直接 403。
    assert headers["Host"] == "bzr.openai.com"
    assert headers["Origin"] == "https://chatgpt.com"


async def test_a_throttled_list_is_answered_from_the_copy(proxy):
    """Measured on this deployment: `/backend-api/conversations` returns 429 on
    the fourth request inside a minute, and the page then shows "请求过于频繁"
    over everything until the bucket refills. Every seat of the account shares
    that one bucket, so ordinary use of a carpool reaches it — and the client
    retries when it is refused, which is what keeps it refused.

    So the list is held briefly, and when upstream does refuse, the copy is
    served. A sidebar a few seconds old beats a wall.
    """
    client, base, _, upstream = proxy
    path = "/backend-api/conversations?offset=0&limit=28&order=updated"

    first = await client.get(f"{base}{path}")
    assert first.status_code == 200

    upstream.fail_next("/backend-api/conversations", status=429)
    second = await client.get(f"{base}{path}")
    assert second.status_code == 200, "上游 429 不该变成乘客看到的墙"


async def test_号主的会话cookie不转给浏览器(proxy):
    """量出来的那条，两件事一起修掉。

    (1) 它是**号主的会话凭据**：库里的号主会话被 `upstream.Gate` 在服务端盖上，
        浏览器那份谁都不读——而 `screen.py` 存在的理由正是「乘客不该能从 devtools
        里把号主的凭据拿出来用」。
    (2) 它是**撑破 Cloudflare 请求头上限的那 4.7 KB**：2026-10-16 实测乘客浏览器
        在那个域上有 10,116 字节 cookie，而 curl 二分下来 9,000 字节没事、9,500 就
        520。这就是「chat.chatshare.tv 在 Chrome 里 520」的全部原因。

    豁免要窄：小的 next-auth cookie（csrf/回调）和镜像自己发的那个都得照旧。
    """
    client, base, _, upstream = proxy
    seat = as_seat(seats.OWNER)["Cookie"]
    page = await client.get(f"{base}/", headers={"Cookie": seat})
    raw = (page.headers.get_list("set-cookie") if hasattr(page.headers, "get_list")
           else [page.headers.get("set-cookie", "")])
    joined = " | ".join(raw).lower()
    # 值必须是空的：删除指令长这样 `名字=; Path=/; Max-Age=0`，所以不能只看有没有 `=`。
    for one in raw:
        if "session-token" in one.lower():
            value = one.split(";")[0].split("=", 1)[1].strip().strip('"')
            assert value == "", f"会话 cookie 带了值（{len(value)} 字节）"
    # 但**要发一条删除**：已经带过这个 cookie 的浏览器（部署前访问过的）
    # 不删就还是 4.7 KB，还是 520——而那在我们的日志里什么都看不见。
    assert joined.count("max-age=0") >= 3, "没有把已有的那几条会话 cookie 删掉"
    assert "oai-chat-surface-mode" in joined, "镜像自己那个 cookie 也不发了？豁免太宽"


async def test_binary_response_is_passed_through_byte_for_byte(proxy):
    """附件的缩略图（`estuary/content`）是 PNG：既不解码也不改写。

    实测 2026-10-18：它被当成文本走进筛查，客户端拿到 502，气泡里是
    「图片加载失败」。字节里同时带 `\\u` 与官方主机名，两个触发条件都亮着。
    """
    client, base, port, _ = proxy
    from tests.fake_upstream import ESTUARY_PNG
    response = await client.get(
        f"{base}/backend-api/estuary/content?id=file_1&ts=1&p=fsns&cid=1&sig=x&v=0")
    assert response.status_code == 200
    assert response.content == ESTUARY_PNG


async def test_stream_error_is_distinct_from_missing_completion():
    seen = []
    raw = b'data: {"error":{"code":"rate_limit_exceeded","message":"private"}}\n\ndata: [DONE]\n\n'
    await _drain(_chunks([raw]), lambda ok, detail: seen.append((ok, detail)))
    assert seen == [(False, 'stream error: rate_limit')]


async def test_a_request_without_a_pass_does_not_claim_the_seat_expired(proxy):
    """A credential-less 401 must not block the tab as "seat expired".

    The anonymous upstream SPA fetches credential-free paths on its own. Saying
    "seat expired" on those stopped the periodic activity check that carries
    account state to seated tabs. The marker is only honest when the request
    carried a pass and that pass was rejected.
    """
    _, base, _, _ = proxy
    async with AsyncSession() as bare:
        anonymous = await bare.get(f"{base}/backend-api/me")
        stale = await bare.get(
            f"{base}/backend-api/me",
            headers={"cookie": f"{seats.COOKIE}=not-a-pass"})
    assert anonymous.status_code == 401
    assert "x-chatshare-denied" not in anonymous.headers
    assert stale.status_code == 401
    assert stale.headers.get("x-chatshare-denied") == "1"


async def test_image_preview_post_is_scoped_to_the_files_owner(proxy):
    """The POST the web client sends is allowed, but only for the seat's own file.

    This is the ported `Policy.match` branch; the existing per-seat item guard
    must still decide ownership. An unowned id may not reach upstream at all.
    """
    client, base, _, upstream = proxy
    before = len(upstream.seen)
    denied = await client.post(
        f"{base}/backend-api/files/file-unowned/image_safety_preview",
        headers=as_seat("seat-2"))
    assert denied.status_code == 403
    assert denied.headers.get("x-chatshare-denied") == "1"
    assert len(upstream.seen) == before, "an unowned file preview reached upstream"

    allowed = await client.post(
        f"{base}/backend-api/files/file-owner/image_safety_preview")
    assert allowed.status_code != 403
    assert any(
        seen.target.startswith("/backend-api/files/file-owner/image_safety_preview")
        for seen in upstream.seen[before:]), "the owner's preview never reached upstream"
