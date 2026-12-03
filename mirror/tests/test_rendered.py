"""Conversations the page was handed before any API call was made.

Measured on 2026-10-14: a passenger who had never sent a message opened the
chat to a sidebar of 15 owner conversations. Every API response was filtered.
The titles were in the **document**: upstream sometimes serves a build that
server-renders the sidebar into the page as React Router's turbo-stream, and
`/c/<id>.data` carries a whole conversation the same way. It was the first
document after every restart of the mirror.

The streams here are made by the real turbo-stream encoder and read back by the
real decoder (vendored under `tests/vendor`). Reading them with this mirror's
own idea of the format would only prove the filter agrees with itself.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

from mirror import isolate, seats
from tests.conftest import as_seat

HERE = Path(__file__).parent
TURBO = HERE / "vendor" / "turbo-stream-2.4.1"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="needs node")


def _node(*args: str, stdin: str | None = None) -> str:
    done = subprocess.run(["node", str(HERE / "turbo.cjs"), *args], input=stdin,
                          capture_output=True, text=True, timeout=30,
                          env={**os.environ, "TURBO_STREAM": str(TURBO)})
    if done.returncode:
        raise AssertionError(done.stderr)
    return done.stdout


def encode(value, tmp_path) -> str:
    fixture = tmp_path / "fixture.json"
    fixture.write_text(json.dumps(value, ensure_ascii=False))
    return _node("encode", str(fixture))


def decode(stream: str):
    return json.loads(_node("decode", stdin=stream))


def conv(cid: str, title: str) -> dict:
    """A conversation record with the field every real one carries."""
    return {"id": cid, "title": title, "current_node": f"node-{cid}",
            "update_time": "2026-10-10T05:31:33Z"}


def sidebar(*items, deferred=True) -> dict:
    chats = {"items": list(items), "total": len(items), "limit": 28, "offset": 0}
    history = {"accountId": "acct", "chats": {"__promise__": chats} if deferred else chats}
    return {"loaderData": {"app.route": None, "authenticated-layout.route": {
        "data": {"sidebarHistory": {"__promise__": history} if deferred else history}}}}


def as_document(stream: str, cuts: int = 3) -> bytes:
    """Inline a stream the way upstream does: several `enqueue` calls in
    script tags, and the chunk boundaries not necessarily between lines."""
    step = max(1, len(stream) // cuts)
    chunks = [stream[i:i + step] for i in range(0, len(stream), step)]
    scripts = "".join(
        '<script nonce="n">window.__reactRouterContext.streamController.enqueue('
        + json.dumps(chunk, ensure_ascii=False).replace("<", "\\u003c") + ");</script>"
        for chunk in chunks)
    return (f"<!doctype html><html><head></head><body><div id=root></div>{scripts}"
            "<script>window.__reactRouterContext.streamController.close();</script>"
            "</body></html>").encode()


def stream_of(document: bytes) -> str:
    return "".join(json.loads(m.group(1)) for m in isolate._ENQUEUE.finditer(document))


@pytest.fixture
def book(tmp_path):
    ledger = seats.SeatBook(str(tmp_path / "ledger.json"))
    ledger.claim("conv-mine", "seat-1")
    return ledger


# ---------------------------------------------------------------- the stream


def test_a_passenger_keeps_their_own_and_loses_the_owners(book, tmp_path):
    raw = encode(sidebar(conv("conv-owner", "secret plan"), conv("conv-mine", "mine")),
                 tmp_path)
    out = isolate.filter_loader(raw.encode(), book, "seat-1", html=False).decode()

    chats = decode(out)["loaderData"]["authenticated-layout.route"]["data"][
        "sidebarHistory"]["chats"]
    assert [item["id"] for item in chats["items"]] == ["conv-mine"]
    assert chats["total"] == 1, "the count still promises the owner's rows"
    # Gone from the bytes, not just from the decoded view: anything in the
    # payload is readable from devtools.
    assert "secret plan" not in out and "conv-owner" not in out


def test_a_title_shared_with_a_kept_conversation_survives(book, tmp_path):
    """Strings are stored once. Overwriting the owner's title would also blank
    the passenger's own conversation of the same name."""
    raw = encode(sidebar(conv("conv-owner", "same"), conv("conv-mine", "same")), tmp_path)
    out = isolate.filter_loader(raw.encode(), book, "seat-1", html=False).decode()
    items = decode(out)["loaderData"]["authenticated-layout.route"]["data"][
        "sidebarHistory"]["chats"]["items"]
    assert items == [conv("conv-mine", "same")]


def test_the_owner_sees_everything(book, tmp_path):
    raw = encode(sidebar(conv("conv-owner", "secret plan")), tmp_path).encode()
    assert isolate.filter_loader(raw, book, seats.OWNER, html=False) is raw


def test_a_page_with_no_conversations_is_untouched(book, tmp_path):
    """The other build, the one measured most of the time. Nothing to do, and
    the bytes must come back as they were."""
    raw = encode({"loaderData": {"root": {"disableSSR": False}}}, tmp_path).encode()
    assert isolate.filter_loader(raw, book, "seat-1", html=False) is raw


def test_not_deferred_either(book, tmp_path):
    """Upstream defers the sidebar today. The filter must not depend on that."""
    raw = encode(sidebar(conv("conv-owner", "secret"), conv("conv-mine", "m"),
                         deferred=False), tmp_path)
    out = isolate.filter_loader(raw.encode(), book, "seat-1", html=False).decode()
    assert "secret" not in out
    items = decode(out)["loaderData"]["authenticated-layout.route"]["data"][
        "sidebarHistory"]["chats"]["items"]
    assert [item["id"] for item in items] == ["conv-mine"]


