"""The courtesy layer, in the parts that can be checked without a browser.

What a browser has to answer — does the right control go inert, does anything
allowed get caught — is checked by walking the real page. What is checked here is
the shape of what we inject: that the rules are in the document before anything is
painted, that the script is a fallback rather than the mechanism, and that the
payload cannot be talked out of its attribute.
"""
from __future__ import annotations

import html
import json
import re
import shutil
import subprocess
import textwrap

import pytest

from mirror import guard, policy


def _js_textOf():
    """`textOf` out of the shipped script, run on a tiny fake DOM.

    The function itself rather than a copy of it, because a copy is a second
    place to keep in step and would have gone on passing while the real one was
    reverted — which is exactly the mutation that slipped through the first time
    this was tested by grepping the source.

    Node, because the only decision `textOf` makes is about element shape, and a
    four-field stand-in covers it. What a real browser has to answer — does the
    right control actually go inert — is answered by walking the real page.
    """
    node = shutil.which("node")
    if node is None:                                    # pragma: no cover
        pytest.skip("没有 node，这条只能在有 JS 运行时的地方跑")

    source = re.search(r"(  function textOf\(node\)\{.*?\n  \})",
                       guard.SCRIPT, re.S)
    assert source, "textOf 不在脚本里了"

    def run(*, tag: str, role: str | None, children: list[str],
            aria: str | None = None) -> str:
        harness = textwrap.dedent("""
            var ITEMS=%s;
            // Just enough of an element for the only questions textOf asks:
            // its aria-label, its text, how many children it has, whether it is
            // an interactive control, and the text of each descendant.
            function el(tag,role,text,kids){
              return {
                tagName:tag.toUpperCase(),
                childElementCount:kids.length,
                textContent:text,
                getAttribute:function(name){ return name==='aria-label'?aria:
                                                    name==='role'?role:null; },
                matches:function(sel){
                  return sel===ITEMS && (tag==='button'||tag==='a'||!!role);
                },
                querySelectorAll:function(){ return kids; }
              };
            }
            var aria=%s;
            var kids=%s.map(function(t){
              return {childElementCount:0,textContent:t};
            });
            var node=el(%s,%s,kids.map(function(k){return k.textContent;}).join(''),kids);
            %s
            process.stdout.write(textOf(node));
        """) % (json.dumps(guard.SCRIPT_ITEMS),
                json.dumps(aria), json.dumps(children),
                json.dumps(tag), json.dumps(role),
                source.group(1))
        done = subprocess.run([node, "-e", harness], capture_output=True,
                              text=True, timeout=30)
        assert done.returncode == 0, done.stderr
        return done.stdout
    return run


def test_a_conversations_pin_exists_in_two_shapes() -> None:
    """Measured, and the second shape caused a regression that reached the browser.

    The row's pin is `aria-label="置顶 <标题>"` and sits *inside* the conversation
    link, so the descendant exemption covers it — and it has to, because the label
    carries the passenger's own title and no fixed list can name it.

    Another build puts `置顶聊天` and `聊天操作` outside the link entirely
    (ancestors `span < div < div < div`, no href anywhere), so descent cannot
    reach them and they are named in `allow`. All of them act on a conversation
    the passenger created.
    """
    sidebar = next(s for s in policy.FREE.scopes if s.css == "nav")
    assert "置顶聊天" in sidebar.allow, "固定区的置顶靠名字豁免，它不在会话链接里"
    assert "取消置顶" in sidebar.allow, "翻面之后的那一半也要豁免"
    assert "聊天操作" in sidebar.allow, "这是选项菜单；关掉它就没有重命名/归档/删除"
    # The row's own pin is covered by descent, not by name — its label is the
    # passenger's title.
    assert policy.USER_CONTENT_WITHIN_CSS in sidebar.allow_css
    # And a variable label must not be in the list, or the list is pretending to
    # know something it cannot.
    assert not any(label.startswith("置顶 ") for label in sidebar.allow)


def test_the_sidebar_furniture_is_named_in_every_spelling_seen() -> None:
    """Upstream ships more than one sidebar build and the words move between
    them. Measured on the same account within an hour: one build labelled the
    toggle `打开侧边栏`, another `显示侧边栏` / `隐藏侧边栏`, and the second build
    also replaced the nav links with hrefless `<button>`s.

    This is exactly the drift the href-keyed exemptions avoid — and these
    controls have no href to key on, so the words are all there is. Pinned so a
    build that renames them again fails here rather than in a passenger's
    sidebar.
    """
    sidebar = next(s for s in policy.FREE.scopes if s.css == "nav")
    for spelling in ("打开侧边栏", "显示侧边栏", "隐藏侧边栏"):
        assert spelling in sidebar.allow, spelling


def test_what_counts_as_a_control_is_defined_once() -> None:
    """The stylesheet, the script and the tests all have to mean the same thing by
    "interactive control". It used to be this tuple plus a hand-typed copy of the
    same list inside the script — two places to keep in step, and the kind of pair
    that drifts the day a role is added."""
    assert "__ITEMS__" not in guard.SCRIPT, "占位符没被替换，脚本会报错"
    # The list reaches the script JSON-escaped, so compare against that form
    # rather than the raw selector.
    assert json.dumps(guard.SCRIPT_ITEMS) in guard.SCRIPT, "脚本里的清单不是这一份"
    for selector in guard.SCOPE_ITEMS:
        assert selector in guard.SCRIPT_ITEMS, selector
    assert guard.SCRIPT_ITEMS.count(",") == len(guard.SCOPE_ITEMS) - 1


def test_inert_is_both_properties() -> None:
    """`pointer-events: none` is the one that matters most: it is what closes a
    hover-opened submenu, which no click handler can reach. Measured: the `更多`
    row still popped its two submenu entries out on hover while only clicks were
    being intercepted."""
    assert "pointer-events:none !important" in guard.INERT
    assert "opacity:.45 !important" in guard.INERT


def test_the_rules_are_in_the_document_before_anything_is_painted() -> None:
    """The passenger's first report: on every load the closed controls were bright
    for a moment and then dimmed — in waves, because a script marks after each
    render and the interface arrives in several. A rule cannot do that: it matches
    when the element appears, so there is no frame in which the control looks
    available."""
    snippet = guard.tags(policy.FREE.closed)
    assert snippet.startswith("<style>"), "先规则，后脚本"
    assert snippet.index("<style>") < snippet.index("<script")
    for selector in ('a[href^="/library"]', 'a[href="/projects"]'):
        assert selector in snippet, selector


def test_the_script_keeps_the_rows_no_selector_can_reach() -> None:
    """Measured: the sidebar's `更多` row is a bare `div` with no role, no id, no
    test id, no href, and a class shared with every other menu row. It is why the
    script half exists at all."""
    assert "pointerEvents='none'" in guard.SCRIPT, "脚本也要做成惰性，不只是拦点击"
    assert "childElementCount" in guard.SCRIPT, "按叶子找文字，不按标签名"
    assert "MutationObserver" in guard.SCRIPT
    assert 'a[href^="/c/"]' in guard.SCRIPT, "用户自己写的东西不能被误标"


