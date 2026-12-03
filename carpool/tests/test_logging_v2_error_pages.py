"""Logging v2 step 3 (public site): HTML error pages and the home-page number."""
import re

from carpool.public_web import build
from httpx import ASGITransport, AsyncClient

from carpool import clock

RID = "0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f0f"
HTML = {"accept": "text/html,application/xhtml+xml", "sec-fetch-mode": "navigate"}


def _code(text):
    m = re.search(r"<code data-request-id>([0-9a-f]{32})</code>", text)
    return m.group(1) if m else None


def _client(db):
    app = build(db, origin="https://public.test", mirror_origin="https://mirror.test", entry_key="test-key")
    return AsyncClient(transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="https://public.test")


async def test_404_page_shows_number(db):
    async with _client(db) as c:
        r = await c.get("/no-such-page", headers={**HTML, "x-cs-edge-trusted": "1", "x-request-id": RID})
    assert r.status_code == 404 and r.headers["content-type"].startswith("text/html")
    assert _code(r.text) == RID == r.headers["x-request-id"]


async def test_api_errors_stay_json_with_number(db):
    async with _client(db) as c:
        r = await c.get("/no-such-page", headers={"accept": "application/json"})
    assert r.headers["content-type"].startswith("application/json")
    assert r.json()["request_id"] == r.headers["x-request-id"]


async def test_403_form_post_without_identity_renders_page(db):
    async with _client(db) as c:
        r = await c.post("/release/x", headers={**HTML, "origin": "https://public.test"})
    assert r.status_code == 403 and _code(r.text) == r.headers["x-request-id"]


async def test_home_notice_shows_number_of_the_redirecting_request(db, at):
    async with _client(db) as c:
        with clock.frozen(at):
            await c.post("/identity", headers={"origin": "https://public.test"})
            r = await c.post("/enter/plus", headers={"origin": "https://public.test",
                                                     "x-cs-edge-trusted": "1", "x-request-id": RID})
        assert r.status_code == 303
        location = r.headers["location"]
        assert "m=choose" in location and f"rid={RID}" in location
        home = await c.get(location)
    assert f"诊断编号：{RID}" in home.text


async def test_home_without_notice_shows_no_number(db):
    async with _client(db) as c:
        home = await c.get("/")
    assert "诊断编号" not in home.text


async def test_home_rejects_forged_rid_but_still_shows_a_number(db):
    async with _client(db) as c:
        home = await c.get("/?m=full&rid=<script>")
    assert "<script>" not in home.text
    m = re.search(r"诊断编号：([0-9a-f]{32})", home.text)
    assert m and m.group(1) == home.headers["x-request-id"]


async def test_unhandled_exception_renders_500_with_number(db, monkeypatch):
    from carpool import public_directory as directory

    def boom(*a, **k):
        raise RuntimeError("secret_detail")

    monkeypatch.setattr(directory, "list_on", boom)
    async with _client(db) as c:
        r = await c.get("/", headers={**HTML, "x-cs-edge-trusted": "1", "x-request-id": RID})
    assert r.status_code == 500 and _code(r.text) == RID
    assert "secret_detail" not in r.text
