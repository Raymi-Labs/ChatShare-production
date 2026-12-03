"""Work's account-level content, attributed per item.

Upstream has no seat identity: a project's author and a file's creator are the
account user. So the only evidence of who owns what is the id this mirror
claimed when the item was born, and the only place that evidence is applied is
the response filter. These tests drive the real ASGI app and a real HTTP round
trip to the fake upstream, so a filter that never runs is indistinguishable
from one that runs and hides nothing.
"""
from __future__ import annotations

import httpx
import pytest
import pytest_asyncio
from mirror.accounts import Account, StaticAccounts
from mirror.app import create_app
from mirror.config import Settings
from mirror.pool import Pool

from tests.conftest import ACCOUNT, as_seat
from tests.fake_upstream import FakeUpstream


@pytest_asyncio.fixture
async def work(tmp_path):
    upstream = FakeUpstream()
    await upstream.start()
    settings = Settings(
        upstream_origin=upstream.origin,
        proxy=None,
        cookies={},
        user_agent="WorkIsolation/1.0",
        originator="chatgpt.com",
        access_token="test-token",
        account_id=ACCOUNT,
        plan_type="plus",
        state_dir=str(tmp_path),
    )
    # Three seats keeps the feature split's arithmetic out of this suite: the
    # fake reports three uploads, so each seat's share is one.
    pool = Pool(settings, StaticAccounts([Account(ACCOUNT, plan="plus", seats=3)]))
    app = create_app(pool)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app),
                                 base_url="http://mirror.test",
                                 headers=as_seat("owner")) as client:
        try:
            yield client, pool, upstream
        finally:
            await pool.aclose()
    await upstream.stop()


SIDEBAR = "/backend-api/gizmos/snorlax/sidebar"


def test_project_id_is_recognised_in_both_measured_shapes():
    """The create response measured on acceptance (2026-11-22) is
    `resource.gizmo.id`; an earlier measurement wrote `resource.gizmo.gizmo.id`.
    Both list-item shapes exist too, so both paths are accepted. Missing one
    hides a passenger's own project while every status code stays 200.
    """
    from mirror import isolate, seats

    book = seats.SeatBook("").scoped("seat-1", "")
    claim_keys = ("resource.gizmo.id", "resource.gizmo.gizmo.id")
    assert isolate.claim_json(b'{"resource":{"gizmo":{"id":"g-flat"}}}',
                              claim_keys, "seat-1", book) == 1
    assert isolate.claim_json(b'{"resource":{"gizmo":{"gizmo":{"id":"g-nest"}}}}',
                              claim_keys, "seat-1", book) == 1
    raw = b'{"items":[{"gizmo":{"id":"g-flat"}},' \
          b'{"gizmo":{"gizmo":{"id":"g-nest"}}}],"cursor":null}'
    kept = isolate.filter_items(raw, ("gizmo.id", "gizmo.gizmo.id"), book, "seat-1")
    import json
    doc = json.loads(kept)
    assert [row["gizmo"].get("id") or row["gizmo"]["gizmo"]["id"]
            for row in doc["items"]] == ["g-flat", "g-nest"]


async def test_projects_are_per_item_and_guessed_ids_are_refused(work):
    """Both halves of project isolation: the list is filtered per item, and an
    id the seat does not own is refused before upstream is asked."""
    client, _, _ = work

    created = await client.post("/backend-api/projects", json={"name": "mine"},
                                headers=as_seat("seat-1"))
    assert created.status_code == 200
    assert created.json()["resource"]["gizmo"]["gizmo"]["id"] == "g-new"

    owner = await client.get(SIDEBAR)
    mine = await client.get(SIDEBAR, headers=as_seat("seat-1"))
    theirs = await client.get(SIDEBAR, headers=as_seat("seat-2"))

    assert {row["gizmo"]["gizmo"]["id"] for row in owner.json()["items"]} == {
        "g-1", "g-new"}, "号主应当看得到账号的全部项目"
    assert [row["gizmo"]["gizmo"]["id"] for row in mine.json()["items"]] == [
        "g-new"], "创建者看不到自己的项目"
    assert theirs.json()["items"] == [], "另一个席位看到了别人的项目"

    # `g-1` is unclaimed, so it is the owner's; `g-new` is seat-1's.
    assert (await client.get("/backend-api/gizmos/g-new",
                             headers=as_seat("seat-2"))).status_code == 403
    assert (await client.delete("/backend-api/gizmos/g-new",
                                headers=as_seat("seat-2"))).status_code == 403
    assert (await client.get("/backend-api/gizmos/g-new",
                             headers=as_seat("seat-1"))).status_code != 403