def test_the_marks_do_not_wait_on_a_timer() -> None:
    """The other half of the wave problem, and the reason it is gone rather than
    shortened: a control that appeared at t was dimmed at t + 400ms, so a render
    arriving in four pieces produced four waves. The observer now touches only the
    nodes that were inserted, which is cheap enough to do without any delay."""
    assert "addedNodes" in guard.SCRIPT
    assert "setTimeout" not in guard.SCRIPT and "clearTimeout" not in guard.SCRIPT


def test_the_row_walk_cannot_reach_the_sidebar() -> None:
    """`pointer-events` is inherited, so setting it one level too high disables
    everything inside that ancestor. Measured: walking up while the cursor said
    "clickable" reached the sidebar's `nav` and made an allowed control two rows
    away stop responding. The walk is now bounded by upstream's own row marker, and
    does nothing when it finds nothing."""
    assert "__menu-item" in guard.SCRIPT, "靠行标记，不靠 cursor 启发式"
    assert "cursor!=='pointer'" not in guard.SCRIPT.replace(" ", "")


def test_the_script_is_a_file_of_ours_not_something_upstream_serves() -> None:
    assert guard.SCRIPT_PATH.startswith(guard.PREFIX)
    assert "document.currentScript" in guard.SCRIPT, "名单是从标签上读的"


def test_inject_puts_it_in_the_head() -> None:
    out = guard.inject("<html><head><title>x</title></head><body>y</body></html>", "<i></i>")
    assert out == "<html><head><title>x</title><i></i></head><body>y</body></html>"


def test_inject_still_lands_when_there_is_no_head() -> None:
    assert guard.inject("<p>x</p>", "<i></i>") == "<i></i><p>x</p>"


def test_the_payload_is_the_policys_own_lists() -> None:
    """Pinned because a copy would be a second place to keep in step, and the two
    would drift the day a control is closed and its selector is not."""
    snippet = guard.tags(policy.FREE.closed)
    raw = re.search(r'data-closed="([^"]*)"', snippet).group(1)
    plan = json.loads(html.unescape(raw))
    assert [tuple(pair) for pair in plan["css"]] == [
        (selector, item.note) for item in policy.FREE.closed for selector in item.css]
    assert [tuple(pair) for pair in plan["labels"]] == [
        (label, item.note) for item in policy.FREE.closed for label in item.labels]
    assert [tuple(pair) for pair in plan["within"]] == [
        (phrase, item.note) for item in policy.FREE.closed for phrase in item.within]


def test_the_payload_cannot_break_out_of_its_attribute() -> None:
    """A note is ours, so this is about shape rather than trust: a quote or a
    bracket in one must not end the attribute or open a tag."""
    closed = (policy.Closed(note='a"b<c>&d', labels=("分享",)),)
    snippet = guard.tags(closed)
    assert "&quot;" in snippet and "&lt;" in snippet and "&amp;" in snippet
    assert snippet.count("<") == 2, "只该有 script 一个标签（这条没有 css 规则）"


def test_the_script_url_changes_when_the_payload_does() -> None:
    """The payload rides in the page, which is always fresh, while the script is a
    cached asset. Measured: a stale script with a fresh payload gave a control that
    refused the click but still looked enabled."""
    first = guard.tags((policy.Closed(note="a", labels=("分享",)),))
    assert "?v=" in first
    assert first != guard.tags((policy.Closed(note="b", labels=("分享",)),))
    assert first == guard.tags((policy.Closed(note="a", labels=("分享",)),)), "同内容同 URL"


def test_every_closed_entry_says_what_it_is_and_how_to_close_it() -> None:
    assert policy.FREE.closed
    for item in policy.FREE.closed:
        assert item.note.strip(), item
        assert item.css or item.labels or item.within, ("没有关它的办法", item)


def test_the_rows_a_passenger_reported_are_still_covered() -> None:
    """Named from a report rather than from a list. They are also the safety net
    under the selectors: a label keeps working on the load where the route or the
    test id has moved."""
    labels = {label for item in policy.FREE.closed for label in item.labels}
    for expected in ("项目", "新项目", "Codex", "地图", "财务", "更多", "分享", "资料库"):
        assert expected in labels, expected


async def test_the_marks_ride_with_the_document_only(proxy):
    """They belong to the chat page. The widget is a different application under
    our origin, and closing its interface would be closing a stranger's."""
    client, base, _, _ = proxy
    page = (await client.get(f"{base}/")).text
    assert "/__chatshare/guard.js" in page
    assert "data-closed=" in page
    widget = (await client.get(f"{base}/sandbox/sandbox-page")).text
    assert "guard.js" not in widget


async def test_our_own_script_never_reaches_upstream(proxy):
    """It is ours, so the whitelist has nothing to say about it — and upstream has
    never heard of the path. Asking would be a 404 at best and a leak at worst."""
    client, base, _, upstream = proxy
    before = list(upstream.seen)
    response = await client.get(f"{base}/__chatshare/guard.js")
    assert response.status_code == 200
    assert "javascript" in response.headers["content-type"]
    assert "document.currentScript" in response.text
    assert upstream.seen == before, "自己的文件去问了上游"


def test_a_scope_closes_everything_it_does_not_name() -> None:
    """The inversion, and the reason it exists.

    The wall is a whitelist, so a path nobody named is refused — including paths
    that do not exist yet. The courtesy layer was the other kind of list, and a
    list of things to close can only hold what somebody remembered: measured,
    the top bar's `工作` and the header's `升级` were both live and neither was on
    it. Neither makes a request either, so the wall had nothing to refuse — a
    client-side toggle and a client-side dialog need no server, which makes the
    courtesy layer the only enforcement point for that whole class.

    So a scope is closed by default and `allow` names the exceptions.
    """
    stylesheet = guard._stylesheet((), (policy.Scope(css="#bar", allow=("聊天",), note="n"),))
    # Every selector carries the container. A bare comma list would leave
    # everything after the first item unscoped — and an unscoped `button` closes
    # the entire page.
    for item in guard.SCOPE_ITEMS:
        assert f"#bar {item}" in stylesheet, item
    assert ",button" not in stylesheet.replace(", #bar button", ""), \
        "有个选择器漏掉了容器，它会是全局的"

    # `_plan` escapes its payload for an attribute, so it comes back escaped.
    plan = json.loads(html.unescape(
        guard._plan((), (policy.Scope(css="#bar", allow=("聊天",), note="n"),))))
    css, allow, note, items, allow_css = plan["scopes"][0]
    assert (css, allow, note) == ("#bar", ["聊天"], "n")
    assert items == list(guard.SCOPE_ITEMS), "默认覆盖所有可交互元素"
    assert allow_css == []


def test_the_switcher_is_not_a_scope_and_the_header_actions_still_are() -> None:
    """The two controls a passenger reported, now on different mechanisms.

    The thread header's right-hand actions stay a `Scope`: every entry there is
    account-level and none is offered, so closing the region is right. The mode
    switcher does **not** — a scope closes a region, and closing this one whole
    is what made 聊天 unusable. It is a `ModeSwitch` now.
    """
    scopes = {scope.css: scope for scope in policy.FREE.scopes}
    for css in ('[aria-label="选择聊天界面"]', '[aria-label="撰写器模式"]',
                '[aria-label="Composer mode"]'):
        assert css not in scopes, f"{css} 不能再用 Scope 整个关掉"

    header = scopes['[data-testid="thread-header-right-actions"]']
    assert header.allow == (), "账号级操作一个都不放行"


