"""The whitelist, written as "what would let somebody through".

The failure mode of a whitelist is silent: a pattern one character too wide
admits a whole account-level surface and nothing anywhere complains. So the
interesting cases here are the refusals, the exact-versus-prefix distinction, and
the read/write split — a path that is readable and not writable is the shape most
of this policy is built from.
"""
from __future__ import annotations

import json

from mirror import policy

FREE = policy.FREE


def test_every_pattern_is_a_string_inside_a_tuple() -> None:
    """The failure this exists for: `("backend-api/my/recent/")` is a string, not a
    one-element tuple, so iterating it yields its *characters* — every one of which
    matches nothing. Measured: that is how the image listing stayed refused while
    the entry sat in the table looking correct, and how "无法加载图像" reached a
    passenger from a whitelist that claimed to allow it.

    The only reliable signal is the type: `("c")` and `("c",)` have the same value,
    so a length check would flag the legitimate single-letter page routes instead.
    """
    for table in (FREE.reads, FREE.writes):
        assert table, "白名单表不能是空的"
        for feature, patterns in table.items():
            assert isinstance(patterns, tuple), (feature, patterns)
            assert patterns, (feature, "空条目等于没写")
            for pattern in patterns:
                assert isinstance(pattern, str), (feature, pattern)
    for item in FREE.closed:
        assert isinstance(item, policy.Closed), item
        assert isinstance(item.css, tuple) and isinstance(item.labels, tuple)
        assert isinstance(item.within, tuple)


def test_image_safety_preview_is_the_only_post_under_a_file_id() -> None:
    """The web client POSTs image previews; nothing else under files/<id> opens.

    Observed on the upstream client 2026-11-15. The per-seat resource guard still
    checks that the seat owns the file id, so this is not a general file write.
    """
    for path in ('backend-api/files/file-abc123/image_safety_preview',
                 'backend-api/files/file_abc123/image_safety_preview'):
        for name, plan in policy.PLANS.items():
            assert plan.match(path, 'POST') == '图片安全预览', name
            assert plan.match(path, 'PUT') is None, name
            assert plan.match(path, 'DELETE') is None, name
    for name, plan in policy.PLANS.items():
        assert plan.match('backend-api/files/file-abc123/other', 'POST') is None, name


def test_default_is_deny() -> None:
    """Every path below is a real endpoint a real page can reach; none of them
    belongs to a passenger, by any method.

    `subscriptions` is not here any more, and that is a decision rather than a
    loosening: refusing the read put this mirror's own refusal text on the page
    as a failed-subscription error, so it is allowed and trimmed instead — see
    the seat table. The money still never reaches a passenger.
    """
    for path in (
        "backend-api/share/v2/create",
        "backend-api/memories",
        "backend-api/accounts/delete",
        "api/auth/signout",
        "backend-api/checkout_pricing",
    ):
        for method in ("GET", "POST", "PATCH", "DELETE"):
            assert FREE.match(path, method) is None, (path, method)

    # `backend-api/files/library/…` is **not** a default-deny path any more: the
    # mounted-files capability Work needs is account-level, and it is scoped to
    # the owning seat by `authorize_resources` (the `library` content id), not by
    # the wall. See `test_the_library_is_scoped_to_the_owning_seat`.


def test_exact_patterns_do_not_admit_their_siblings() -> None:
    """`backend-api/me` is allowed and `backend-api/memories` shares its first
    seventeen characters. As a prefix, the first would have handed over the
    second — and the second is the one feature that defeats session isolation."""
    assert FREE.match("backend-api/me", "GET") == "引导与账号状态"
    assert FREE.match("backend-api/memories", "GET") is None
    assert FREE.match("backend-api/files", "POST") == "附件上传"
    # `files/library/…` is now a separate account-level read (the mounted-files
    # capability Work needs). It is allowed by the wall **and** filtered per
    # item by the seat layer — the content id is not the literal `library` any
    # more, because the library is a collection of individually attributed files.
    library = "backend-api/files/library/nodes"
    assert FREE.match(library, "GET") == "Work 账号级读取"
    assert policy.seat_rule(library).mode == "items"
    assert "file_id" in policy.seat_rule(library).item_keys


