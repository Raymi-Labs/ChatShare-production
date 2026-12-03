"""Two seats, one account, and the only thing keeping them apart.

Upstream has one account and hands out its whole view of it. Nothing in a
conversation says who made it. So ownership is written down by the mirror, at
the two moments it can be: when the content is created, and when the list comes
back.

The tests that matter here are the ones that would pass with the feature
half-built — a filter that removes nothing, an ownership map that defaults the
wrong way — so each one is written to fail on that, not on an exception.
"""
from __future__ import annotations

import pytest
import pytest_asyncio
from mirror.app import create_app
from mirror.config import Settings
from mirror.pool import Pool

from mirror import policy, seatpage, seats
from tests.conftest import ACCOUNT, _serve, as_seat, make_pool, seat_of
from tests.fake_upstream import NEW_CONVERSATION_ID, OUR_COOKIE, FakeUpstream

LIST = "/backend-api/conversations?offset=0&limit=28&order=updated"


@pytest_asyncio.fixture
async def plus_proxy():
    """The same app on the **plus** plan, for the calls that are writes.

    The wall refuses writes on the free plan by design — "reads are wide, writes
    are narrow" — so a POST can only be observed from the seat layer on the plan
    a passenger on a plus car actually gets. Without this fixture the test would
    be measuring the wall and calling it isolation.
    """
    upstream = FakeUpstream()
    await upstream.start()
    settings = Settings(
        upstream_origin=upstream.origin,
        proxy=None,
        cookies={"__Secure-next-auth.session-token": OUR_COOKIE},
        user_agent="MirrorTest/1.0",
        originator="chatgpt.com",
        access_token="test-token",
        account_id=ACCOUNT,
        plan_type="plus",
        sandbox_origin=upstream.origin,
    )
    pool: Pool = make_pool(settings)
    async with _serve(create_app(pool)) as (base, port):
        from curl_cffi.requests import AsyncSession
        async with AsyncSession(headers=as_seat(seats.OWNER)) as client:
            yield client, base, port, upstream
    await pool.aclose()
    await upstream.stop()




async def test_a_seat_cannot_send_into_another_seats_conversation(plus_proxy):
    """URL 的隔离规则只看路径；conversation_id 在**请求体**里。

    第一发由 seat-1 创建并登记；seat-2 拿着这个 id 再发，必须在调用上游之前
    拒绝，而不是让上游把内容吐回来、事后再登记。
    """
    client, base, _, upstream = plus_proxy
    first = await client.post(f"{base}/backend-api/f/conversation",
                              json={"messages": []}, headers=as_seat("seat-1"))
    assert first.status_code == 200
    before = len(upstream.seen)

    response = await client.post(
        f"{base}/backend-api/f/conversation",
        json={"conversation_id": NEW_CONVERSATION_ID, "messages": []},
        headers=as_seat("seat-2"))
    assert response.status_code == 403
    assert len(upstream.seen) == before, "拒绝发生在上游调用之后"


async def _ids(response) -> list[str]:
    return [item["id"] for item in response.json()["items"]]


async def test_a_new_conversation_does_not_hide_behind_a_cached_sidebar(proxy):
    """Measured on the deployed host, with the browser: a passenger sends a
    message, the conversation is created, and **their own** sidebar does not show
    it.

    The list is cached for its TTL, and the client asks for the sidebar about a
    second after the first token — inside that window — so the answer it gets was
    built before the conversation existed. Nothing about it looks wrong from
    either side; the only symptom is the passenger not finding what they just
    sent. The claim is the one moment we learn the view changed, so the entry
    written a moment ago goes then.
    """
    client, base, _, _ = proxy
    before = await client.get(f"{base}{LIST}", headers=as_seat("seat-1"))
    assert await _ids(before) == [], "还没发过，侧栏应当是空的"

    sent = await client.post(f"{base}/backend-api/f/conversation",
                             json={"messages": []}, headers=as_seat("seat-1"))
    assert sent.status_code == 200

    after = await client.get(f"{base}{LIST}", headers=as_seat("seat-1"))
    assert await _ids(after) == [NEW_CONVERSATION_ID], \
        "缓存把刚发的那条挡在外面了"


async def test_a_new_conversation_is_claimed_by_the_seat_that_sent_it(proxy):
    """The id exists in exactly one place — an event inside the send's own
    stream — and the claim has to be taken from there or not at all.

    Measured on the live account, which is what ruled out the two obvious
    answers: the request carries `conversation_id: null` (the client invents a
    local id, and never asks the server for it), and `conversation/init` answers
    with entitlements rather than an id.
    """
    client, base, _, _ = proxy
    response = await client.post(f"{base}/backend-api/f/conversation",
                                 json={"messages": []}, headers=as_seat("seat-1"))
    assert response.status_code == 200

    mine = await client.get(f"{base}{LIST}", headers=as_seat("seat-1"))
    assert await _ids(mine) == [NEW_CONVERSATION_ID], "发出去的对话没归到自己名下"