async def test_automations_are_per_item_and_actions_check_ownership(work):
    """An automation is attributed by its own id (claimed from `save`), with
    its conversation as the fallback. `set_status`/`remove` name it in the
    body, which the path rule cannot see, so the resource walk has to."""
    client, _, _ = work

    created = await client.post("/backend-api/automations/save",
                                json={"name": "mine"}, headers=as_seat("seat-1"))
    assert created.status_code == 200
    assert created.json()["id"] == "a-new"

    owner = await client.get("/backend-api/automations")
    mine = await client.get("/backend-api/automations", headers=as_seat("seat-1"))
    theirs = await client.get("/backend-api/automations", headers=as_seat("seat-2"))

    assert {row["id"] for row in owner.json()["items"]} == {"a-1", "a-new"}
    assert [row["id"] for row in mine.json()["items"]] == ["a-new"]
    assert theirs.json()["items"] == [], "另一个席位看到了别人的自动化"

    for action in ("set_status", "remove"):
        path = f"/backend-api/automations/{action}"
        assert (await client.post(path, json={"id": "a-new"},
                                  headers=as_seat("seat-2"))).status_code == 403, action
        assert (await client.post(path, json={"id": "a-new"},
                                  headers=as_seat("seat-1"))).status_code == 200, action


async def test_library_is_per_item_and_storage_usage_is_aggregate(work):
    """The library list is filtered by `file_id` (or the conversation that
    produced it); the storage total names nobody and stays unfiltered."""
    client, _, _ = work

    upload = await client.post("/backend-api/files", json={"file_name": "x"},
                               headers=as_seat("seat-1"))
    assert upload.status_code == 200
    assert upload.json()["file_id"] == "file_1"

    owner = await client.get("/backend-api/files/library/recents")
    mine = await client.get("/backend-api/files/library/recents",
                            headers=as_seat("seat-1"))
    theirs = await client.get("/backend-api/files/library/recents",
                              headers=as_seat("seat-2"))

    assert {row["file_id"] for row in owner.json()["items"]} == {"file_1", "file_2"}
    assert [row["file_id"] for row in mine.json()["items"]] == ["file_1"]
    assert theirs.json()["items"] == [], "另一个席位看到了别人的库文件"

    # A library file id nobody claimed is refused, and the upload's own file
    # id opens for its creator only.
    assert (await client.get(
        "/backend-api/files/library/files/libfile_1/download_redirect",
        headers=as_seat("seat-2"))).status_code == 403
    assert (await client.get("/backend-api/files/file_1/simple",
                             headers=as_seat("seat-2"))).status_code == 403
    assert (await client.get("/backend-api/files/file_1/simple",
                             headers=as_seat("seat-1"))).status_code != 403

    first = await client.get("/backend-api/files/library/storage/usage",
                             headers=as_seat("seat-1"))
    second = await client.get("/backend-api/files/library/storage/usage",
                              headers=as_seat("seat-2"))
    assert first.status_code == second.status_code == 200
    assert first.json() == second.json() == {"used_bytes": 1024,
                                             "total_bytes": 1048576}


@pytest.mark.parametrize("path", (
    SIDEBAR,
    "/backend-api/automations",
    "/backend-api/files/library/recents",
    "/backend-api/files/library/nodes",
    "/backend-api/files/library",
))
async def test_a_body_that_is_not_the_measured_list_fails_closed(work, path):
    """An unknown or unparseable list is an **empty list**, never the original.

    A parse failure is the one case where passing the body through hands over
    every seat's rows at once. The log line names the route and seat; it never
    carries the body.
    """
    client, _, upstream = work
    upstream.pages[path] = ("application/json", b'{"secret":"owner-content"}')
    response = await client.get(path, headers=as_seat("seat-1"))
    assert response.status_code == 200
    assert response.json() == {"items": []}
    assert b"owner-content" not in response.content

    upstream.pages[path] = ("application/json", b"not json at all")
    broken = await client.get(path, headers=as_seat("seat-1"))
    assert broken.status_code == 200
    assert broken.json() == {"items": []}
    assert b"not json" not in broken.content


async def test_two_seats_never_share_a_claimed_item(work):
    """The same path, two passes, two views: each seat sees only what it
    created. This is the property the per-item filter exists for, and it is
    checked end to end rather than on the filter alone."""
    client, _, _ = work

    await client.post("/backend-api/projects", json={}, headers=as_seat("seat-1"))
    # A second project created by seat-2 is not in the fake's list; the
    # automation create is the second independent claim.
    await client.post("/backend-api/automations/save", json={},
                      headers=as_seat("seat-2"))

    one = await client.get(SIDEBAR, headers=as_seat("seat-1"))
    two = await client.get(SIDEBAR, headers=as_seat("seat-2"))
    assert [row["gizmo"]["gizmo"]["id"] for row in one.json()["items"]] == ["g-new"]
    assert two.json()["items"] == []

    automations_one = await client.get("/backend-api/automations",
                                       headers=as_seat("seat-1"))
    automations_two = await client.get("/backend-api/automations",
                                       headers=as_seat("seat-2"))
    # `a-new` is claimed by seat-2's create; seat-1 sees nothing from it.
    assert automations_one.json()["items"] == []
    assert [row["id"] for row in automations_two.json()["items"]] == ["a-new"]