def test_the_mode_switcher_has_two_builds_and_both_are_named() -> None:
    """Measured on the same account within the hour, which is why this is pinned
    rather than trusted:

        role="radiogroup"  aria-label="选择聊天界面"   children role="radio"
        role="group"       aria-label="撰写器模式"     children aria-pressed

    plus the English defaultMessage `Composer mode`. Only the first was named
    once, and on the second build both 聊天 and 工作 were live — the rule looked
    correct and enforced nothing. Keyed on the container's `aria-label`, the one
    stable thing either build offers.
    """
    switchers = list(policy.FREE.switches)
    assert [s.css for s in switchers] == [
        '[aria-label="选择聊天界面"]',
        '[aria-label="撰写器模式"]',
        '[aria-label="Composer mode"]',
    ], "三个构建（含英文）都要有自己的规则"

    # Build B's buttons carry `aria-pressed` rather than `role="radio"`. The
    # child-control list has to catch a plain `button` **and** `[aria-pressed]`,
    # or the guard mistakes a real choice for the container's padding.
    for item in ("button", '[role="radio"]', '[aria-pressed]'):
        assert item in guard.SWITCH_ITEMS, item

    sheet = guard._stylesheet((), (), (), (), tuple(switchers))
    for switch in switchers:
        # The container's own hit area goes; the children get theirs back.
        assert f"{switch.css}{{pointer-events:none !important;}}" in sheet, switch.css
        assert f"{switch.css} button" in sheet, switch.css
        assert f"{switch.css} [role=\"radio\"]" in sheet, switch.css
        assert f"{switch.css} [aria-pressed]" in sheet, switch.css


def test_the_switcher_container_does_not_swallow_clicks_but_its_radios_are_live() -> None:
    """The report: "不光我们点工作会切到工作，点聊天也会切到工作".

    Measured, and it is a property of the control rather than a stray handler:
    the container is a toggle in its own right — `role="radiogroup"` with
    `tabindex=0`, `cursor:pointer` and `touch-pan-y` — and its box is
    `[757, 8, 216, 36]` while 聊天's own box is `[757, 8, 108, 36]`. A real
    click on 聊天's centre measured `聊天=false 工作=true`.

    The fix is **not** to close the control (that was the old answer, and it
    removed 聊天 too). The container's hit area is removed, the radios keep
    theirs, and the script stops the pointer-down gesture that steals the click.
    """
    mode = next(s for s in policy.FREE.switches
                if s.css == '[aria-label="选择聊天界面"]')
    sheet = guard._stylesheet((), (), (), (), (mode,))
    # The container itself is not a pointer target...
    assert '[aria-label="选择聊天界面"]{pointer-events:none !important;}' in sheet
    # ...but the radio inside it is, and stays at full colour.
    assert '[aria-label="选择聊天界面"] [role="radio"]' in sheet
    assert "pointer-events:auto !important" in sheet
    assert "opacity" not in sheet, "开关不能变灰——两个面都要看起来可用"

    # The gesture, not the click, is what the script stops: `click` is a separate
    # event and still reaches the radio.
    assert "event.type==='pointerdown'" in guard.SCRIPT
    assert "event.stopImmediatePropagation();" in guard.SCRIPT
    # Both measured builds are in the payload the script reads.
    plan = json.loads(html.unescape(
        guard._plan((), (), (), policy.FREE.shown, policy.FREE.switches)))
    assert plan["switches"] == ['[aria-label="选择聊天界面"]',
                               '[aria-label="撰写器模式"]',
                               '[aria-label="Composer mode"]']


def test_a_region_does_not_close_its_own_container_by_default() -> None:
    """`pointer-events` is inherited, so closing a container closes everything
    inside it. For the sidebar that would be the whole sidebar — which is why
    this is opt-in per region rather than the rule everywhere.

    Checked by asking whether any selector can match the container element
    itself, rather than by looking for the bare string: with exemptions appended
    the container form is `nav:not(…):not(…)`, which a string comparison against
    `"nav"` walks straight past.
    """
    sidebar = next(s for s in policy.FREE.scopes if s.css == "nav")
    assert sidebar.closes_itself is False

    stylesheet = guard._stylesheet((), (sidebar,))
    for selector in _selectors(stylesheet):
        # A descendant selector has a combinator; a container selector does not.
        # `nav:not(...)` still targets the `nav` itself, so the test is whether
        # anything *other* than the container appears before the first `:`.
        head = re.split(r"[ >~+]", selector, maxsplit=1)[0]
        assert head.split(":")[0] != "nav" or " " in selector, \
            f"这条规则会命中 nav 本身，侧栏会整体失效: {selector[:70]}"


def _selectors(stylesheet: str) -> list[str]:
    """Every selector in the sheet, one per entry."""
    out = []
    body = stylesheet.replace("<style>", "").replace("</style>", "")
    for rule in body.split("}"):
        head = rule.split("{")[0].strip()
        if head:
            out.extend(part.strip() for part in head.split(","))
    return out


def test_a_promotional_block_is_removed_not_dimmed() -> None:
    """Asked for directly: "那三行推荐，我觉得最好是直接就给清理掉，然后那个位置换成空的".

    Two measured reasons it has to be `display: none` rather than dimmed. First,
    merely hovering a card fired `backend-api/f/conversation/prepare` — the block
    reaches upstream with nobody clicking, and `pointer-events: none` would not
    stop that. Second, a dimmed slab explains itself to a passenger who never
    asked for the thing, which is worse than an empty space.
    """
    assert policy.FREE.removed, "没有任何移除规则"
    sheet = guard._stylesheet(policy.FREE.closed, policy.FREE.scopes,
                              policy.FREE.removed)
    assert "display:none !important" in sheet
    for css in (item.css for item in policy.FREE.removed):
        for selector in css:
            assert selector in _selectors(sheet), selector
    # Removal comes first, so nothing later can resurrect it by specificity.
    assert sheet.index("display:none") < sheet.index(guard.INERT)


def test_removing_the_cards_cannot_blank_a_conversation() -> None:
    """The one rule here that could take a passenger's own content away, so every
    key it uses is checked rather than assumed.

    Measured on a conversation page: **zero** of all of them, its messages being
    `div[data-message-author-role]` with none of these as an ancestor. If
    upstream ever wraps a message in one, this is the test that should have
    caught it.
    """
    selectors = {css for item in policy.FREE.removed for css in item.css}
    assert selectors == {'section[class*="home-suggestions"]',
                         "li[data-suggestion-index]", "[data-composer-mode]"}, \
        selectors
    # Nothing that names user content may be removed — it may only be exempted.
    for css in selectors:
        assert "message" not in css
        assert "/c/" not in css
        for own in policy.USER_CONTENT_CSS.split(","):
            assert own.strip() != css