async def test_the_list_is_the_accounts_and_the_passenger_sees_only_theirs(proxy):
    """The failure this exists for: the sidebar is upstream's list of everything
    on the account, and the passenger is the one who must not be shown it."""
    client, base, _, _ = proxy
    await client.post(f"{base}/backend-api/f/conversation", json={},
                      headers=as_seat("seat-1"))

    mine = await client.get(f"{base}{LIST}", headers=as_seat("seat-1"))
    theirs = await client.get(f"{base}{LIST}", headers=as_seat("seat-2"))
    owner = await client.get(f"{base}{LIST}")

    assert await _ids(mine) == [NEW_CONVERSATION_ID]
    assert await _ids(theirs) == [], "另一个席位看到了不属于它的对话"
    assert len(await _ids(owner)) == 4, "号主应当看得到全部"
    # The count is the account's; left alone it advertises the rows the
    # passenger is not being shown, and the sidebar pages on it.
    assert mine.json()["total"] == 1
    assert theirs.json()["total"] == 0


async def test_a_conversation_that_is_not_yours_does_not_open(proxy):
    """The deep link. The page shell is the same shell for everybody, so the
    only thing standing between a passenger and somebody else's conversation is
    the data call behind it."""
    client, base, _, upstream = proxy
    await client.post(f"{base}/backend-api/f/conversation", json={},
                      headers=as_seat("seat-1"))
    before = len(upstream.seen)

    theirs = await client.get(f"{base}/backend-api/conversations/{NEW_CONVERSATION_ID}",
                              headers=as_seat("seat-2"))
    assert theirs.status_code == 403
    assert theirs.headers.get("x-chatshare-denied") == "1"
    assert len(upstream.seen) == before, "跨席位的请求不该到达上游"

    mine = await client.get(f"{base}/backend-api/conversations/{NEW_CONVERSATION_ID}",
                            headers=as_seat("seat-1"))
    assert mine.status_code == 200


async def test_unclaimed_content_belongs_to_the_owner(proxy):
    """The account has a history that predates any of this. Defaulting those to
    "nobody" would make the owner open their own account and find it empty — and
    would also mean a lost ledger silently showed everything to everyone."""
    client, base, _, _ = proxy
    owner = await client.get(f"{base}{LIST}")
    assert len(await _ids(owner)) == 4

    passenger = await client.get(f"{base}{LIST}", headers=as_seat("seat-1"))
    assert await _ids(passenger) == [], "没登记过的内容露给乘客了"


async def test_a_path_that_names_no_content_still_passes(proxy):
    """`conversation/init` sits under the same prefix as the ids and is a literal
    the page calls on every load. Read as an id it would be refused, and the app
    would break in a way that looks like a backend problem."""
    client, base, _, _ = proxy
    response = await client.get(f"{base}/backend-api/conversation/init",
                                headers=as_seat("seat-2"))
    assert response.status_code != 403


async def test_the_chooser_hands_out_a_seat(proxy):
    """The mock front door, and the thing that makes this walkable by hand: enter
    as 席位一, make something, come back, enter as 席位二, and it is not there."""
    client, base, _, _ = proxy

    page = await client.get(f"{base}/{seatpage.PATH}/")
    assert page.status_code == 200
    assert "席位一" in page.text and "席位二" in page.text

    enter = await client.get(f"{base}/{seatpage.SEATS_PATH}/seat-1",
                             allow_redirects=False)
    assert enter.status_code == 200
    assert seat_of(enter) == (ACCOUNT, "seat-1")
    # A page, not a redirect, and it has to clear the app's cache before it
    # navigates — that cache is keyed by the account, which every seat shares, so
    # a switch would otherwise paint the previous seat's sidebar first.
    assert "cache/" in enter.text and "location.replace" in enter.text
    assert enter.text.index('localStorage.removeItem') < enter.text.index('location.replace')

    # A name the chooser never offered is not a seat.
    assert (await client.get(f"{base}/{seatpage.SEATS_PATH}/admin",
                             allow_redirects=False)).status_code == 404


def test_a_seat_name_has_one_shape() -> None:
    """Seat names are written into a file and into log lines. Anything outside
    the shape is no seat at all — and, since the owner stopped being the
    default, never quietly the owner."""
    assert seats.valid_seat("seat-1") == "seat-1"
    assert seats.valid_seat("../../etc/passwd") is None
    assert seats.valid_seat("a b") is None
    assert seats.valid_seat("") is None
    assert seats.valid_seat(None) is None