def test_a_whole_conversation_outside_a_list_is_refused(book, tmp_path):
    """`/c/<id>.data` carries one conversation, not in a list. There is nothing
    to shorten, so the only safe answer is no answer."""
    raw = encode({"loaderData": {"conversation-layout.route": {"data": {
        "conversation": {"__promise__": {"status": "loaded", "conversation": {
            **conv("conv-owner", "secret"), "conversation_id": "conv-owner",
            "mapping": {"n1": {"message": {"content": {"parts": ["the owner said"]}}}}}}}}}}},
        tmp_path)
    with pytest.raises(ValueError):
        isolate.filter_loader(raw.encode(), book, "seat-1", html=False)


def test_the_seats_own_conversation_page_passes(book, tmp_path):
    raw = encode({"loaderData": {"conversation-layout.route": {"data": {
        "conversation": {"__promise__": {"status": "loaded", "conversation": {
            **conv("conv-mine", "mine"), "conversation_id": "conv-mine"}}}}}}},
        tmp_path).encode()
    assert isolate.filter_loader(raw, book, "seat-1", html=False) is raw


def test_something_unreadable_is_refused_not_passed(book):
    """A body that mentions conversations in a shape this cannot parse is the
    shape nobody measured. Passing it through is the leak."""
    with pytest.raises(ValueError):
        isolate.filter_loader(b'{"current_node": broken', book, "seat-1", html=False)


# ---------------------------------------------------------------- the document


def test_the_document_is_filtered_across_its_chunks(book, tmp_path):
    raw = encode(sidebar(conv("conv-owner", "secret plan"), conv("conv-mine", "mine")),
                 tmp_path)
    page = as_document(raw, cuts=5)
    out = isolate.filter_loader(page, book, "seat-1", html=True)
    assert b"secret plan" not in out and b"conv-owner" not in out
    items = decode(stream_of(out))["loaderData"]["authenticated-layout.route"]["data"][
        "sidebarHistory"]["chats"]["items"]
    assert [item["id"] for item in items] == ["conv-mine"]
    # Everything around the scripts is as it was.
    assert out.startswith(b"<!doctype html><html><head></head><body><div id=root></div>")
    assert out.endswith(b"streamController.close();</script></body></html>")


def test_a_title_cannot_close_the_script(tmp_path):
    """A conversation is called whatever its author typed. Re-encoded without
    escaping, `</script>` in a kept title ends the script mid-stream."""
    ledger = seats.SeatBook(str(tmp_path / "l.json"))
    ledger.claim("conv-mine", "seat-1")
    raw = encode(sidebar(conv("conv-owner", "x"), conv("conv-mine", "</script><b>hi")),
                 tmp_path)
    out = isolate.filter_loader(as_document(raw), ledger, "seat-1", html=True)
    assert b"</script><b>" not in out
    items = decode(stream_of(out))["loaderData"]["authenticated-layout.route"]["data"][
        "sidebarHistory"]["chats"]["items"]
    assert items[0]["title"] == "</script><b>hi"


# ---------------------------------------------------------------- through the mirror


async def test_through_the_mirror_the_document_is_filtered(proxy, tmp_path):
    client, base, _, upstream = proxy
    raw = encode(sidebar(conv("conv-owner", "secret plan")), tmp_path)
    upstream.pages["/"] = ("text/html; charset=utf-8", as_document(raw))

    passenger = await client.get(f"{base}/", headers=as_seat("seat-1"))
    assert passenger.status_code == 200
    assert "secret plan" not in passenger.text
    assert passenger.headers.get("cache-control") == "no-store"

    owner = await client.get(f"{base}/")
    assert "secret plan" in owner.text


async def test_through_the_mirror_loader_data_is_filtered(proxy, tmp_path):
    """`.data` is `text/x-script`, which used to stream straight through."""
    client, base, _, upstream = proxy
    raw = encode(sidebar(conv("conv-owner", "secret plan")), tmp_path)
    upstream.pages["/c/abc.data"] = ("text/x-script; charset=utf-8", raw.encode())

    answer = await client.get(f"{base}/c/abc.data", headers=as_seat("seat-1"))
    assert answer.status_code == 200
    assert "secret plan" not in answer.text


async def test_through_the_mirror_someone_elses_conversation_page_goes_home(proxy, tmp_path):
    client, base, _, upstream = proxy
    raw = encode({"loaderData": {"c": {"data": {"conversation": {
        **conv("conv-owner", "secret"), "conversation_id": "conv-owner"}}}}}, tmp_path)
    upstream.pages["/c/conv-owner"] = ("text/html; charset=utf-8", as_document(raw))
    upstream.pages["/c/conv-owner.data"] = ("text/x-script; charset=utf-8", raw.encode())

    page = await client.get(f"{base}/c/conv-owner", headers=as_seat("seat-1"),
                            allow_redirects=False)
    assert page.status_code == 302 and page.headers["location"] == "/"
    data = await client.get(f"{base}/c/conv-owner.data", headers=as_seat("seat-1"))
    assert data.status_code == 403
    assert "secret" not in data.text


def test_any_surprise_is_a_refusal(book, tmp_path, monkeypatch):
    """Parse errors are ValueErrors already. This is the rest: whatever else a
    shape nobody measured can raise must still come out as a refusal, never as
    the body passed through."""
    raw = encode(sidebar(conv("conv-owner", "secret")), tmp_path).encode()

    def boom(*_):
        raise TypeError("a shape nobody measured")
    monkeypatch.setattr(isolate, "_filter_stream", boom)
    with pytest.raises(ValueError):
        isolate.filter_loader(raw, book, "seat-1", html=False)