def test_a_readable_path_is_not_writable() -> None:
    """The shape most of this policy is built from, and the first live walk is why
    it exists: refusing the read of `settings/user` did not hide a feature, it put
    "couldn't be loaded / Retry" in the middle of the page. Reading the account's
    settings renders the page; writing them is the owner's account.

    `backend-api/projects` is the exception: Work creates projects through it,
    and the creation response is where the project id is claimed. The write is
    exact (not a prefix), and the seat layer still refuses another seat's id.
    """
    for path in ("backend-api/settings/user", "backend-api/prompt_library/"):
        assert FREE.match(path, "GET") is not None, path
        assert FREE.match(path, "HEAD") is not None, path
        for method in ("POST", "PATCH", "PUT", "DELETE"):
            assert FREE.match(path, method) is None, (path, method)
    assert FREE.match("backend-api/projects", "POST") is not None
    assert FREE.match("backend-api/projects/other", "POST") is None


def test_the_page_gets_what_it_needs_to_render() -> None:
    for path in (
        "",
        "favicon.ico",
        "cdn/assets/entry.client-jy8pvhvv.js",
        # 未登录/软限流时上游给的是另一套前端；缺了这两族资源，页面只剩裸 HTML。
        "unauth-mweb/assets/stylex-initial-modern-1Fblv3zM.css",
        "unauth-mweb/scripts/declarative-partial-updates-cc0dc41806f1.js",
        "api/auth/session",
        "backend-api/user_granular_consent",
        "backend-api/accounts/check/v4-2023-04-27",
        "backend-api/me",
        # The ones the first walk proved were needed: without them the sidebar
        # shows "Projects couldn't be loaded" and a Lockdown-mode error.
        "backend-api/pins",
        "backend-api/system_hints",
        "backend-api/settings/is_adult",
        "backend-api/user_system_messages",
        "backend-api/profiles/me",
        # And the ones the second walk caught: a conversation is *opened* through
        # the plural path with an id, which the singular family does not cover.
        "backend-api/conversations/6acba288-8f64-83ea-8efc-9ccedade6c85",
        "backend-api/estuary/content",
        # A page route, not an API: this is what a reload or a shared link lands
        # on, and it is the same shell `/` already serves.
        "c/6acba288-8f64-83ea-8efc-9ccedade6c85",
        # The client's interface strings, which is where the SPA's own text comes
        # from — the shell being translated is only half of it.
        "backend-api/client/strings",
        "backend-api/user_segments/codex_surface_usage",
        # The five the deployed host turned up: they are reads, and one of them
        # being refused took the whole images route down with it.
        "backend-api/tasks",
        "backend-api/user_surveys/active",
        "backend-api/checkout_pricing_config/configs/US",
        "backend-api/accounts/backfill_workspace_owner_domains",
        "backend-api/calpico/chatgpt/rooms/summary",
        # The sentinel SDK, which lives in the root namespace rather than under
        # `backend-api/` — a different thing from the handshake of the same name.
        "sentinel/20260810913b/sdk.js",
    ):
        assert FREE.match(path, "GET") is not None, path


def test_a_page_route_is_allowed_with_and_without_its_slash() -> None:
    """Measured: the sidebar's own link is `/images`, and `images/` as a prefix
    pattern misses it — a page that opens fine by client-side routing answered with
    this mirror's own refusal the moment it was reloaded."""
    for route in ("images", "library", "projects", "settings", "search", "codex", "c", "g"):
        assert FREE.match(route, "GET") is not None, route
        assert FREE.match(route + "/", "GET") is not None, route
        assert FREE.match(route + "/anything", "GET") is not None, route