def test_the_rules_cover_the_paths_that_carry_content() -> None:
    """A table, so a path that carries somebody's content has to be written on
    it. The three modes are the three moments: what is listed, what is opened,
    and what is born."""
    list_paths = {"backend-api/conversations", "backend-api/my/recent/uploaded_images"}
    for path in list_paths:
        rule = policy.seat_rule(path)
        assert rule is not None and rule.mode == "list", path
        assert rule.key, path

    # An image is owned through the conversation that produced it. Filtering by
    # `id` would have hidden every image from every seat, including their own —
    # the `s_` id is claimed by nothing.
    images = policy.seat_rule("backend-api/my/recent/image_gen")
    assert images is not None and images.mode == "list"
    assert images.key == "conversation_id", "图像要按生成它的对话归属"

    for path in ("backend-api/f/conversation", "backend-api/files"):
        claim = policy.seat_rule(path)
        assert claim is not None and claim.mode == "claim", path
        assert claim.key, path

    claim = policy.seat_rule("backend-api/f/conversation")
    assert claim is not None and claim.mode == "claim"

    for path, content in (("backend-api/conversations/abc", "abc"),
                          ("backend-api/conversation/abc", "abc"),
                          ("backend-api/conversation/abc/textdocs", "abc")):
        rule = policy.seat_rule(path)
        assert rule is not None and rule.mode == "item", path
        assert policy.seat_content_id(rule, path) == content

    init = policy.seat_rule("backend-api/conversation/init")
    assert policy.seat_content_id(init, "backend-api/conversation/init") is None


def test_id_segment_is_a_verb_and_literals_are_not_content_ids() -> None:
    """The client deletes a conversation under `conversation/id/<uuid>`.

    `id` is a marker, not the thing being deleted. Reading it as the content id
    made the seat guard reject every delete with "this content is not yours",
    even when the ledger held the exact binding. The observed literal subpaths
    under `conversation/` must stay literal too, otherwise the next one becomes a
    false 403 as well.
    """
    uuid = "6ad438a3-44a0-83ea-8c7d-504ef23289ea"
    for path in (f"backend-api/conversation/id/{uuid}",
                 f"backend-api/conversations/id/{uuid}"):
        rule = policy.seat_rule(path)
        assert rule is not None and rule.mode == "item", path
        assert policy.seat_content_id(rule, path) == uuid, path

    for path in ("backend-api/conversation/init",
                 "backend-api/conversation/experimental/generate_entity_autocompletions",
                 "backend-api/conversation/implicit_message_feedback",
                 "backend-api/conversation/id"):
        rule = policy.seat_rule(path)
        assert rule is not None and rule.mode == "item", path
        assert policy.seat_content_id(rule, path) is None, path

    # The file aliases still name the file after the alias, not the alias itself.
    for path, content in (
        ("backend-api/files/download/file_abc", "file_abc"),
        ("backend-api/files/upload_reservations/file_abc/complete", "file_abc"),
        ("backend-api/files/download/id/file_abc", "file_abc"),
    ):
        rule = policy.seat_rule(path)
        assert policy.seat_content_id(rule, path) == content, path


async def test_an_image_belongs_to_the_conversation_that_made_it(proxy):
    """A generated image has no owner of its own; it has a conversation.

    Measured: the list item carries `conversation_id` beside its own
    `id: s_648fa115…`, and that `s_` id appears nowhere else — not in the send
    stream, not in the conversation payload — so there is nothing to claim it
    by. Keying the filter on `id` would have hidden every image from every seat,
    including the one that asked for it, without anything visibly failing.
    """
    client, base, _, _ = proxy
    await client.post(f"{base}/backend-api/f/conversation", json={},
                      headers=as_seat("seat-1"))

    mine = await client.get(f"{base}/backend-api/my/recent/image_gen?limit=5",
                            headers=as_seat("seat-1"))
    theirs = await client.get(f"{base}/backend-api/my/recent/image_gen?limit=5",
                              headers=as_seat("seat-2"))
    owner = await client.get(f"{base}/backend-api/my/recent/image_gen?limit=5")

    assert [i["id"] for i in mine.json()["items"]] == ["s_bbb"], "自己的图看不到"
    assert theirs.json()["items"] == [], "别人的图看到了"
    assert len(owner.json()["items"]) == 2


async def test_the_accounts_own_collections_are_the_owners(proxy):
    """A project belongs to the seat that created it, per item.

    Measured on the deployed host before this: a seat read
    `gizmos/snorlax/sidebar` and got the owner's projects back. The entry is
    closed in the interface, which is exactly why it went unnoticed — "the UI
    does not offer it" was standing in for "the data is not theirs", and those
    are different claims.

    The id is claimed from the create response
    (`resource.gizmo.gizmo.id`); an unclaimed project still belongs to the
    account's owner seat and is invisible to every passenger.
    """
    client, base, _, _ = proxy
    path = "/backend-api/gizmos/snorlax/sidebar"

    created = await client.post(f"{base}/backend-api/projects",
                                json={"name": "mine"}, headers=as_seat("seat-1"))
    assert created.status_code == 200
    assert created.json()["resource"]["gizmo"]["gizmo"]["id"] == "g-new"

    owner = await client.get(f"{base}{path}")
    mine = await client.get(f"{base}{path}", headers=as_seat("seat-1"))
    theirs = await client.get(f"{base}{path}", headers=as_seat("seat-2"))

    assert {row["gizmo"]["gizmo"]["id"] for row in owner.json()["items"]} == {
        "g-1", "g-new"}, "号主应当看得到账号的全部项目"
    assert [row["gizmo"]["gizmo"]["id"] for row in mine.json()["items"]] == [
        "g-new"], "创建者看不到自己刚建的项目"
    assert theirs.json()["items"] == [], "乘客看到了账号级的集合"


