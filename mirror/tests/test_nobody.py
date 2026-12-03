"""Nobody is the owner by default.

Measured on 2026-10-14: a clean browser with no cookie opened the public mirror
domain to a working composer and the owner's 26 conversations. No cookie meant
the owner seat. That made sense while the only visitor was the person who
held the account, and stopped making sense the day the domain was linked from a
public page.

Each test here fails on the half-built version of the fix, not on an
exception: a check that refuses the page but lets the API through, a signature
that is checked but never required, a pass that survives its seat being sold.
"""
from __future__ import annotations

import json
import time

import pytest
from curl_cffi.requests import AsyncSession

from mirror import entry, seats
from tests.conftest import ACCOUNT, as_seat, pass_for
from tests.test_entry import KEY, carpool, mirror  # noqa: F401  (fixtures)

LIST = "/backend-api/conversations?offset=0&limit=28&order=updated"
PAGE = {"accept": "text/html,application/xhtml+xml", "sec-fetch-mode": "navigate"}


@pytest.fixture
async def stranger(proxy):
    """The proxy, reached by a browser that has never been through `/enter`."""
    _, base, _, upstream = proxy
    async with AsyncSession() as client:
        yield client, base, upstream


# ---------------------------------------------------------------- no pass


@pytest.mark.parametrize("path", ["/", "/c/abc", "/backend-api/me", LIST,
                                  "/backend-api/conversation/abc",
                                  "/api/auth/session"])
async def test_no_pass_reaches_nothing_upstream(stranger, path):
    """The leak, on each road it took. Upstream must not hear of any of them —
    a refusal after forwarding would still have spent the account's trust, and
    the page itself carries the owner's name and conversation titles."""
    client, base, upstream = stranger
    before = len(upstream.seen)
    response = await client.get(f"{base}{path}", allow_redirects=False)
    assert response.status_code in (302, 401), f"{path} -> {response.status_code}"
    assert len(upstream.seen) == before, f"{path} went upstream with no pass"


async def test_a_write_with_no_pass_is_refused(stranger):
    """Reading was the leak that was seen. Writing is the one that costs: a
    message sent as the owner spends the account's allowance and lands in the
    owner's history."""
    client, base, upstream = stranger
    before = len(upstream.seen)
    sent = await client.post(f"{base}/backend-api/f/conversation", json={"messages": []})
    assert sent.status_code == 401
    assert len(upstream.seen) == before


async def test_a_page_load_is_sent_to_where_passes_come_from(mirror):
    """A browser landing on the mirror is a person, and a 401 is a dead end for
    a person. The carpool site is where seats are handed out; its dashboard
    sends a stranger on to its own login."""
    _, base, carpool = mirror
    async with AsyncSession() as client:
        landed = await client.get(f"{base}/", headers=PAGE, allow_redirects=False)
    assert landed.status_code == 302
    assert landed.headers["location"] == f"{carpool.origin}/admin/access"
    # And it must not be remembered: the same URL answers differently once
    # the browser holds a pass.
    assert "no-store" in landed.headers.get("cache-control", "")


async def test_an_api_call_with_no_pass_gets_an_answer_the_app_understands(stranger):
    """The app treats 401 as a session that has ended. A redirect would hand its
    fetch an HTML login page to parse as JSON."""
    client, base, _ = stranger
    answer = await client.get(f"{base}{LIST}", headers={"accept": "*/*"},
                              allow_redirects=False)
    assert answer.status_code == 401
    assert answer.headers["content-type"].startswith("application/json")


async def test_a_stranger_cannot_map_the_wall(stranger):
    """A path the wall refuses and a path it allows must look the same to
    somebody with no pass. If the wall answered first, a stranger could walk
    the whole API and read off which features this plan offers — a map of the
    product, drawn without ever paying for it."""
    client, base, _ = stranger
    closed = await client.post(f"{base}/backend-api/share/v2/create", json={})
    open_ = await client.post(f"{base}/backend-api/f/conversation", json={})
    assert closed.status_code == open_.status_code == 401
    assert closed.json()["detail"] == open_.json()["detail"]


async def test_the_doors_stay_open(stranger):
    """What a stranger has to be able to reach: the courtesy script (no account
    data), and the front door itself. Shutting `/enter` behind a pass would
    make passes impossible to get."""
    client, base, _ = stranger
    from mirror import guard
    script = await client.get(f"{base}/{guard.SCRIPT_PATH}")
    assert script.status_code == 200
    # The proxy fixture has no carpool configured; the door says so rather
    # than asking for a pass.
    door = await client.get(f"{base}/{entry.PATH}?t=x", allow_redirects=False)
    assert door.status_code == 404


async def test_the_sandbox_needs_no_pass(stranger):
    """The deep research widget is served at `<label>.<our host>` — a host the
    seat cookie is never sent to. Requiring a pass there would break deep
    research for everybody, and it carries no account authorization anyway."""
    client, base, upstream = stranger
    widget = await client.get(f"{base}/sandbox/sandbox-page")
    assert widget.status_code == 200
    assert upstream.seen[-1].target == "/sandbox-page"


