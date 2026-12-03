"""Logging v2 step 3 (mirror): error pages for navigations show the request number."""
import re

import httpx
from fastapi import FastAPI

from mirror import entry, errorpage
from mirror.observability import CURRENT, Context, Middleware

RID = "abababababababababababababababab"


def _code(text):
    m = re.search(r"<code data-request-id[^>]*>([0-9a-f]{32})</code>", text)
    return m.group(1) if m else None


def test_refused_entry_page_shows_current_number():
    token = CURRENT.set(Context(trace=RID[:16], request=RID))
    try:
        html = entry.refused("https://site.test/app")
    finally:
        CURRENT.reset(token)
    assert _code(html) == RID and 'href="https://site.test/app"' in html


def test_error_page_escapes_and_offers_retry_only_when_useful():
    token = CURRENT.set(Context(trace=RID[:16], request=RID))
    try:
        p503 = errorpage.page(503, home='"/><script>')
        p403 = errorpage.page(403)
    finally:
        CURRENT.reset(token)
    assert "<script>" not in p503 and _code(p503) == RID and "重试" in p503
    assert "重试" not in p403


def _app():
    class Sink:
        def add(self, row, span=False):
            pass

    app = FastAPI()

    @app.get("/boom")
    async def boom():
        raise RuntimeError("secret_detail_must_not_leak")

    app.add_middleware(Middleware, reporter=Sink(), internal_key="")
    return app


async def test_unhandled_error_on_navigation_renders_page_with_number():
    transport = httpx.ASGITransport(app=_app(), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://m") as c:
        r = await c.get("/boom", headers={"accept": "text/html", "sec-fetch-mode": "navigate"})
    assert r.status_code == 500 and r.headers["content-type"].startswith("text/html")
    assert _code(r.text) == r.headers["x-request-id"]
    assert "secret_detail_must_not_leak" not in r.text


async def test_unhandled_error_on_api_call_is_not_turned_into_html():
    transport = httpx.ASGITransport(app=_app(), raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://m") as c:
        r = await c.get("/boom", headers={"accept": "application/json"})
    assert r.status_code == 500
    assert not r.headers.get("content-type", "").startswith("text/html")