def test_a_popup_menu_is_a_region_too() -> None:
    """The region the courtesy layer was missing entirely.

    These menus are portaled to `body` (ancestors
    `div[data-radix-popper-content-wrapper] < body`, measured), so no other
    region reaches them — which is why `分享` once sat there live while every
    sidebar rule was correct. Until this rule existed a menu entry was closed
    only if somebody had written its words down.

    The leak that prompted it was found by looking, not reported: a
    conversation's menu offers 移至项目 while 项目 is a closed feature. The wall
    holds (`POST backend-api/projects` answers 403, measured), so nothing could
    be moved — but the entry was bright and clicking it showed the app's own
    error instead of our explanation.
    """
    menu = next(s for s in policy.FREE.scopes
                if s.css.startswith('[role="menu"]'))
    # What a passenger does to their own conversation stays open.
    for theirs in ("重命名", "归档", "删除"):
        assert theirs in menu.allow, theirs
    # Everything else in the menu is closed by construction.
    for closed in ("移至项目", "分享"):
        assert closed not in menu.allow, closed

    # Menu entries are `role="menuitem"`, so the item list has to include them —
    # a links-and-buttons list would walk straight past this whole region.
    assert '[role="menuitem"]' in menu.items
    stylesheet = guard._stylesheet((), (menu,))
    assert f'{menu.css} [role="menuitem"]' in stylesheet
    # The container is not closed: `pointer-events` is inherited, and closing the
    # menu itself would close the entries it is meant to let through.
    assert menu.closes_itself is False


def test_the_pin_entry_has_two_spellings() -> None:
    """Measured hours apart on the same account: `置顶聊天`, then plain `置顶`.
    The first version of the menu rule named only the former and closed the pin
    on the live build — the cost of naming leaves, paid immediately.

    Pinned because the direction of failure here is the safe one but still a
    failure: a renamed entry goes closed, which costs a passenger a feature they
    are entitled to."""
    menu = next(s for s in policy.FREE.scopes
                if s.css.startswith('[role="menu"]'))
    assert "置顶" in menu.allow
    assert "置顶聊天" in menu.allow
    assert "取消置顶" in menu.allow, "翻面之后那一半"


def test_the_menu_region_does_not_fight_the_label_list() -> None:
    """Two mechanisms now have an opinion about `分享`: the label list closes it
    with its own explanation, and the region closes everything unnamed. They
    agree, and the label's note is the better one — more specific — so the script
    must not overwrite a title that is already there."""
    assert "!node.getAttribute('title')" in guard.SCRIPT

    menu = next(s for s in policy.FREE.scopes
                if s.css.startswith('[role="menu"]'))
    sheet = guard._stylesheet(policy.FREE.closed, policy.FREE.scopes)
    # Both rules exist; neither reopens anything.
    assert f'{menu.css} [role="menuitem"]' in sheet
    assert guard.INERT in sheet


def test_a_choice_menu_is_not_an_actions_menu() -> None:
    """Reported: "点开那个按钮之后，调档位…整个变成灰色了，我希望它保持原色…灰色其实
    会让用户误以为调不了档位，但实际上可以调".

    My regression from the round before. The composer's reasoning-tier menu is a
    `[role="menu"]` too, so the actions rule caught it — measured: `即时` at
    `opacity .45`, and the three tiers at `opacity 1` but `pointer-events: none`
    **inherited from the greyed parent**, so they looked usable and were not.
    That is worse than grey, and wrong either way: picking a tier chooses which
    model to send to, out of a catalogue the wall has already filtered
    (`drop_tools` runs on `backend-api/models`; `deep_research` is measurably
    absent from the response).

    Keyed on `menuitemradio` because that is ARIA's own marker for "pick one of
    these" — the distinction is upstream's, not a guess of ours. Measured
    composition: the tier menu has `menuitemradio` and a `slider`; the
    conversation menu has only `menuitem`.
    """
    menu = next(s for s in policy.FREE.scopes
                if s.css.startswith('[role="menu"]'))
    assert ':not(:has([role="menuitemradio"]))' in menu.css, \
        "选择型菜单必须排除在外，否则档位又会被灰掉"
    # The exclusion has to reach the stylesheet, which is what actually dims.
    stylesheet = guard._stylesheet((), (menu,))
    for selector in _selectors(stylesheet):
        assert ':not(:has([role="menuitemradio"]))' in selector, selector


def test_an_unparseable_scope_selector_cannot_kill_the_others() -> None:
    """`:has()` is in use now, and an engine without it throws on
    `querySelectorAll`. Caught per scope rather than by the outer `try`, which
    would take every *other* scope's explanation down with it while the
    stylesheet half kept enforcing them — controls dimmed with no reason given.

    The same change fixes a latent bug: the lookup used `querySelector`, so only
    the *first* match of a scope selector was ever recognised, and a second menu
    on the page was invisible to the click backstop.
    """
    assert "function hosts(selector)" in guard.SCRIPT
    assert "catch(error){ return []; }" in guard.SCRIPT
    assert "document.querySelector(scopes" not in guard.SCRIPT, \
        "只看第一个匹配会漏掉同时存在的第二个菜单"


def test_the_account_is_shown_alive_but_inert() -> None:
    """Asked for in these terms: "左下角的头像，包括名称那一部分亮起来…亮起来归亮起来，
    不能点…代表这个账号是活着的，但不能有任何有效的交互".

    It was in `closed` and therefore dimmed, which reads as "broken" rather than
    "not yours" — and the dimming bought nothing, since `pointer-events: none` is
    what closes it. So `Shown` is the half of `INERT` that closes without the
    half that says unavailable.
    """
    assert policy.FREE.shown, "没有 shown 规则"
    selectors = {css for item in policy.FREE.shown for css in item.css}
    assert '[data-testid="accounts-profile-button"]' in selectors
    # The live build has no test id at all — an absolutely-positioned button
    # with this label overlays the block, and only hit-testing finds it.
    # Measured with just the test id named: the text was bright and inert while
    # a click at its centre opened the menu.
    assert 'button[aria-label="打开个人资料菜单"]' in selectors, \
        "这个构建没有 testid，只能靠 aria-label"

    sheet = guard._stylesheet(policy.FREE.closed, policy.FREE.scopes, (),
                              policy.FREE.shown)
    rule = next(r for r in sheet.split("}")
                if '[data-testid="accounts-profile-button"]' in r)
    assert "pointer-events:none !important" in rule, "必须真的点不了"
    assert "opacity" not in rule, "不能变灰"

    # And nothing else may dim it: it is out of `closed` entirely, including the
    # `within` phrase that used to catch it.
    for item in policy.FREE.closed:
        assert '[data-testid="accounts-profile-button"]' not in item.css
        for phrase in item.within:
            assert phrase not in ("个人资料", "open profile menu"), \
                f"{phrase} 会让脚本把头像重新灰掉"


def test_the_script_knows_what_must_stay_bright() -> None:
    """The stylesheet keeps it bright; the script must not undo that. The
    account's name is inside the button (`Lipke Novik Plus，打开"个人资料"…`,
    measured), which is exactly the kind of string a text match would catch."""
    assert "var SHOWN=" in guard.SCRIPT
    assert "function isShown" in guard.SCRIPT
    # Every dimming path consults it.
    assert "||isShown(node)) return;" in guard.SCRIPT, "文字匹配那条路没有豁免"
    assert "!isShown(root)" in guard.SCRIPT, "css 匹配那条路没有豁免"

    plan = json.loads(html.unescape(
        guard._plan((), (), (), policy.FREE.shown)))
    assert '[data-testid="accounts-profile-button"]' in plan["shown"]
    assert 'button[aria-label="打开个人资料菜单"]' in plan["shown"]


