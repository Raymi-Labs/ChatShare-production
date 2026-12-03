"""The ownership gate reads a conversation id by *shape*, not by position.

The rule this pins replaced was ``conversation/([^/]+)`` in the catch-all: it
took the segment after ``conversation/`` to be the id.  One rule, wrong in both
directions, and both directions are measured.

What actually arrived from a real browser session against a live account
(L1 app.log, 2026-09-14, one session)::

     48  GET    /backend-api/conversations?offset=0&limit=28&order=updated&...
     25  POST   /backend-api/conversation/experimental/generate_autocompletions
     12  GET    /backend-api/conversation/<id>/textdocs
     12  GET    /backend-api/conversation/<id>/stream_status
     10  GET    /backend-api/conversations/<id>?include_has_versions=true&...
      4  DELETE /backend-api/conversation/id/<id>
      1  PATCH  /backend-api/conversation/<id>

* Too narrow: ``conversations/<id>`` never matched (the regex wants ``/`` right
  after ``conversation``, and here comes ``s``), so the ownership check was
  skipped and the request went upstream -- the cross-Seed leak E2E reproduced.
* Too wide: ``conversation/id/<id>`` and ``conversation/experimental/...`` read
  ``id`` and ``experimental`` as conversation ids, so 29 legitimate requests per
  session were 404'd by our own gate.  ``conversation/id/<id>`` is the delete
  entrypoint (that is why deleting a conversation did nothing) and the
  autocompletions path is the whole autocomplete feature.

Shape alone is not enough either: a UUID appears on other resources (files,
gizmos).  So the family is decided by the *path* and the id is read out of it by
*shape* -- what was wrong was guessing the position, not recognising the family.
"""

import asyncio
import json

import pytest
from fastapi import HTTPException
from starlette.requests import Request
from starlette.responses import Response

OWNED = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"


def _request(path, method="GET", cookies=None, body=b""):
    headers = []
    if cookies:
        headers.append((b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode()))

    state = {"sent": False}

    async def receive():
        if not state["sent"]:
            state["sent"] = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.Future()

    scope = {
        "type": "http", "http_version": "1.1", "method": method,
        "path": path, "raw_path": path.encode(),
        "query_string": b"", "headers": headers, "scheme": "http",
        "client": ("127.0.0.1", 12345), "server": ("testserver", 80),
        "asgi": {"version": "3.0", "spec_version": "2.2"},
    }
    return Request(scope, receive)


@pytest.fixture
def shared_account(monkeypatch):
    """Two Seeds on one upstream account: the shape the product actually sells."""
    import utils.globals as globals

    monkeypatch.setattr(globals, "seed_map", {
        "seed-owner": {"token": "acct-a", "conversations": [OWNED]},
        "seed-other": {"token": "acct-a", "conversations": [OTHER]},
    }, raising=False)
    monkeypatch.setattr(globals, "conversation_map", {
        OWNED: {"id": OWNED, "title": "owner's own", "account": "acct-a", "is_archived": False},
        OTHER: {"id": OTHER, "title": "other's own", "account": "acct-a", "is_archived": False},
    }, raising=False)
    return globals.seed_map


@pytest.fixture
def proxied(monkeypatch):
    """Stand in for upstream and record which paths were forwarded.

    Which paths reach upstream is the whole question here: a response-only
    assertion passes for the wrong reason when a route answers 404 *after*
    proxying.
    """
    import gateway.backend as backend

    calls = []

    async def _proxy(request, path):
        calls.append(path)
        return Response(content=b'{"ok": true}', media_type="application/json")

    monkeypatch.setattr(backend, "chatgpt_reverse_proxy", _proxy)
    return calls


async def _call(path, method="GET", cookies=None, body=b""):
    import gateway.backend as backend

    return await backend.reverse_proxy(
        _request(f"/{path}", method=method, cookies=cookies, body=body), path)


# ---------------------------------------------------------------------------
# Too narrow: the plural detail path leaked to upstream.
# ---------------------------------------------------------------------------

async def test_another_seeds_conversation_detail_is_never_forwarded(shared_account, proxied):
    with pytest.raises(HTTPException) as exc:
        await _call(f"backend-api/conversations/{OTHER}", cookies={"token": "seed-owner"})

    assert exc.value.status_code == 404
    assert proxied == [], "the plural detail path is a second door to the same conversation"