async def test_a_collection_whose_list_field_has_another_name(proxy):
    """Measured on the deployed host: the plugins collection holds its list under
    `plugins`, not `items`. A rule that assumed `items` emptied nothing, answered
    200, and left the seat reading all four of the owner's plugins — a fix that
    looks like it worked from every angle except the data."""
    client, base, _, _ = proxy
    path = "/backend-api/ps/plugins/installed"

    owner = await client.get(f"{base}{path}")
    theirs = await client.get(f"{base}{path}", headers=as_seat("seat-1"))

    assert len(owner.json()["plugins"]) == 2
    assert theirs.json()["plugins"] == []


async def test_a_nested_collection_is_emptied_where_it_actually_lives(proxy):
    """The attachment sources are not a list at the top of the body.

    Measured upstream: `apps/sources_dropdown` answers
    `{"entities":{"access_sources":{…}}, "modes":{…}}`. The rule named `items`,
    which is nowhere in that body, so it could not empty anything and refused —
    23 calls out of 23 measured, on every page load, while upstream answered 200.
    That refusal is an error surface on a page whose composer is otherwise fine,
    which is the thing this table's own note warns about.

    The key is therefore a **path**, pointing at the leaf rather than at its
    container: everything else in the document stays byte-for-byte what the caller
    expects to read, and only the account's own sources go.
    """
    client, base, _, _ = proxy
    path = "/backend-api/apps/sources_dropdown"

    owner = await client.get(f"{base}{path}")
    theirs = await client.get(f"{base}{path}", headers=as_seat("seat-1"))

    assert owner.json()["entities"]["access_sources"], "号主应当看得到自己的"
    assert theirs.status_code == 200, "这里拒了，就等于每次加载给页面一个错误面"
    assert theirs.json()["entities"]["access_sources"] == {}
    # The field the composer reads is still where the caller looks for it: the
    # shape survives, the account's content does not.
    assert theirs.json()["modes"] == owner.json()["modes"]


async def test_the_connectors_list_empties_on_the_name_it_actually_uses(plus_proxy):
    """Measured: `aip/connectors/links/list_accessible` holds its list under
    `links`. Naming `items` here emptied nothing and refused instead — the third
    time a guessed field name has done that in this table, which is why the keys
    in it are now written down next to the measurement that produced them.

    On the Plus plan, because this one is a POST: the wall refuses writes on the
    free plan by design, and a passenger on a plus car reaches it. Measured on
    the deployed host: 38 calls, 38 refusals, all of them from the seat layer
    rather than the wall — so the wall was letting them through all along.
    """
    client, base, _, _ = plus_proxy
    path = "/backend-api/aip/connectors/links/list_accessible"

    owner = await client.post(f"{base}{path}", json={"principals": []})
    theirs = await client.post(f"{base}{path}", json={"principals": []},
                               headers=as_seat("seat-1"))

    assert len(owner.json()["links"]) == 1, "号主应当看得到自己的连接"
    assert theirs.status_code == 200, "这里拒了，就等于页面每次加载多一个错误面"
    assert theirs.json()["links"] == []


async def test_the_gizmos_bootstrap_list_empties_where_it_lives(plus_proxy):
    """Found in the deployed host's refusal log, and that is the only reason it is
    written down: a refusal is silent on the page — it reads as "the interface
    does not have this".

    Measured: `gizmos/bootstrap` answers `{"gizmos":…}` and the rule named `items`,
    a field that body does not have."""
    client, base, _, _ = plus_proxy

    owner = await client.get(f"{base}/backend-api/gizmos/bootstrap")
    theirs = await client.get(f"{base}/backend-api/gizmos/bootstrap",
                              headers=as_seat("seat-1"))
    assert len(owner.json()["gizmos"]) == 1, "号主应当看得到自己的"
    assert theirs.status_code == 200, "这里拒了，就等于每次加载给页面一个错误面"
    assert theirs.json()["gizmos"] == []


async def test_a_capability_answer_is_passed_through_not_emptied(plus_proxy):
    """`apps/availability` answers "are *these* apps available" — the caller names
    them (`app_ids` in the request, measured) and `apps` comes back about those
    ids. It is not a collection of the account's, so there is nothing to empty;
    the same reading as `eligibility`.

    This one was **A/B tested rather than reasoned**: emptying `apps` for a seat
    stopped the client from uploading at all — the whole walk had no
    `POST /backend-api/files` in it, the picture stayed in the browser, and the
    model answered "未见图片". Passing the answer through brought the upload back.
    A rule that looks like isolation can be a feature turned off.
    """
    client, base, _, _ = plus_proxy
    path = "/backend-api/apps/availability"

    owner = await client.post(f"{base}{path}", json={"app_ids": []})
    theirs = await client.post(f"{base}{path}", json={"app_ids": []},
                               headers=as_seat("seat-1"))

    assert len(owner.json()["apps"]) == 1, "这份夹具里假上游答了一个应用"
    assert theirs.status_code == 200, "这里拒了，客户端就不上传了（见上）"
    assert theirs.json() == owner.json(), "这条不是号主的集合，不应当被动"