def test_the_suggestion_block_is_keyed_on_the_block_not_the_rows() -> None:
    """Chased through three builds in one afternoon, losing each time:

        article                      cards with a 试试 button
        li[data-suggestion-index]    whole row is one button
        div[data-composer-mode]      row is a div again

    Every rule was right for the build it was measured against and matched
    nothing on the next, so the block came back twice after being "removed" —
    the second time the passenger reported it as the fix not working.

    `section[class*="home-suggestions"]` is upstream's own name for the region
    and survived all three row shapes: one element, all three rows inside it. A
    fourth row restructure cannot leak through a rule that names the container,
    which is the only version of this rule that stops costing a round trip.
    """
    selectors = {css for item in policy.FREE.removed for css in item.css}
    assert 'section[class*="home-suggestions"]' in selectors, \
        "必须有一条按整块命名的规则，否则下一次行结构一变又会漏"
    # The row keys stay as a backstop, so a build that renames the section but
    # keeps a row shape is still covered.
    for row_shape in ("li[data-suggestion-index]",
                      "[data-composer-mode]"):
        assert row_shape in selectors, row_shape
    assert not any(selector.startswith('article') for selector in selectors)


def test_the_fingerprint_covers_the_rules_as_well_as_the_payload() -> None:
    """Both ride in the page, but the script URL is what busts a browser cache.
    A rule added without changing that URL is a rule some loads never see — the
    same class of bug as a stale script with a fresh payload, which was measured
    once already."""
    removed = (policy.Removed(note="n", css=("aside",)),)
    with_block = guard.tags((), (), (), removed)
    without = guard.tags((), (), (), ())
    assert "aside{display:none !important;}" in with_block
    assert re.search(r"\?v=(\w+)", with_block).group(1) \
        != re.search(r"\?v=(\w+)", without).group(1), "规则变了，脚本 URL 没变"


def test_the_sidebar_is_a_region_too() -> None:
    """The point of the rule, stated by the person who hit it: only the buttons on
    the whitelist stay bright.

    Measured: Plus added `站点` (`/sites`) to the sidebar and it stayed live,
    because a list of things to close can only contain what somebody wrote down.
    A region cannot have that failure — it closes what it was not told about,
    which is what an entry upstream ships tomorrow is.
    """
    sidebar = next(s for s in policy.FREE.scopes if s.css == "nav")
    assert "新聊天" in sidebar.allow
    assert "站点" not in sidebar.allow, "站点 必须在白名单之外，否则它又会是亮的"
    # Links *and* buttons. A buttons-free rule lets a button entry walk past —
    # measured: `探索` is a `<button>` in the sidebar and stayed live while the
    # links beside it closed. The buttons this would wrongly take are a
    # conversation's own options menu, which the stylesheet exempts by descent.
    assert sidebar.items == ("a[href]", "button")

    stylesheet = guard._stylesheet((), (sidebar,))
    # The exemptions are in the rule, so an allowed link is never grey for a
    # frame — not reopened afterwards by the script.
    assert 'nav a[href]:not(a[href="/"]):not(a[href^="/images"])' in stylesheet
    assert 'a[href^="/c/"]' in stylesheet, "乘客自己的会话必须豁免"
    # Buttons are covered too, or a button entry walks past the rule — measured
    # on `探索`, which is a button in the sidebar.
    assert "nav button" in stylesheet
    # Keyed on `href`, so an entry upstream adds is closed by construction.
    # `/sites` arrived with Plus and stayed live until this rule existed.
    assert "/sites" not in stylesheet


def test_a_passenger_can_still_manage_their_own_conversations() -> None:
    """The second half of the report, and the more serious half: "连每一个会话的
    置顶，还有右边那个三个点…这些其实应该是开放的，否则用户连管理会话都做不了".

    Measured shape, which is the whole reason this needs its own selector: the
    row *is* the conversation link, and its controls are nested inside it.

        0 button  data-testid="history-item-0-options"
        1 div.flex.items-center.gap-2
        2 div.trailing.highlight
        3 a.group.__menu-item          <- href="/c/…", the row itself

    So `nav button` matches them and an exemption naming only the link does not
    cover them. They are exempted by descent instead, in the stylesheet, so they
    are never grey for a frame.
    """
    sidebar = next(s for s in policy.FREE.scopes if s.css == "nav")
    assert policy.USER_CONTENT_WITHIN_CSS in sidebar.allow_css

    stylesheet = guard._stylesheet((), (sidebar,))
    # The descendant form, not just the link form. `a[href^="/c/"]` alone leaves
    # the pin and options buttons closed — measured, and reported.
    assert 'a[href^="/c/"] *' in stylesheet, "行内控件要按后代豁免，不是按链接"
    # And it has to apply to the button rule, which is the one that catches them.
    for rule in stylesheet.split("}"):
        if "nav button" in rule:
            assert 'a[href^="/c/"] *' in rule, "button 那条规则漏了行内豁免"
            break
    else:
        raise AssertionError("找不到 nav button 的规则")


def test_the_sidebars_own_furniture_is_not_a_feature() -> None:
    """Measured after the first version shipped: 36 interactive elements in the
    sidebar, and `最近` (collapse the recents list), `搜索` and the button that
    reopens a collapsed sidebar were all grey. None of them is a plan feature —
    closing them is the whitelist over-reaching, which the passenger reported as
    "连最近按钮附近的那个展开和收起List都不能用了"."""
    sidebar = next(s for s in policy.FREE.scopes if s.css == "nav")
    for furniture in ("最近", "搜索", "打开侧边栏"):
        assert furniture in sidebar.allow, furniture


def test_the_script_does_not_try_to_guess_a_row_by_descent() -> None:
    """Both directions were measured wrong, which is why it is gone rather than
    deepened: `最近` was taken for user content because a conversation link sits
    somewhere under it, and a row's own pin button was not, because its link is
    an *ancestor*. Descent cannot answer this question; `closest` and a
    stylesheet `:not()` can."""
    assert "inUserRow" not in guard.SCRIPT


def test_one_closed_entry_does_not_close_its_neighbours() -> None:
    """The bug this is pinned against, in the reporter's words: "点击'重命名'，是无法
    重命名的" — while nothing was dimmed and the wall allowed the write
    (`PATCH conversation/<id> {title}` answered 200, measured).

    The cause was the click backstop walking *up* from the clicked control. The
    options menu holds 分享 / 重命名 / 置顶聊天 / 归档 / 删除, so its container's
    `textContent` is `分享重命名置顶聊天归档删除` — 13 characters, under the length
    cap, and it contains `分享`. So clicking 重命名 reached that container, matched
    the closed sibling, and was refused. One closed entry killed the whole menu.

    A walk up a tree cannot answer "is this control closed", because
    `textContent` is the concatenation of everything below. So the verdict is
    taken from the control itself.
    """
    menu_text = "分享重命名置顶聊天归档删除"
    assert len(menu_text) <= 72, "容器文字短于长度上限，所以当年确实匹配上了"
    assert "分享" in menu_text

    # The listener must not climb. `closest(ITEMS)` goes up only as far as the
    # control, which is bounded by what a control is — not by a depth guess.
    assert "node.closest(ITEMS)||node" in guard.SCRIPT
    assert "node=node.parentElement" not in guard.SCRIPT, "点击拦截层不能再往上爬"