def test_sending_a_message_works_end_to_end() -> None:
    """A whitelist that admits the page but not the send path is a page that
    renders and then does nothing."""
    assert FREE.match("backend-api/f/conversation", "POST") == "发消息（流式）"
    assert FREE.match("backend-api/f/conversation/prepare", "POST") is not None
    assert FREE.match("backend-api/sentinel/chat-requirements/prepare", "POST") is not None
    assert FREE.match("backend-api/sentinel/ping", "POST") is not None
    assert FREE.match("backend-api/conversation/abc/stream_status", "GET") is not None


def test_the_open_features_are_reachable() -> None:
    assert FREE.match("backend-api/images/init", "POST") == "生图"
    # 生图流程的**第一步**是问延时估计，而它不在 `images/` 这个前缀下——所以
    # 长期以来「生图」这一组只覆盖了目录和 bootstrap。实测 2026-10-16：这一条
    # 被拒的那一轮，没有回复也没有图。
    assert FREE.match("backend-api/image-gen/latency-estimate", "GET") == "生图"
    assert FREE.match("backend-api/files", "POST") == "附件上传"
    assert FREE.match("backend-api/files/download/abc", "GET") is not None
    assert FREE.match("backend-api/ecosystem/widget", "GET") is not None
    assert FREE.match("backend-api/ps/plugins/canonical-app/connector_x", "GET") is not None
    assert FREE.match("backend-api/models", "GET") is not None


def test_conversation_changes_are_allowed_but_only_there() -> None:
    """Rename, pin, archive, delete — on a conversation, which is a passenger's own
    object once V3-3 keeps them apart. The same methods on an account-level path
    are refused, which is what `test_a_readable_path_is_not_writable` pins down."""
    assert FREE.match("backend-api/conversation/abc", "PATCH") is not None
    assert FREE.match("backend-api/conversation/abc", "DELETE") is not None
    assert FREE.match("backend-api/conversation/abc", "GET") is not None


def test_sharing_is_the_only_closed_entry_in_the_options_menu() -> None:
    """Asked for directly: "除了分享不要开放，别的都可以开放一下".

    The wall already allows the four (see the test above). What this pins is the
    interface half, which is where they were being lost: a closed label beside
    them was enough to kill all four, so the list must name 分享 and nothing else
    from that menu.

    Sharing is the exception because its effect leaves the mirror — a public link
    to this account's content on upstream's domain, which we cannot revoke. The
    wall is what holds it (403 on both share paths, measured); the label is so a
    passenger sees it closed rather than clicking into an error.
    """
    closed_labels = {label for item in FREE.closed for label in item.labels}
    for theirs in ("重命名", "置顶聊天", "归档", "删除"):
        assert theirs not in closed_labels, f"{theirs} 是乘客自己的会话操作，不该关"
    assert "分享" in closed_labels
    assert FREE.match("backend-api/share/create", "POST") is None
    assert FREE.match("backend-api/share/v2/create", "POST") is None


def test_an_unknown_plan_falls_back_to_the_most_restrictive_row() -> None:
    """A plan nobody has measured gets the free row, which is the safe direction
    to be wrong in: it shows up in the denial log instead of quietly opening
    something.

    Pro used to be the example here. It is not any more — it has a row, because
    an account in the pool can be Pro and a missing row would have taken deep
    research away from it silently. So the example is now a plan name that no
    upstream tier maps to."""
    assert policy.for_plan("plus") is not FREE
    assert policy.for_plan("pro") is not FREE
    assert policy.for_plan("team") is FREE
    assert policy.for_plan("") is FREE
    assert policy.for_plan("") is FREE
    assert policy.for_plan("free") is FREE


def test_the_client_still_looks_like_the_client_it_claims_to_be() -> None:
    """Outbound telemetry is a write, and refusing it saves nothing while making
    our traffic unlike the client it claims to be. The Cloudflare path matters
    most: if upstream ever answers with a challenge, that is the road the cookie
    which clears it arrives on."""
    for path in ("ces/v1/rgstr", "ces/statsc/flush",
                 "cdn-cgi/challenge-platform/h/g/jsd/oneshot/abc",
                 "backend-api/beacons/home", "backend-api/bazaar/obi/sync-token"):
        assert FREE.match(path, "POST") is not None, path