# ---------------------------------------------------------------- forged passes


@pytest.mark.parametrize("cookie", [
    "owner",                                   # the old cookie, verbatim
    "seat-1",
    "owner.1.9999999999.AAAAAAAAAAAAAAAAAAAAAAAA",   # right shape, wrong mac
    "",
])
async def test_a_hand_written_seat_is_nobody(stranger, cookie):
    """The cookie used to be the seat name in plain text, so `owner` typed into
    devtools was the whole account. It is a signed pass now, and anything this
    process did not sign is the same as no pass."""
    client, base, upstream = stranger
    before = len(upstream.seen)
    answer = await client.get(f"{base}{LIST}",
                              headers={"Cookie": f"{seats.COOKIE}={cookie}"})
    assert answer.status_code == 401
    assert len(upstream.seen) == before


async def test_a_pass_cannot_be_promoted(stranger):
    """Change the seat inside a real pass and keep its signature. The signature
    covers the seat, or a passenger could make themselves the owner."""
    client, base, _ = stranger
    real = pass_for("seat-1")
    forged = "owner" + real[len("seat-1"):]
    answer = await client.get(f"{base}{LIST}",
                              headers={"Cookie": f"{seats.COOKIE}={forged}"})
    assert answer.status_code == 401


async def test_a_pass_cannot_be_extended(stranger):
    """Same, for the end date: a pass that could be pushed out by hand is a
    subscription nobody paid for."""
    client, base, _ = stranger
    account, seat, issued, expires, mac = pass_for("seat-1").split(".")
    forged = f"{account}.{seat}.{issued}.{int(expires) + 86400 * 365}.{mac}"
    answer = await client.get(f"{base}{LIST}",
                              headers={"Cookie": f"{seats.COOKIE}={forged}"})
    assert answer.status_code == 401


async def test_a_pass_from_another_key_is_nobody(stranger):
    """Signed, well-formed, unexpired, by somebody else's key. A second mirror,
    or a laptop running this code, must not mint passes for production."""
    client, base, _ = stranger
    alien = as_seat(seats.OWNER, secret="not-the-production-key")
    answer = await client.get(f"{base}{LIST}", headers=alien)
    assert answer.status_code == 401


async def test_an_expired_pass_is_nobody(stranger):
    """A pass ends when the entitlement does. Past that, the browser still holds
    the cookie if its max-age was wrong, and this is the check that matters."""
    client, base, _ = stranger
    stale = pass_for("seat-1", ends_at=time.time() - 1)
    answer = await client.get(f"{base}{LIST}",
                              headers={"Cookie": f"{seats.COOKIE}={stale}"})
    assert answer.status_code == 401


async def test_a_good_pass_still_works(stranger):
    """The control for every refusal above. Without it, a mirror that refuses
    everybody passes this whole file."""
    client, base, _ = stranger
    answer = await client.get(f"{base}{LIST}", headers=as_seat("seat-1"))
    assert answer.status_code == 200


async def test_a_pass_in_a_second_cookie_header_is_read(stranger):
    """HTTP/2 lets a browser split its cookies across several header fields.
    Starlette's `request.cookies` only reads the first, so a pass in the second
    read as no pass — the passenger sees the login page on a reload, and it
    looks random."""
    client, base, _ = stranger
    answer = await client.get(f"{base}{LIST}", headers=[
        ("cookie", "unrelated=1"),
        ("cookie", as_seat("seat-1")["Cookie"]),
    ])
    assert answer.status_code == 200


# ---------------------------------------------------------------- resale


async def test_selling_a_seat_retires_the_previous_pass(mirror):
    """Eviction forgets who owned what. That is half of it: the previous
    occupant's pass is still validly signed, still unexpired, and still names
    the seat — so without this they would read the *next* buyer's
    conversations, the leak eviction exists to prevent."""
    client, base, carpool = mirror
    carpool.seat_for["first"] = "seat-2"
    async with AsyncSession() as first:
        landed = await first.get(f"{base}/{entry.PATH}?t=first", allow_redirects=False)
        assert landed.status_code == 200
        before = await first.get(f"{base}{LIST}")
        assert before.status_code == 200

        released = await client.post(f"{base}/{entry.RELEASE_PATH}",
                                     json={"account_id": ACCOUNT, "seat": "seat-2", "binding_id": "b-1"},
                                     headers={"x-mirror-internal-key": KEY})
        assert released.status_code == 200

        after = await first.get(f"{base}{LIST}")
        assert after.status_code == 401, "the previous occupant still holds the seat"

    # The next buyer, entering after the release, is in.
    carpool.seat_for["second"] = "seat-2"
    async with AsyncSession() as second:
        await second.get(f"{base}/{entry.PATH}?t=second", allow_redirects=False)
        assert (await second.get(f"{base}{LIST}")).status_code == 200


def test_a_release_outlives_a_restart(tmp_path):
    """The release time is what retires old passes. Kept only in memory, every
    one of them would come back to life on the next container restart."""
    path = str(tmp_path / "ledger.json")
    book = seats.SeatBook(path)
    key = seats.pass_key("k")
    old, _ = seats.issue_pass(key, ACCOUNT, "seat-2", time.time() + 3600)
    book.evict("seat-2")
    assert seats.read_pass(key, old, lambda _: seats.SeatBook(path)) is None