def test_a_control_speaks_for_itself_but_a_container_does_not() -> None:
    """Both halves were measured, and they pull in opposite directions.

    A container must not be matched on its subtree's text — that is the bug
    above. But a leaf-only rule is too strict for a control: the menu's `分享`
    entry wraps its text in one child, so the leaf that matched was the inner
    span and the clickable `[role="menuitem"]` around it stayed bright
    (`computed=auto`, measured on all five entries).

    So a control may speak for itself when its text is the whole of its
    subtree's text, which is exactly what separates a label from a container.

    Checked by running the real `textOf` against the two measured shapes rather
    than by grepping the source: a text assertion passed while the function had
    been reverted to leaves-only, which is the bug this exists to catch.
    """
    text_of = _js_textOf()
    # The measured `分享` entry: `[role="menuitem"]` wrapping one span.
    assert text_of(tag='div', role="menuitem", children=["分享"]) == "分享", \
        "控件只有一处文字，应该为自己说话（否则分享一直是亮的）"
    # The measured menu container: five entries, no role of its own.
    assert text_of(tag='div', role=None,
                   children=["分享", "重命名", "置顶聊天", "归档", "删除"]) == "", \
        "容器不能用子树文字说话（否则一关分享就关掉整个菜单）"
    # A control that is really a container of several labels is a container.
    assert text_of(tag='button', role=None, children=["分享", "重命名"]) == ""
    # And `aria-label` always wins, which is how the avatar avoids matching on
    # the account's name.
    assert text_of(tag='button', role=None, children=["张三"], aria="个人资料") == "个人资料"


def test_the_row_walk_knows_a_menu_item_too() -> None:
    """The conversation options menu is portaled to `body`, so no region rule
    reaches it, and its `分享` entry has `childElementCount=1`. Text is read off
    leaves, so the label list closed the leaf and left the clickable
    `[role="menuitem"]` wrapped around it open — measured, once that menu became
    reachable again. The wall refused the request regardless (403 on both share
    paths, measured), so the leak was cosmetic; the fix is to recognise upstream's
    own role marker as a row, alongside its class marker."""
    assert 'role' in guard.SCRIPT and 'menuitem' in guard.SCRIPT
    assert "/^menuitem/" in guard.SCRIPT, "按 role 认行，不是猜 test id"


def test_the_click_backstop_agrees_with_the_stylesheet() -> None:
    """It has to, or a control the stylesheet exempted still refuses the click —
    the failure that looks most like a bug, because the control looks open.

    It reads the computed style rather than re-deriving the exemption: one
    decision, in the stylesheet, and this honours whatever that decided."""
    assert "pointerEvents==='none'" in guard.SCRIPT.replace(" ", "")
    # And user content is refused outright, before the scope walk.
    assert "closest(USER_CONTENT)) return" in guard.SCRIPT


# ---------------------------------------------------------------- 代码块复制