async def test_a_body_that_carries_no_collection_is_not_refused(proxy):
    """`aip/first-party/eligibility` is capability flags — `health`, `finances`
    and two objects with the same names. There is no collection belonging to the
    account in it at all, so there is nothing to empty and nothing to hide.

    Refusing it (the coarse `aip/` rule did, because it looked for an `items`
    field that does not exist) put an error on the page on every load and hid
    nothing. The entry that remains is `mode="keep"`: it exists to shadow that
    coarse rule, and the body arrives unmodified.
    """
    client, base, _, _ = proxy
    path = "/backend-api/aip/first-party/eligibility"

    owner = await client.get(f"{base}{path}")
    theirs = await client.get(f"{base}{path}", headers=as_seat("seat-1"))

    assert owner.json()["finances"] is True
    assert theirs.status_code == 200, "这里拒了 = 页面每次加载多一个错误面"
    assert theirs.json() == owner.json(), "这个 body 里没有账号的集合，不应当被动"


async def test_upload_url_is_moved_onto_our_origin(proxy):
    """**附件的字节要发得出去。** 实测（2026-10-16）：握手回的 `upload_url` 指向上游
    自己的 blob 主机（`sdmntpr<region>.oaiusercontent.com`），而那条 URL 是跨源的、
    CORS 只放 `chatgpt.com`——浏览器 PUT 不出去，上游那一轮回「Something went
    wrong」。所以镜像把它搬到自己域上，路径与 query（签名）**一个字节不动**。
    """
    client, base, _, _ = proxy
    response = await client.post(f"{base}/backend-api/files", json={"file_name": "x.png"},
                                 headers=as_seat("seat-1"))
    assert response.status_code == 200
    url = response.json()["upload_url"]

    assert url.startswith(f"{base}/__upload/sdmntprcentralus.oaiusercontent.com/"), url
    assert url.endswith("/files/000000/raw?sv=2025-01-05&sig=abc123"), url


async def test_the_upload_carrier_refuses_a_host_that_is_not_a_blob(proxy):
    """路径里带着主机名，**没有这道检查就是一个开代理**：谁都能借我们的域做跳板。
    只允许 blob 主机的后缀，而且不接受端口与用户信息。"""
    client, base, _, upstream = proxy
    before = len(upstream.seen)
    # 第一个要**比后缀还长**：守卫里还有一条长度下限，短名字会被它顺手挡住，
    # 于是「后缀那一条」根本没被压到——实测过一次，那条变异因此看起来没被抓。
    for bad in ("not-a-blob-host.example.com.evil.example.com",
                "sdmntprcentralus.oaiusercontent.com:8080",
                "a@oaiusercontent.com", "__upload/"):
        response = await client.put(f"{base}/__upload/{bad}/files/x", data=b"hi",
                                    headers=as_seat("seat-1"))
        assert response.status_code in (400, 403), (bad, response.status_code)
    assert len(upstream.seen) == before, "被拒的请求不该到上游"


async def test_the_blob_path_is_a_write_the_wall_allows(proxy):
    """PUT 属于 writes 那一栏（「读得宽、写得窄」），所以它必须明写在表里，
    不然浏览器搬过来的那笔 PUT 会被墙挡下。"""
    from mirror import policy
    assert policy.FREE.match("__upload/blob.oaiusercontent.com/files/x", "PUT") == "上传落盘"
    # 别的路径照旧不放（这一条是「别为了这一笔把墙开大」的守卫）
    assert policy.FREE.match("__uploadx/blob.oaiusercontent.com/files/x", "PUT") is None


async def test_a_file_that_is_yours_opens_and_somebody_elses_does_not(proxy):
    """实测（2026-10-16）：上传成功之后页面去取 `files/<id>/simple` 被拒——Free 与
    Plus 都拒——于是刚传上去的文件在界面上读不回来。文件是内容，所以按席位判归属，
    而同一个前缀下的 `download/`（第一个片段不是 id）不能被当成别人的文件拒掉。
    """
    client, base, _, _ = proxy
    # 先握手：上传那一刻 `file_id` 被认领给发起它的席位——读回要按这个归属判。
    await client.post(f"{base}/backend-api/files", json={"file_name": "x"},
                      headers=as_seat("seat-1"))
    mine = await client.get(f"{base}/backend-api/files/file_1/simple",
                            headers=as_seat("seat-1"))
    theirs = await client.get(f"{base}/backend-api/files/file_1/simple",
                              headers=as_seat("seat-2"))
    literal = await client.get(f"{base}/backend-api/files/download/file_1",
                               headers=as_seat("seat-2"))
    library = await client.get(f"{base}/backend-api/files/library/recents?limit=25",
                               headers=as_seat("seat-2"))
    assert mine.status_code != 403
    assert theirs.status_code == 403, "别人的文件被读到了"
    assert literal.status_code == 403, "下载别人的文件必须在出网前拒绝"
    # The library is a list now: unclaimed items are the owner's, so a
    # passenger gets an empty list rather than an error surface on every load.
    assert library.status_code == 200, "库列表被拒 = 每次加载一个错误面"
    assert library.json()["items"] == [], "账号级的库被席位读到了"