def test_the_first_ledger_format_still_loads(tmp_path):
    """The deployed ledger is the bare ownership map. Reading it as nothing
    would hand every passenger's conversations back to the owner."""
    path = tmp_path / "ledger.json"
    path.write_text(json.dumps({"conv-a": "seat-1"}))
    assert seats.SeatBook(str(path)).owner_of("conv-a") == "seat-1"


# ---------------------------------------------------------------- the pass itself


async def test_the_pass_ends_when_the_entitlement_does(mirror):
    """The cookie's max-age is the entitlement's remaining time, not thirty days
    flat. Otherwise a lapsed passenger keeps a working chat."""
    client, base, carpool = mirror
    carpool.seat_for["short"] = "seat-1"
    carpool.ends_at = time.time() + 120
    landed = await client.get(f"{base}/{entry.PATH}?t=short", allow_redirects=False)
    cookie = landed.headers.get("set-cookie", "").lower()
    max_age = int(cookie.split("max-age=")[1].split(";")[0])
    assert 100 <= max_age <= 120, max_age


async def test_an_answer_with_no_end_is_not_a_seat(mirror):
    """A carpool site that forgot to say when the entitlement ends gets no pass.
    A pass with no end would outlive the thing it was issued for."""
    client, base, carpool = mirror
    carpool.seat_for["endless"] = "seat-1"
    carpool.ends_at = None
    refused = await client.get(f"{base}/{entry.PATH}?t=endless", allow_redirects=False)
    assert refused.status_code == 400
    assert "set-cookie" not in {k.lower() for k in refused.headers}


async def test_the_way_back_is_a_public_address(mirror):
    """Production reaches the carpool site over the host loopback. Every link a
    person can click has to be the public name, or "回到 ChatShare" leads to a
    private address."""
    client, base, carpool = mirror
    refused = await client.get(f"{base}/{entry.PATH}?t=never", allow_redirects=False)
    # The fixture's carpool has no separate public origin, so the door is the
    # same origin; the settings test below covers the split.
    assert carpool.origin in refused.text


def test_the_public_door_wins_over_the_loopback():
    from mirror.config import Settings
    settings = Settings(upstream_origin="u", proxy=None, cookies={}, user_agent="t",
                        originator="o", control_origin="http://172.17.0.1:60412",
                        control_key="k", control_public="https://carpool.example")
    assert settings.control_door == "https://carpool.example"


# ------------------------------------------------- 上游的静态包（不要席位，但要窄）


async def test_静态包没有席位也拿得到_而且可缓存(stranger):
    """上游那份静态包是**故意不要席位**的，而理由是量出来的。

    带 pass cookie 的响应在边缘不可缓存，于是 Cloudflare 每一次页面加载都来
    这台机器取 4.4 MB（实测 17 个文件全是 `cf-cache-status: MISS`，串行 7.4 秒
    ——那就是「进聊天要 3-4 秒」的大头）。这些是上游自己的公开文件、文件名是
    内容哈希、每个席位拿到的字节都一样，所以放行不交出任何东西；而哈希名
    意味着一次改动就是一个新 URL，所以可以永久缓存。
    """
    client, base, upstream = stranger
    before = len(upstream.seen)
    response = await client.get(f"{base}/cdn/assets/app.js")
    assert response.status_code == 200, response.text[:120]
    assert response.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert len(upstream.seen) > before, "静态包应当从上游取（公开的那一份）"


async def test_豁免只覆盖那三个前缀_其余照旧要席位(stranger):
    """**豁免宽一格，这个进程就是一个公开转发器。**

    `favicon.ico` 看起来也像静态、`/cdn` 少一个斜杠也像，但它们不在名单里；
    而 `/`（那是有席位的文档）是名单里**最不能**加进去的那个。
    """
    client, base, upstream = stranger
    for path in ("/favicon.ico", "/manifest.json", "/assets", "/cdn",
                 "/cdn-cgi/rum", "/", "/backend-api/me"):
        before = len(upstream.seen)
        response = await client.get(f"{base}{path}", allow_redirects=False)
        assert response.status_code in (302, 401), f"{path} -> {response.status_code}"
        assert len(upstream.seen) == before, f"{path} 没有席位也到了上游"


def test_grant_expiry_returns_to_independent_access_entry():
    from mirror.app import _no_pass
    from mirror.config import Settings
    from starlette.requests import Request
    request = Request({'type': 'http', 'method': 'GET', 'path': '/c/synthetic',
                       'headers': [(b'accept', b'text/html')]})
    settings = Settings(upstream_origin='https://upstream.example', proxy='', cookies={},
                        user_agent='test', originator='test', managed_sessions=True,
                        control_origin='https://public.example')
    response = _no_pass('/c/synthetic', request, settings)
    assert response.status_code == 302
    assert response.headers['location'] == 'https://public.example/admin/access'