def test_it_is_a_table_so_a_plan_is_a_row() -> None:
    """Not a style preference: the courtesy layer reads the same object, so a new
    plan cannot end up with a whitelist and a menu that disagree."""
    assert policy.PLANS["free"] is FREE
    assert FREE.tools, "工具白名单不能是空的，否则过滤等于全关"


CATALOGUE = json.dumps({"models": [
    {"slug": "auto", "enabled_tools": ["tools", "search", "app_pairing", "canvas"]},
    {"slug": "research", "enabled_tools": ["tools"]},
], "title": "ChatGPT"})

CONFIG = json.dumps({"slug": "auto", "enabled_tools": ["tools", "app_pairing"]})


def test_tools_outside_the_whitelist_are_dropped() -> None:
    out = json.loads(policy.drop_tools(CATALOGUE, FREE.tools))
    assert out["models"][0]["enabled_tools"] == ["tools", "search", "canvas"]
    assert out["models"][1]["enabled_tools"] == ["tools"]
    assert out["title"] == "ChatGPT", "只动工具列表，别动别的字段"


def test_the_single_model_config_shape_is_covered_too() -> None:
    """The frontend reads this shape as well (`/models/config?slug=…`). A filter
    that only understood the catalogue would leave this door open."""
    out = json.loads(policy.drop_tools(CONFIG, FREE.tools))
    assert out["enabled_tools"] == ["tools"]


def test_a_tool_nobody_has_heard_of_is_dropped_not_kept() -> None:
    """The point of a whitelist: a tool upstream ships tomorrow is not offered
    until somebody decides about it — which is the opposite of how a blacklist
    would behave."""
    out = json.loads(policy.drop_tools(json.dumps({"enabled_tools": ["tools", "brand_new"]}),
                                      FREE.tools))
    assert out["enabled_tools"] == ["tools"]


def test_a_body_we_cannot_parse_is_left_exactly_as_it_was() -> None:
    """Rewriting by hand what we failed to parse is how a page breaks somewhere
    that has nothing to do with this feature."""
    broken = '{"models": ['
    assert policy.drop_tools(broken, FREE.tools) == broken


def test_the_routers_own_data_requests_are_page_routes_too() -> None:
    """Measured: clicking 图像 in the sidebar asks for

        images.data?_routes=routes%2F%28%24lang%29.images._index

    which is the route module's loader data rather than the shell. Only the two
    spellings of the path were in the table, so this mirror answered 403 and the
    route rendered "Content failed to load" — the same symptom as a broken
    backend, from a path nobody had thought to look at.

    The fix for that opened the loader of *every* page route, including the ones
    this plan deliberately does not offer. It is narrowed to the offered ones
    here, so the widening cannot come back quietly.
    """
    # `images` is the one measured to be needed. `search.data` was tried and
    # upstream answers 404 for it, so the client never asks.
    assert FREE.match("images.data", "GET") is not None
    assert FREE.match("search.data", "GET") is None
    for route in ("library", "projects", "settings", "codex", "share"):
        assert FREE.match(route + ".data", "GET") is None, route

    # A conversation's loader is reached through the prefix, not a `.data` entry.
    assert FREE.match("c/6acba288-8f64-83ea-8efc-9ccedade6c85.data", "GET") is not None