async def test_a_seat_scoped_answer_is_never_cacheable(proxy):
    """The URL is the same for every seat — the identity is a cookie, not a path —
    so any stored copy can be handed to the wrong passenger.

    Measured: after entering a seat, the sidebar showed the owner's conversations
    from the browser's cache of an earlier request to the same URL, and stayed
    that way. `localStorage` had already been cleared and was empty; the HTTP
    cache was the remaining one, and only `no-store` closes it.
    """
    client, base, _, _ = proxy
    for path in ("/backend-api/conversations", "/backend-api/my/recent/image_gen"):
        for headers in ({}, as_seat("seat-1")):
            response = await client.get(f"{base}{path}", headers=headers)
            assert response.headers.get("cache-control") == "no-store", (path, headers)


async def test_a_subscription_is_readable_and_the_billing_is_not(proxy):
    """Refusing this read did not hide anything — the entries that show it are
    closed in the interface — it put an error on the page. Measured: the app
    answers that refusal with "未能加载订阅：<the mirror's own refusal text>" and a
    line about contacting support, on every refresh.

    The record itself is the owner's renewal dates, currency and discounts, so a
    passenger gets what an interface needs to draw a plan badge and nothing else.
    """
    client, base, _, _ = proxy
    path = "/backend-api/subscriptions?account_id=abc"

    owner = await client.get(f"{base}{path}")
    theirs = await client.get(f"{base}{path}", headers=as_seat("seat-1"))

    assert owner.json()["entitlement"]["renews_at"], "号主应当看得到自己的账单"
    got = theirs.json()["entitlement"]
    assert got["subscription_plan"] == "plus", "界面需要的字段得留着"
    for money in ("renews_at", "expires_at", "billing_currency", "discount",
                  "applied_discounts", "subscription_id"):
        assert money not in got, money


# Review 4 request matrix. "observed" comes from the review's SPA/path evidence;
# "defensive" is a supported combination, not a claim about observed SPA usage.
REVIEW4_CONVERSATION = "6ad438a3-44a0-83ea-8c7d-504ef23289ea"
REVIEW4_FILE = "file_review4"
REVIEW4_RESERVATION = "reservation_review4"
REVIEW4_ITEMS = [
    pytest.param("GET", f"conversations/{REVIEW4_CONVERSATION}", REVIEW4_CONVERSATION, id="observed-plural"),
    pytest.param("GET", f"conversations/id/{REVIEW4_CONVERSATION}", REVIEW4_CONVERSATION, id="defensive-plural-id"),
    pytest.param("GET", f"conversations/{REVIEW4_CONVERSATION}/textdocs", REVIEW4_CONVERSATION, id="defensive-plural-textdocs"),
    pytest.param("GET", f"conversation/{REVIEW4_CONVERSATION}", REVIEW4_CONVERSATION, id="observed-conversation-get"),
    pytest.param("PATCH", f"conversation/{REVIEW4_CONVERSATION}", REVIEW4_CONVERSATION, id="observed-conversation-patch"),
    pytest.param("GET", f"conversation/{REVIEW4_CONVERSATION}/textdocs", REVIEW4_CONVERSATION, id="observed-textdocs"),
    pytest.param("DELETE", f"conversation/id/{REVIEW4_CONVERSATION}", REVIEW4_CONVERSATION, id="observed-delete-id"),
    pytest.param("GET", f"conversation/id/{REVIEW4_CONVERSATION}/textdocs", REVIEW4_CONVERSATION, id="defensive-id-textdocs"),
    pytest.param("GET", f"files/{REVIEW4_FILE}/simple", REVIEW4_FILE, id="observed-file-simple"),
    pytest.param("GET", f"files/download/{REVIEW4_FILE}", REVIEW4_FILE, id="observed-file-download"),
    pytest.param("POST", f"files/upload_reservations/{REVIEW4_RESERVATION}/claim_and_finish", REVIEW4_RESERVATION, id="observed-reservation-finish"),
    pytest.param("POST", f"files/upload_reservations/{REVIEW4_RESERVATION}/complete", REVIEW4_RESERVATION, id="defensive-reservation-complete"),
    pytest.param("GET", f"files/download/id/{REVIEW4_FILE}", REVIEW4_FILE, id="defensive-download-id"),
    # Work's content families, each an item rule keyed by the id in the path.
    pytest.param("GET", "gizmos/g-review4", "g-review4", id="work-project-detail"),
    pytest.param("DELETE", "gizmos/g-review4", "g-review4", id="work-project-delete"),
    pytest.param("GET", "automations/a-review4", "a-review4", id="work-automation-detail"),
    pytest.param("GET", "files/library/files/libfile_review4/download_redirect",
                 "libfile_review4", id="work-library-file"),
    pytest.param("GET", "files/library/mounted/capabilities", "mounted",
                 id="work-library-mounted"),
]
REVIEW4_LITERALS = [
    pytest.param("GET", "conversation/init", "conversation_id", REVIEW4_CONVERSATION, id="observed-init-get"),
    pytest.param("POST", "conversation/init", "conversation_id", REVIEW4_CONVERSATION, id="observed-init-post"),
    pytest.param("POST", "conversation/experimental/generate_entity_autocompletions", "conversation_id", REVIEW4_CONVERSATION, id="observed-experimental"),
    pytest.param("POST", "conversation/implicit_message_feedback", "conversation_id", REVIEW4_CONVERSATION, id="observed-feedback"),
    pytest.param("POST", "files/upload_reservations", "reservation_id", REVIEW4_RESERVATION, id="observed-reservations"),
    pytest.param("POST", "files/process_upload_stream", "file_id", REVIEW4_FILE, id="observed-process-upload"),
    # A missing target may be forwarded, but this is NOT a successful DELETE.
    pytest.param("GET", "conversation/id", "conversation_id", REVIEW4_CONVERSATION, id="defensive-missing-id"),
]