async def test_the_owner_still_reaches_their_own_conversation_at_every_shape(
        shared_account, proxied):
    """The control: if the owner cannot get in either, the refusals mean nothing."""
    for path in (f"backend-api/conversation/{OWNED}",
                 f"backend-api/conversations/{OWNED}",
                 f"backend-api/conversation/{OWNED}/stream_status",
                 f"backend-api/conversation/{OWNED}/textdocs"):
        await _call(path, cookies={"token": "seed-owner"})

    assert proxied == [
        f"backend-api/conversation/{OWNED}",
        f"backend-api/conversations/{OWNED}",
        f"backend-api/conversation/{OWNED}/stream_status",
        f"backend-api/conversation/{OWNED}/textdocs",
    ]


# ---------------------------------------------------------------------------
# Too wide: the positional rule 404'd the frontend's own legitimate requests.
# ---------------------------------------------------------------------------

async def test_the_delete_entrypoint_reaches_upstream_for_the_owner(shared_account, proxied):
    """``conversation/id/<id>`` is the shape the frontend deletes with.

    The positional rule read the id as the literal string ``id``, so this was
    refused before it ever reached upstream -- which is why deleting a
    conversation did nothing and the entry came back on refresh.
    """
    await _call(f"backend-api/conversation/id/{OWNED}", method="DELETE",
                cookies={"token": "seed-owner"})

    assert proxied == [f"backend-api/conversation/id/{OWNED}"]


async def test_another_seeds_deletion_is_refused(shared_account, proxied):
    with pytest.raises(HTTPException) as exc:
        await _call(f"backend-api/conversation/id/{OTHER}", method="DELETE",
                    cookies={"token": "seed-owner"})

    assert exc.value.status_code == 404
    assert proxied == []


async def test_the_autocomplete_endpoint_is_not_read_as_a_conversation_id(
        shared_account, proxied):
    """``experimental`` was read as a conversation id: 25 refusals per session.

    Nobody reported this because it fails silently -- the feature simply never
    worked, on our own gate, without a visible error.
    """
    await _call("backend-api/conversation/experimental/generate_autocompletions",
                method="POST", cookies={"token": "seed-owner"}, body=b"{}")

    assert proxied == ["backend-api/conversation/experimental/generate_autocompletions"]


# ---------------------------------------------------------------------------
# The alias family carried the same data under a second name.
# ---------------------------------------------------------------------------

async def test_the_alias_collection_is_answered_locally_not_forwarded(shared_account, proxied):
    """``backend-alt`` resolves to the same upstream endpoint as ``backend-api``.

    Forwarding it returned the shared account's whole conversation list -- 28
    items on a two-Seed account, none of them the requester's.
    """
    response = await _call("backend-alt/conversations", cookies={"token": "seed-owner"})

    assert proxied == [], "a collection must never be forwarded on the mirror surface"
    payload = json.loads(response.body.decode())
    assert [item["id"] for item in payload["items"]] == [OWNED]


async def test_the_alias_ban_table_entry_bites(shared_account, proxied):
    """The ban table named only the ``backend-api`` spelling of each endpoint."""
    with pytest.raises(HTTPException) as exc:
        await _call("backend-alt/memories", cookies={"token": "seed-owner"})

    assert exc.value.status_code == 403
    assert proxied == []


# ---------------------------------------------------------------------------
# Shape alone must not condemn a UUID that is not a conversation.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("path", [
    f"backend-api/files/{OTHER}",
    f"backend-api/gizmos/{OTHER}/conversations",
    f"public-api/anything/{OTHER}",
])
async def test_a_uuid_outside_the_conversation_family_is_not_treated_as_one(
        shared_account, proxied, path, monkeypatch):
    # The independent shared-feature gate now denies GPTs. This test isolates
    # UUID classification; density policy has its own shared/solo coverage.
    from gateway import account_surface
    monkeypatch.setattr(account_surface, 'is_exclusive', lambda: True)
    await _call(path, cookies={"token": "seed-owner"})

    assert proxied == [path], "only the conversation family may be judged by id"