def test_plus_is_free_plus_what_the_denial_log_asked_for() -> None:
    """The two plans are not the same page, and the difference is not guessable —
    it came out of this mirror's own denial log on a real Plus page load.

    Written as a derivation rather than a copy, because a copy is a second place
    for the same list to drift, and both rows have to stay right.
    """
    plus = policy.for_plan("plus")
    assert plus.plan == "plus"
    assert plus is not policy.FREE

    # Everything Free allows, Plus allows.
    for path in ("backend-api/me", "backend-api/conversations", "backend-api/images/init",
                 "backend-api/files/library/nodes"):
        assert plus.match(path, "GET") == FREE.match(path, "GET"), path
    assert plus.match("backend-api/f/conversation", "POST") is not None
    assert plus.tools == FREE.tools, "工具表两个套餐一致，这是量出来的"

    # And the additions, each of which was a refusal on the first walk.
    for path in ("backend-api/hazelnuts", "backend-api/composer/items",
                 "backend-api/task_suggestions", "backend-api/websites/access"):
        assert plus.match(path, "GET") is not None, path
    assert plus.match("backend-api/aip/connectors/links/list_accessible", "POST") is not None
    assert plus.match("backend-api/onboarding/recommendations", "POST") is not None

    # Still refused, and deliberately: payment instruments and the account's
    # realtime channel are not features a passenger gets on any plan. The
    # subscription *record* is readable now, and trimmed for anybody but the
    # owner — refusing it put our own refusal text on the page as an error.
    for path, method in (("backend-api/payments/payment_methods", "GET"),
                         ("backend-api/billing/credit_grants", "GET")):
        assert plus.match(path, method) is None, (path, method)
    assert plus.match("backend-api/subscriptions", "GET") is not None
    assert policy.seat_rule("backend-api/subscriptions").mode == "trim"
    # The courtesy layer comes along with the derivation.
    assert plus.closed == FREE.closed and plus.scopes == FREE.scopes


def test_an_upload_can_be_finished() -> None:
    """The handshake and the PUT are not the whole upload. After the bytes land,
    the page posts `files/process_upload_stream`; refused, the file shows as
    "上传未成功" and the model never sees it. Measured on the live page."""
    for plan in (policy.FREE, policy.PLUS):
        assert plan.match("backend-api/files/process_upload_stream", "POST") is not None
        # The account-wide library is a separate read now (Work's mounted files),
        # and the seat layer still scopes it to the owning seat: the wall opening
        # it must not become "any passenger reads the account's library".
        assert plan.match("backend-api/files/library/nodes", "GET") == "Work 账号级读取"
        assert plan.match("backend-api/files/process_upload_stream/x", "POST") is None
        # 上传之后客户端问一次「下一步能做什么」；实测它每次都吃 403，而 body 里
        # 没有属于这个号的内容（通用建议）。
        assert plan.match("backend-api/file_upload_action_suggestions", "POST") is not None
        # 预留：少了它，文件在上游那一侧不算存在，引用它的一发回 400。
        assert plan.match("backend-api/files/upload_reservations", "POST") is not None


def test_a_path_the_wall_names_is_not_mistaken_for_content() -> None:
    """墙上**点名**的每一条精确路径，席位层都不该把它当成一个内容 id。

    这是两个层各说一半话留下的缝：墙（`Plan.match`）回答了「这条路这个计划
    能不能走」，席位层（`seat_rule` + `seat_content_id`）回答「回来的东西是
    谁的」。`files/<id>` 那条窄规则按**第一个片段**取内容 id，所以一个名字
    长得像 id 的**步骤**会被当成别人的文件拒掉——而墙上明明写着允许。

    实测（2026-10-16，生产日志）：`upload_reservations` 就是这样被拒的，
    `seat seat-1 refused backend-api/files/upload_reservations`，而同一时刻
    `plan.match(...)` 是允许的。**只断言墙那一半的测试会一直绿**（上面那条
    `test_an_upload_can_be_finished` 当时就是绿的），所以这条检查的是两层
    合起来的结论。

    被跳过的形状都是有意跳过的：`…*` 是通配（它本来就不是一条具体路径）、
    `…/` 是前缀、`__upload/` 是镜像自己造的那一段、没斜杠的是页面路由。
    """
    for name, plan in (("free", policy.FREE), ("plus", policy.PLUS)):
        for table in (plan.reads, plan.writes):
            for feature, patterns in table.items():
                for pattern in patterns:
                    if pattern.endswith("*") or pattern.endswith("/"):
                        continue
                    if pattern.startswith("__") or "/" not in pattern:
                        continue
                    rule = policy.seat_rule(pattern)
                    content_id = policy.seat_content_id(rule, pattern) if rule else None
                    assert content_id is None, (
                        f"{name} 的「{feature}」放行了 {pattern}，"
                        f"而席位层把它当成内容 id {content_id!r} 拒掉了")