@pytest_asyncio.fixture(params=["free", "plus", "pro"])
async def review4_asgi(request, tmp_path, monkeypatch):
    """Real application and Gate methods; replace only upstream HTTP transport."""
    from collections import Counter
    from types import SimpleNamespace
    from urllib.parse import urlsplit

    import httpx
    from curl_cffi.requests import AsyncSession
    from mirror.accounts import Account, StaticAccounts
    from mirror.app import SEND_PATH
    from mirror.upstream import Gate

    template = Settings(upstream_origin="http://127.0.0.1:1", proxy=None, cookies={},
                        user_agent="review4", originator="", state_dir=str(tmp_path))
    pool = Pool(template, StaticAccounts([Account(ACCOUNT, plan=request.param)]))
    book = pool.ledger(ACCOUNT)
    book.bind("seat-1", "b-1")
    book.bind("seat-2", "b-2")
    calls = Counter()
    upstream_calls = []

    def counted(name):
        real = getattr(Gate, name)

        async def invoke(self, *args, **kwargs):
            calls[name] += 1
            return await real(self, *args, **kwargs)
        return invoke

    for name in ("open", "prime", "access_token"):
        monkeypatch.setattr(Gate, name, counted(name))

    class Reply(httpx.Response):
        async def aiter_content(self):
            async for chunk in self.aiter_bytes():
                yield chunk

        async def acontent(self):
            return self.content

    allowed = {(row.values[0], "/backend-api/" + row.values[1])
               for row in REVIEW4_ITEMS + REVIEW4_LITERALS}

    async def upstream(self, method, url, **kwargs):
        path = urlsplit(url).path
        upstream_calls.append((method, path))
        if path == "/api/auth/session":
            return Reply(200, json={"accessToken": "synthetic-upstream"})
        if (method, path) == ("POST", "/" + SEND_PATH):
            return Reply(200, headers={"content-type": "text/event-stream"}, text=
                         'data: {"conversation_id":"' + REVIEW4_CONVERSATION +
                         '","message":{"author":{"role":"assistant"},"content":{"parts":["ok"]}}}\n\n'
                         'data: [DONE]\n\n')
        if (method, path) == ("POST", "/backend-api/files"):
            return Reply(200, json={"file_id": REVIEW4_FILE,
                                   "reservation_id": REVIEW4_RESERVATION,
                                   "upload_reservation_id": REVIEW4_RESERVATION,
                                   "upload_url": "https://blob.oaiusercontent.com/upload/review4?sig=synthetic"})
        if path in ("/backend-api/files/library/recents",
                    "/backend-api/files/library/nodes"):
            return Reply(200, json={"items": [{"file_id": REVIEW4_FILE,
                                               "id": "libfile_review4"}],
                                   "total": 1})
        assert (method, path) in allowed, "unexpected upstream route"
        return Reply(200, json={"marker": "review4-upstream", "method": method,
                               "path": path, "limits_progress": []})

    monkeypatch.setattr(AsyncSession, "request", upstream)

    def headers(seat="seat-1", binding="b-1"):
        value, _ = seats.issue_pass(seats.pass_key(""), ACCOUNT, seat, 9999999999, binding_id=binding)
        return {"Cookie": seats.COOKIE + "=" + value}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=create_app(pool)),
                                base_url="http://mirror.test") as client:
        try:
            yield SimpleNamespace(pool=pool, book=book, client=client, headers=headers,
                                  calls=calls, upstream=upstream_calls)
        finally:
            await pool.aclose()


def review4_claim(harness, resource, ownership):
    """Old-binding means the current buyer asks for the previous binding's content."""
    if ownership == "foreign":
        assert harness.book.scoped("seat-2", "b-2").claim(resource, "seat-2")
    elif ownership != "unclaimed":
        assert harness.book.scoped("seat-1", "b-1").claim(resource, "seat-1")
    if ownership == "old-binding":
        harness.book.bind("seat-1", "b-3")
        return harness.headers(binding="b-3")
    return harness.headers()