def _run_freeCopy(blocks, ticks=1):
    """The shipped `freeCopy` against a stand-in DOM, `ticks` observer ticks.

    The real function out of `guard.SCRIPT`, not a copy — a copy is a second
    place to keep in step, and this suite already learned that the hard way
    (see `_js_textOf`).

    `blocks` is a list of `(code, disabled, className)`. Each tick re-runs the
    function the way the MutationObserver does, so "the code stopped changing"
    can actually be expressed.
    """
    node = shutil.which("node")
    if node is None:                                    # pragma: no cover
        pytest.skip("没有 node，这条只能在有 JS 运行时的地方跑")

    source = re.search(r"(  var COPY=.*?\n  freeCopy\.n=0;)", guard.SCRIPT, re.S)
    assert source, "freeCopy 不在脚本里了"

    harness = textwrap.dedent("""
        var BLOCKS = %s;
        var TICKS = %s;
        // Enough of a DOM for the only questions freeCopy asks: which <pre> a
        // button belongs to, what text that <pre> holds, and the button's own
        // disabled flag and classes.
        var buttons = BLOCKS.map(function(b, i){
          var pre = {textContent: b[0], tagName:'PRE'};
          var box = {
            tagName:'DIV',
            querySelector: function(sel){ return sel.indexOf('pre')!==-1 ? pre : null; },
            parentElement: null
          };
          var attrs = {};
          var btn;
          btn = {
            tagName:'BUTTON',
            disabled: b[1],
            className: b[2],
            _pre: pre,
            _handlers: [],
            closest: function(){ return box; },
            getAttribute: function(n){ return attrs[n] === undefined ? null : attrs[n]; },
            setAttribute: function(n, v){ attrs[n] = v; },
            addEventListener: function(kind, fn){ btn._handlers.push(fn); },
            // What a click does: run the handlers the way the browser would,
            // with this button as currentTarget.
            click: function(){
              var ev = {currentTarget: btn, defaultPrevented: false,
                        preventDefault: function(){ ev.defaultPrevented = true; },
                        stopImmediatePropagation: function(){ ev.stopped = true; },
                        stopPropagation: function(){}};
              btn._handlers.forEach(function(fn){ fn(ev); });
              return ev;
            }
          };
          return btn;
        });
        var document = {
          querySelectorAll: function(){ return buttons; }
        };
        var written = [];
        // Node 22 ships a read-only global `navigator` with no clipboard, and a
        // plain assignment to it silently does nothing — which the function's
        // own try/catch would then swallow, turning a broken test into a
        // passing one. defineProperty is what actually replaces it.
        Object.defineProperty(globalThis, 'navigator', {
          value: {clipboard: {writeText: function(t){ written.push(t); }}},
          configurable: true, writable: true
        });
        %s
        for (var t = 0; t < TICKS; t++) {
          // A later tick may carry more text, which is what streaming looks like.
          for (var i = 0; i < buttons.length; i++) {
            var grow = BLOCKS[i][3];
            if (grow && t > 0) buttons[i]._pre.textContent = BLOCKS[i][0] + grow.repeat(t);
          }
          freeCopy();
        }
        var clicks = buttons.map(function(b){
          if (b.disabled) return null;          // a disabled button is not clicked
          var ev = b.click();
          return {defaultPrevented: ev.defaultPrevented, stopped: !!ev.stopped};
        });
        process.stdout.write(JSON.stringify({
          buttons: buttons.map(function(b){
            return {disabled: b.disabled, className: b.className};
          }),
          clicks: clicks,
          written: written
        }));
    """) % (json.dumps(blocks), json.dumps(ticks), source.group(1))

    done = subprocess.run([node, "-e", harness], capture_output=True,
                          text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


DIM = "flex gap-1 cursor-not-allowed opacity-50 hover:bg-transparent rounded-full"


def test_a_finished_code_block_gets_its_copy_button_back() -> None:
    """The passenger's report: the block is complete, the answer is not, and the
    button cannot be clicked.

    Upstream disables it for the whole turn rather than for the block — its own
    bundle renders the header with `isStreaming: r, isTurnStreaming: r`, both
    from the turn's flag — so a command that finished twenty seconds ago waits
    for the last sentence of the answer.
    """
    out = _run_freeCopy([["dig taige.us", True, DIM, ""]], ticks=2)
    assert out["buttons"][0]["disabled"] is False
    # The dimming classes go too, or it works and still reads as unavailable.
    assert "opacity-50" not in out["buttons"][0]["className"]
    assert "cursor-not-allowed" not in out["buttons"][0]["className"]


def test_the_button_actually_copies() -> None:
    """**Clearing `disabled` is not enough**, and this is the test that says why.

    Upstream's handler closes over the same React prop
    (`h=Zr(e=>{if(e.stopPropagation(),s)return; ...})`), which the DOM attribute
    does not change. Measured on the real page: the click was not refused by
    anything of ours, upstream's `onClick` did fire, and **no clipboard call
    happened at all** — a sentinel written just before the click survived it.
    A button that looks fixed and silently does nothing is worse than a
    disabled one, so the copy is performed here.
    """
    out = _run_freeCopy([["dig taige.us", True, DIM, ""]], ticks=2)
    assert out["written"] == ["dig taige.us"], out["written"]
    # Upstream's no-op handler must not also run: it would return early and
    # leave the user with nothing after we had already written the text.
    assert out["clicks"][0]["stopped"] is True
    assert out["clicks"][0]["defaultPrevented"] is True


def test_a_block_still_streaming_keeps_its_button_disabled() -> None:
    """A copy taken mid-block is half a command, which is worse than waiting."""
    out = _run_freeCopy([["dig tai", True, DIM, "ge.us"]], ticks=3)
    assert out["buttons"][0]["disabled"] is True, "还在增长的代码块被放开了"
    assert out["written"] == []


def test_the_first_tick_alone_does_not_free_a_button() -> None:
    """One sighting is not evidence that it stopped. The first tick only records
    the text; the second is what compares."""
    out = _run_freeCopy([["dig taige.us", True, DIM, ""]], ticks=1)
    assert out["buttons"][0]["disabled"] is True


def test_each_block_is_judged_on_its_own() -> None:
    """The whole point: an earlier block is finished while a later one is not."""
    out = _run_freeCopy([
        ["dig taige.us", True, DIM, ""],        # finished
        ["curl -I htt", True, DIM, "ps://x"],   # still arriving
    ], ticks=3)
    assert out["buttons"][0]["disabled"] is False, "先完成的代码块没有被放开"
    assert out["buttons"][1]["disabled"] is True, "还在写的代码块被放开了"
    assert out["written"] == ["dig taige.us"], out["written"]


def test_a_button_upstream_left_enabled_is_not_touched() -> None:
    """We re-enable; we never disable, and we do not rewrite classes we did not
    dim. A finished turn's buttons must come through unchanged — and must keep
    using upstream's own copy, not ours."""
    plain = "flex gap-1 rounded-full"
    out = _run_freeCopy([["dig taige.us", False, plain, ""]], ticks=2)
    assert out["buttons"][0]["disabled"] is False
    assert out["buttons"][0]["className"] == plain
    assert out["written"] == [], "上游自己能复制的按钮，我们不该插手"


def test_generated_file_original_download_menu_stays_open():
    for plan in (policy.FREE, policy.PLUS, policy.PRO):
        menu = next(s for s in plan.scopes if s.css.startswith('[role="menu"]'))
        for label in ('原始文件', 'Original file', 'Word （DOCX）', 'Word (DOCX)', 'HTML', 'PDF', 'PNG', 'CSV',
                      'PowerPoint （PPTX）', 'PowerPoint (PPTX)', 'Excel （XLSX）', 'Excel (XLSX)'):
            assert label in menu.allow
        for label in ('分享', 'Share', '移至项目', 'Move to project', '导出数据', 'Export data'):
            assert label not in menu.allow


def test_closed_mode_switcher_blocks_keyboard_activation_without_blocking_escape_or_chat():
    """CSS pointer-events alone cannot stop a focused radiogroup's key handler."""
    node = shutil.which('node')
    assert node, 'Node is required for the guard event regression'
    callbacks = re.findall(r"document.addEventListener\('keydown',function\(event\)\{(.*?)\n  \},true\);", guard.SCRIPT, re.S)
    assert callbacks, 'No keyboard capture guard: focused mode switch can still change to Work'
    script = '''
      const keys=['Enter',' ','ArrowLeft','ArrowRight','ArrowUp','ArrowDown','Home','End','Escape','Tab'];
      let calls=[];
      function stopClosedControl(event){ calls.push(event.key); }
      const handler=function(event){%s};
      for(const key of keys) handler({key});
      process.stdout.write(JSON.stringify(calls));
    ''' % callbacks[0]
    result = subprocess.run([node, '-e', script], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == ['Enter',' ','ArrowLeft','ArrowRight','ArrowUp','ArrowDown','Home','End']
    assert "document.addEventListener('click',stopClosedControl,true)" in guard.SCRIPT


def test_guard_keyboard_uses_actual_control_scope_and_keeps_chat_and_research_open():
    source = re.search(r'(  function stopClosedControl\(event\)\{.*?\n  \})', guard.SCRIPT, re.S)
    assert source
    script = '''
      const ITEMS='button',USER_CONTENT='user-content';
      function labelOf(node){return node.label;}
      function noteFor(){return null;}
      function scopeFor(node){return node.scope ? ['mode',[],'closed'] : null;}
      function getComputedStyle(node){return {pointerEvents:node.scope?'none':'auto'};}
      %s
      const results=[];
      for(const label of ['Work','Chat prompt','Deep research']){
        const control={label,scope:label==='Work',closest(s){return s===USER_CONTENT?null:this;}};
        const event={target:control,prevented:false,stopped:false,
          preventDefault(){this.prevented=true;},stopPropagation(){this.stopped=true;}};
        stopClosedControl(event);
        results.push([event.prevented,event.stopped]);
      }
      process.stdout.write(JSON.stringify(results));
    ''' % source.group(1)
    result = subprocess.run([shutil.which('node'), '-e', script], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [[True,True],[False,False],[False,False]]


def test_guard_switcher_stops_the_container_gesture_and_keeps_both_choices_clickable():
    """Both measured builds, both directions.

    The bug is the container's pointer-down gesture: it switches to 工作 no
    matter which control the pointer landed on. So a `pointerdown`/`mousedown`
    anywhere in the container is stopped, while the ordinary `click` still
    reaches the radio — otherwise 聊天 would be unreachable, which is the same
    bug from the other side.

    A click on the container's own padding (the box is twice the radio's width)
    is not a choice of surface and is refused. `aria-pressed` is build B's
    child marker; `role="radio"` is build A's.
    """
    source = re.search(
        r"  var SWITCHES=.*?;\n(  function switchHost.*?)\n  var SWITCH_EVENTS=",
        guard.SCRIPT, re.S)
    assert source, "surface-switch guard is missing from the script"
    script = '''
      class Element {}
      const SWITCHES=['[aria-label="选择聊天界面"]','[aria-label="撰写器模式"]'];
      const SWITCH_CONTROLS='button,[role="radio"],[role="button"],[aria-pressed]';
      function make(control, host){
        const node=Object.create(Element.prototype);
        node.closest=function(sel){
          if(sel==='[aria-label="选择聊天界面"]'||sel==='[aria-label="撰写器模式"]') return host;
          if(sel===SWITCH_CONTROLS) return control;
          return null;
        };
        return node;
      }
      %s
      const results=[];
      for(const spec of [
          ['pointerdown','radio'],['mousedown','radio'],['click','radio'],
          ['click',null],['pointerdown','pressed'],['click','pressed']]){
        const [type,control]=spec;
        const host={contains(c){return !!c;}};
        const target=make(control?{kind:control}:null,host);
        const event={type,target,prevented:false,stopped:false,
          preventDefault(){this.prevented=true;},
          stopImmediatePropagation(){this.stopped=true;}};
        guardSurfaceSwitch(event);
        results.push([type,control,event.prevented,event.stopped]);
      }
      process.stdout.write(JSON.stringify(results));
    ''' % source.group(1)
    result = subprocess.run([shutil.which('node'), '-e', script], capture_output=True, text=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == [
        ['pointerdown','radio',True,True],
        ['mousedown','radio',True,True],
        ['click','radio',False,False],
        ['click',None,True,True],
        ['pointerdown','pressed',True,True],
        ['click','pressed',False,False],
    ]


# ---------------------------------------------------------------- 额度提示可关闭


def _run_allowance_notice(first, second):
    """The shipped `allowanceNotice` against a stand-in DOM and sessionStorage.

    The real functions out of `guard.SCRIPT`, for the reason this suite already
    learned with `_js_textOf`: a copy would go on passing after the real code was
    reverted. `spent` is read out of the script's closure, so the harness owns the
    variable and changes it the way the server does per request.
    """
    node = shutil.which("node")
    if node is None:                                    # pragma: no cover
        pytest.skip("没有 node，这条只能在有 JS 运行时的地方跑")

    helpers = re.search(r"(  var DISMISS_KEY=.*?)(?=  function allowanceNotice\(\))",
                        guard.SCRIPT, re.S)
    notice = re.search(r"(  function allowanceNotice\(\)\{.*?\n  \})",
                       guard.SCRIPT, re.S)
    assert helpers, "关闭记录不在脚本里了"
    assert notice, "allowanceNotice 不在脚本里了"

    harness = textwrap.dedent("""
        var FIRST=%s, SECOND=%s;
        function makeEl(tag){
          var attrs={};
          var el={
            tagName:String(tag).toUpperCase(), id:'', style:{}, children:[],
            parentNode:null, textContent:'', type:'', _handlers:[],
            setAttribute:function(n,v){ attrs[n]=String(v); },
            getAttribute:function(n){ return attrs[n]===undefined?null:attrs[n]; },
            appendChild:function(child){ child.parentNode=el; el.children.push(child); return child; },
            removeChild:function(child){
              var i=el.children.indexOf(child);
              if(i!==-1) el.children.splice(i,1);
              child.parentNode=null;
              return child;
            },
            addEventListener:function(kind,fn){ el._handlers.push(fn); }
          };
          return el;
        }
        var body=makeEl('body'), html=makeEl('html');
        var document={
          body:body,
          documentElement:html,
          createElement:function(tag){ return makeEl(tag); },
          getElementById:function(id){
            var stack=[body,html];
            while(stack.length){
              var n=stack.pop();
              if(n.id===id||n.getAttribute('id')===id) return n;
              stack=stack.concat(n.children);
            }
            return null;
          }
        };
        var store={};
        var window={sessionStorage:{
          getItem:function(k){ return Object.prototype.hasOwnProperty.call(store,k)?store[k]:null; },
          setItem:function(k,v){ store[k]=String(v); }
        }};
        function findButton(box){
          for(var i=0;i<box.children.length;i++)
            if(box.children[i].tagName==='BUTTON') return box.children[i];
          return null;
        }
        function boxState(){
          var b=document.getElementById('__chatshare_quota');
          if(!b) return null;
          var text='';
          for(var i=0;i<b.children.length;i++)
            if(b.children[i].tagName==='SPAN') text=b.children[i].textContent;
          var btn=findButton(b);
          return {
            text:text, say:b.getAttribute('data-say'),
            boxStyle:b.style.cssText,
            hasClose:!!btn, closeText:btn?btn.textContent:null,
            closeStyle:btn?btn.style.cssText:null,
            closeAria:btn?btn.getAttribute('aria-label'):null
          };
        }
        function clickClose(box){
          var btn=findButton(box);
          var event={defaultPrevented:false, stopped:false,
            preventDefault:function(){ event.defaultPrevented=true; },
            stopPropagation:function(){ event.stopped=true; }};
          btn._handlers.forEach(function(fn){ fn(event); });
          return event;
        }
        var spent=[];
        %s
        %s
        var out={};
        spent=FIRST;
        allowanceNotice();
        out.first=boxState();
        var firstBox=document.getElementById('__chatshare_quota');
        out.click=firstBox?clickClose(firstBox):null;
        out.afterClick=boxState();
        allowanceNotice();
        out.afterRepeat=boxState();
        out.stored=store['__chatshare_quota_dismissed']||null;
        spent=SECOND;
        allowanceNotice();
        out.afterChange=boxState();
        spent=FIRST;
        allowanceNotice();
        out.afterBack=boxState();
        process.stdout.write(JSON.stringify(out));
    """) % (json.dumps(first, ensure_ascii=False),
            json.dumps(second, ensure_ascii=False),
            helpers.group(1), notice.group(1))

    done = subprocess.run([node, "-e", harness], capture_output=True,
                          text=True, timeout=30)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def test_the_quota_notice_can_be_dismissed_for_the_session() -> None:
    """The box covered the composer and could not be closed.

    A dismissal is remembered by the sentence it hid, because the observer runs
    `allowanceNotice` again on every render and would otherwise put the same box
    straight back. The box stays `pointer-events:none` so it never blocks the
    page; only the ✕ names itself back in.
    """
    first = ["本席位的 deep_research 额度已用完（账号剩 0，本席位分到 0）"]
    second = ["本席位的 codex 额度已用完（账号剩 0，本席位分到 0）"]
    out = _run_allowance_notice(first, second)

    assert out["first"] is not None
    assert out["first"]["hasClose"] is True
    assert out["first"]["closeText"] == "✕"
    assert out["first"]["closeAria"], "✕ 没有可读的名字"
    assert out["first"]["text"] == first[0], "提示正文被改动了"
    assert "pointer-events:none" in out["first"]["boxStyle"], "盒子会挡住页面"
    assert "pointer-events:auto" in out["first"]["closeStyle"], "✕ 点不到"

    assert out["click"]["defaultPrevented"] is True
    assert out["afterClick"] is None, "点了 ✕ 盒子还在"
    assert out["afterRepeat"] is None, "重新注入把已关闭的提示又加回来了"
    assert json.loads(out["stored"]) == [first[0]], "关闭记录不是这一句"

    # A different sentence is a different notice: shown once, not suppressed by
    # the previous dismissal.
    assert out["afterChange"] is not None
    assert out["afterChange"]["text"] == second[0]
    assert "pointer-events:none" in out["afterChange"]["boxStyle"]

    # Going back to the dismissed sentence hides it again rather than reviving
    # the box the passenger already closed.
    assert out["afterBack"] is None