def test_an_upload_reservation_can_be_claimed() -> None:
    """预留建出来之后，客户端要**认领**它，而那一步是另一条路径。

    实测（2026-10-16）：只放行创建那一发，客户端就往下走到
    `files/upload_reservations/<file_id>/claim_and_finish`，而它落在精确匹配
    之外——现象是「创建 200、认领 403」，那一发附件没有回复。比只拒创建时更坏，
    所以两条一起钉。
    """
    for plan in (policy.FREE, policy.PLUS):
        assert plan.match("backend-api/files/upload_reservations", "POST") is not None
        assert plan.match(
            "backend-api/files/upload_reservations/file_000000001/claim_and_finish",
            "POST") is not None
        # 前缀只开在 `upload_reservations/` 上。库(`files/library/…`)现在是
        # 单独放行的账号级读，归属由**每一条**的 `file_id`（或产生它的会话）
        # 判给席位；它不再是一条「按内容 id library 判」的 item 规则。
        library = "backend-api/files/library/nodes"
        assert plan.match(library, "GET") == "Work 账号级读取"
        rule = policy.seat_rule(library)
        assert rule.mode == "items"
        assert "file_id" in rule.item_keys
        assert policy.seat_content_id(rule, library) is None


def test_resources_in_跳过客户端本地会话_id(  ):
    """新前端首发带 `local-chatgpt:` 本地 id；它从不发给上游，不是服务器资源。

    2026-10-18 实测：把它当资源去比归属，带图的那一发被本地拒成
    「此内容不属于当前席位」——上传与取字节都成功，只有发送被挡。
    """
    from mirror.policy import resources_in

    class Q:
        def multi_items(self):
            return []

    body = (b'{"conversation_id":"local-chatgpt:abc",'
            b'"messages":[{"content":{"parts":[{"asset_pointer":"file-service://file_abc"}]}}]}')
    got = resources_in("backend-api/f/conversation", Q(), body)
    assert got == {"file_abc"}
    server = b'{"conversation_id":"6ad49266-20cc-83e9-86f2-cdbaa33efcd9"}'
    assert resources_in("backend-api/f/conversation", Q(), server) == {
        "6ad49266-20cc-83e9-86f2-cdbaa33efcd9"}


def test_foreign_conversation_id_跳过本地_id():
    """首发送带 `local-chatgpt:` 时不算「别人会话」——2026-10-18 实测被它拒掉。"""
    from mirror.app import foreign_conversation_id

    class Book:
        def owns(self, content, seat):
            return False

    body = b'{"conversation_id":"local-chatgpt:abc"}'
    assert foreign_conversation_id(body, Book(), "seat-1") == ""
    body = b'{"conversation_id":"6ad49266-20cc-83e9-86f2-cdbaa33efcd9"}'
    assert foreign_conversation_id(body, Book(), "seat-1") == "6ad49266-20cc-83e9-86f2-cdbaa33efcd9"


def test_resources_in_认识_sediment_附件指针():
    """2026-10 构建用 `sediment://file_…` 指附件；只认 `file-service://` 会把
    带图首发判成「无法识别的附件引用」并 403。"""
    from mirror.policy import resources_in

    class Q:
        def multi_items(self):
            return []

    body = (b'{"messages":[{"content":{"parts":['
            b'{"asset_pointer":"sediment://file_00000000e4bc81f894a0fead4f083574"}'
            b',"\xe5\x93\x88"]}}]}')
    assert resources_in("backend-api/f/conversation", Q(), body) == {
        "file_00000000e4bc81f894a0fead4f083574"}