def review4_assert_response(harness, response, method, path, allowed):
    if allowed:
        assert response.status_code == 200
        assert response.json()["marker"] == "review4-upstream"
        assert response.json()["method"] == method
        assert response.json()["path"] == "/backend-api/" + path
        assert harness.calls["prime"] == 1
        assert harness.calls["open"] == 1
        assert harness.calls["access_token"] >= 1
        assert (method, "/backend-api/" + path) in harness.upstream
    else:
        assert response.status_code == 403
        assert response.headers["x-chatshare-denied"] == "1"
        assert harness.calls == {}, "refusal must precede open/prime/token"
        assert harness.upstream == []
        assert harness.pool._workers == {}, "refusal must precede even a cold Worker"


@pytest.mark.parametrize("method,path,resource", REVIEW4_ITEMS)
@pytest.mark.parametrize("ownership", ["mine", "foreign", "unclaimed", "old-binding"])
async def test_review4_item_request_matrix(review4_asgi, method, path, resource, ownership):
    h = review4_asgi
    headers = review4_claim(h, resource, ownership)
    response = await h.client.request(method, "/backend-api/" + path, headers=headers)
    review4_assert_response(h, response, method, path, ownership == "mine")


@pytest.mark.parametrize("method,path,field,resource", REVIEW4_LITERALS)
@pytest.mark.parametrize("location", ["body", "query"])
@pytest.mark.parametrize("ownership", ["mine", "foreign", "unclaimed", "old-binding"])
async def test_review4_literal_resource_matrix(review4_asgi, method, path, field, resource, location, ownership):
    h = review4_asgi
    headers = review4_claim(h, resource, ownership)
    kwargs = {"json" if location == "body" else "params": {field: resource}}
    response = await h.client.request(method, "/backend-api/" + path, headers=headers, **kwargs)
    review4_assert_response(h, response, method, path, ownership == "mine")


@pytest.mark.parametrize("method,path,field,resource", REVIEW4_LITERALS)
async def test_review4_literal_without_resource_is_usable(review4_asgi, method, path, field, resource):
    h = review4_asgi
    response = await h.client.request(method, "/backend-api/" + path, headers=h.headers())
    review4_assert_response(h, response, method, path, True)


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_review4_account_library_is_filtered_per_item(review4_asgi, method):
    """The library is no longer a whole-account refusal (or a whole-account
    pass): every item is attributed by its `file_id`, and unclaimed items stay
    with the owner seat. A POST is still a write and stays refused by the wall.
    """
    h = review4_asgi
    response = await h.client.request(method, "/backend-api/files/library/recents",
                                      headers=h.headers())
    if method == "POST":
        review4_assert_response(h, response, method, "files/library/recents", False)
        return
    assert response.status_code == 200
    assert response.json()["items"] == [], "未认领的库文件对乘客不可见"
    assert h.book.scoped("seat-1", "b-1").claim(REVIEW4_FILE, "seat-1")
    mine = await h.client.get("/backend-api/files/library/recents", headers=h.headers())
    assert [row["file_id"] for row in mine.json()["items"]] == [REVIEW4_FILE]
    theirs = await h.client.get("/backend-api/files/library/recents",
                                headers=h.headers("seat-2", "b-2"))
    assert theirs.json()["items"] == [], "另一个席位看到了别人的库文件"


async def test_review4_upload_claim_survives_restart_and_authorizes_only_creator(review4_asgi):
    from mirror.app import SEND_PATH

    h = review4_asgi
    sent = await h.client.post("/" + SEND_PATH, json={"messages": []}, headers=h.headers())
    assert sent.status_code == 200 and "[DONE]" in sent.text
    upload = await h.client.post("/backend-api/files", json={"file_name": "fixture.txt"}, headers=h.headers())
    assert upload.status_code == 200
    assert upload.json()["file_id"] == REVIEW4_FILE
    assert upload.json()["reservation_id"] == REVIEW4_RESERVATION
    assert upload.json()["upload_url"].startswith("http://mirror.test/__upload/")
    await h.pool.aclose()
    # Read the real persisted claims into a cold Pool/ledger; no in-memory claims.
    h.pool._ledgers.clear()
    book = h.pool.ledger(ACCOUNT).scoped("seat-1", "b-1")
    for resource in (REVIEW4_CONVERSATION, REVIEW4_FILE, REVIEW4_RESERVATION):
        assert book.owns(resource, "seat-1")
    # Every item rule in the matrix names its content id in the path; the
    # creator must own it or the row is refused for the wrong reason.
    for row in REVIEW4_ITEMS:
        book.claim(row.values[2], "seat-1")
    for row in REVIEW4_ITEMS:
        method, path, _ = row.values
        await h.pool.aclose()
        h.calls.clear()
        h.upstream.clear()
        foreign = await h.client.request(method, "/backend-api/" + path,
                                         headers=h.headers("seat-2", "b-2"))
        review4_assert_response(h, foreign, method, path, False)
        mine = await h.client.request(method, "/backend-api/" + path, headers=h.headers())
        review4_assert_response(h, mine, method, path, True)


def test_review4_request_matrix_covers_every_item_rule():
    covered = {policy.seat_rule("backend-api/" + row.values[1]).match for row in REVIEW4_ITEMS}
    assert covered == {rule.match for rule in policy.SEAT_RULES if rule.mode == "item"}
