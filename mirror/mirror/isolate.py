"""The one place that rewrites a response body for seat isolation.

Isolation has exactly one hard compromise in it, and this module is where that
compromise lives. The mirror's first principle is that it rewrites as little as
possible — every rewrite is a new way for an upstream change to break us — and
filtering a list response is a rewrite. It cannot be avoided while every seat
shares one account: upstream hands out the account's whole list, and the only
place that can make it shorter is here.

So it is confined to this file, driven by a table in `policy.py`, and it fails
in the direction that leaks nothing: a body it cannot parse is passed through
only when the caller already decided this path is not scoped, and a list it
cannot filter is refused rather than shown whole. A passenger seeing an error is
a bug; a passenger seeing another seat's conversations is the thing this exists
to prevent.

Filtering and claiming are the two halves:

  * **claim** — when new content is created, find out what upstream called it and
    write that down. The id arrives inside the send's own event stream
    (`"conversation_id":"…"`), which is why claiming needs a stream scanner
    rather than a response rewrite.
  * **filter** — when a list comes back, drop the items that are not the
    caller's and correct the count, so pagination does not promise rows the
    passenger will never see.
"""
from __future__ import annotations

import json
import logging
import re

log = logging.getLogger("mirror.isolate")

# How much of a stream to keep for the scanner. An id is ~40 bytes and the event
# carrying it is far larger, so this only has to be bigger than the gap between
# two chunks of the same event.
TAIL = 8192


class UnsafeList(ValueError):
    """The account collection cannot be safely interpreted."""


def filter_pins(raw: bytes, book, seat: str) -> bytes:
    """The pins endpoint nests conversation metadata in a top-level array."""
    rows = json.loads(raw)
    if not isinstance(rows, list):
        raise UnsafeList("unknown pins schema")
    kept = []
    for row in rows:
        item = row.get('item') if isinstance(row, dict) else None
        if (isinstance(item, dict) and isinstance(item.get('id'), str)
                and book.owns(item['id'], seat)):
            kept.append(row)
    return json.dumps(kept, separators=(',', ':'), ensure_ascii=False).encode()


def filter_list(raw: bytes, key: str, book, seat: str, on_seen=None) -> bytes:
    """Drop the items in a list response that do not belong to `seat`.

    The caller has already identified a scoped collection. Unknown envelopes
    are refused; malformed rows are dropped without exposing their contents.

    `on_seen` gets `{id: title}` for the items that are kept, and it is called
    **before** the "nothing to hide" early return: the sidebar a passenger sees
    is usually all theirs, so hanging the callback off the hiding branch would
    mean the titles are pushed only for people with something to hide. It is
    also the only place that has both the ids and the titles — the send stream
    knows the id and not the title, the sidebar knows both.
    """
    try:
        doc = json.loads(raw)
    except ValueError as exc:
        raise UnsafeList("invalid list JSON") from exc
    if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
        raise UnsafeList("unknown list schema")
    # Only the measured envelope is allowed. Extra collections in an error or
    # a new schema cannot become an unfiltered side channel.
    fields = ({"items", "total", "limit", "offset", "has_missing_conversations"}
              if key == "id" else {"items", "cursor"})
    if "cursor" in doc and doc["cursor"] is not None and not isinstance(doc["cursor"], str):
        raise UnsafeList("invalid cursor")
    if set(doc) - fields:
        raise UnsafeList("unknown list fields")
    if any(not isinstance(doc[k], int) or isinstance(doc[k], bool)
           for k in ("total", "limit", "offset") if k in doc):
        raise UnsafeList("invalid pagination")
    if "has_missing_conversations" in doc and not isinstance(doc["has_missing_conversations"], bool):
        raise UnsafeList("invalid pagination")

    items = doc["items"]
    kept = [item for item in items
            if isinstance(item, dict) and isinstance(item.get(key), str)
            and item[key] and book.owns(item[key], seat)]
    if on_seen is not None:
        on_seen({str(item.get(key, "")): str(item.get("title", ""))
                 for item in kept if isinstance(item, dict)})
    hidden = len(items) - len(kept)
    if not hidden:
        return raw

    doc["items"] = kept
    # `total` is the account's count. Left alone it tells the passenger how much
    # they are not being shown, and the sidebar uses it to decide whether to ask
    # for another page.
    if isinstance(doc.get("total"), int):
        doc["total"] = max(0, doc["total"] - hidden)
    log.info("seat %s: hid %d of %d items on a scoped list", seat, hidden, len(items))
    return json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode()


def _path_value(obj: object, path: str) -> object:
    """The value at a dotted path, or None when the path does not exist.

    The Work collections do not put their content id at the top of the item:
    measured, a project list item is `{"gizmo": {"gizmo": {"id": …}}}`. A
    dotted path names the leaf without inventing a second document shape.
    """
    current = obj
    for part in path.split("."):
        if not isinstance(current, dict):
            return None
        current = current.get(part)
    return current


def _empty_list() -> bytes:
    """The one answer for a scoped list we cannot interpret.

    An empty list rather than the original body: for this rule, passing the
    original through is handing over every seat's rows. The envelope is kept
    minimal on purpose — there is nothing trustworthy to carry over from a body
    that failed to parse.
    """
    return b'{"items":[]}'


def filter_items(raw: bytes, keys: tuple[str, ...], book, seat: str,
                 where: str = "") -> bytes:
    """Drop the items in an account-level collection that are not `seat`'s.

    The Work collections are **account-level**: projects, automations and the
    file library are one list for the whole account, and upstream has no seat
    identity at all (measured: a project's `author.user_id` and a file's
    `created_by` are the account user). So the division happens here, from the
    ids this mirror claimed when each item was born.

    An item is kept when **any** of its `keys` names a piece of content this
    seat owns. The fallbacks exist because not every item is born through a
    claimable response: an automation carries its `conversation_id`, and a
    library file may have been produced by a conversation rather than uploaded
    (`origination_thread_id` / `origination_message_id`).

    **Fails closed.** A body that is not the measured envelope, or does not
    parse at all, becomes an empty list and one log line naming the route and
    seat — never the original bytes. A passenger seeing an empty list is a bug;
    a passenger seeing another seat's project is the thing this exists to
    prevent.

    The owner is exempt: every unclaimed item belongs to the account's owner
    seat by construction, so the owner's view is the account's view.
    """
    try:
        doc = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        log.warning("scoped list unreadable on %s for seat %s; returning empty",
                    where or "?", seat)
        return _empty_list()
    if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
        log.warning("scoped list unknown schema on %s for seat %s; returning empty",
                    where or "?", seat)
        return _empty_list()
    items = doc["items"]
    if seat == "owner":
        return raw
    kept = [item for item in items
            if isinstance(item, dict)
            and any(isinstance(value, str) and value and book.owns(value, seat)
                    for value in (_path_value(item, key) for key in keys))]
    hidden = len(items) - len(kept)
    if not hidden:
        return raw
    doc["items"] = kept
    # `total` is the account's count. Left alone it tells the passenger how much
    # they are not being shown, and the sidebar uses it to decide whether to
    # ask for another page.
    if isinstance(doc.get("total"), int):
        doc["total"] = max(0, doc["total"] - hidden)
    log.info("seat %s: hid %d of %d items on %s", seat, hidden, len(items),
             where or "?")
    return json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode()


def claim_json(raw: bytes, paths: tuple[str, ...], seat: str, book,
               where: str = "") -> int:
    """Claim the ids a creation response names, at their measured dotted paths.

    The project create response is `{"resource": {"gizmo": {"gizmo": {"id": …}}}}`
    and an automation's is a flat object carrying `id` and `conversation_id`.
    Both are ordinary JSON bodies rather than streams, so the claim is a parse
    rather than a scan.

    Unreadable JSON claims nothing — which leaves the new item unclaimed, and
    therefore the owner's, and therefore invisible to the passenger who created
    it. Lost, not leaked, which is the direction every failure here takes.
    """
    try:
        doc = json.loads(raw)
    except (ValueError, UnicodeDecodeError):
        log.warning("create response unreadable on %s for seat %s; nothing claimed",
                    where or "?", seat)
        return 0
    claimed = 0
    for path in paths:
        value = _path_value(doc, path)
        if isinstance(value, str) and value and book.claim(value, seat):
            claimed += 1
    if claimed:
        log.info("seat %s claimed %d ids on %s", seat, claimed, where or "?")
    return claimed


def empty_for_others(raw: bytes, seat: str, key: str, where: str = "") -> bytes:
    """Strip an account-level collection for anybody but the owner.

    The collection belongs to the account, so there is no per-item attribution to
    do — for a passenger the whole thing is empty. The rest of the document is
    carried over, because the caller is reading fields it expects to find.

    `key` may be a **dotted path**, because in some bodies the collection is
    nested: measured, `apps/sources_dropdown` carries it at
    `entities.access_sources`. Pointing at that leaf rather than at `entities`
    keeps every other field of the document exactly as the caller expects to
    read it — the shape stays, the account's content goes.

    The value may be a list or a mapping. Both are collections; emptying either
    says the same thing, and which one it is belongs to upstream's shape rather
    than to this rule.

    A body that cannot be parsed is refused rather than passed through: for this
    rule, passing it through is handing over the owner's list.
    """
    if seat == "owner":
        return raw
    try:
        doc = json.loads(raw)
    except ValueError as exc:
        raise ValueError("account-level list not parseable") from exc
    if not isinstance(doc, dict):
        raise ValueError("account-level list not an object")
    parts = key.split(".")
    holder, path = doc, []
    for part in parts[:-1]:
        path.append(part)
        holder = holder.get(part) if isinstance(holder, dict) else None
        if holder is None:
            raise ValueError(f"account-level path {'.'.join(path)!r} missing; "
                             f"saw {sorted(doc)[:8]}")
    leaf = parts[-1]
    value = holder.get(leaf) if isinstance(holder, dict) else None
    if isinstance(value, list):
        holder[leaf] = []
    elif isinstance(value, dict):
        holder[leaf] = {}
    else:
        # The collection is somewhere we did not expect — `plugins`, not `items`,
        # or `links`, not `items` — and an empty body is the only safe answer for
        # a collection whose shape we cannot name. **The keys go in the message**:
        # a refusal that does not say what it saw cannot be diagnosed without
        # reproducing the whole call, and the last one of these cost an hour of
        # guessing at paths that turned out not to exist.
        raise ValueError(f"account-level list has no {key!r}; saw {sorted(holder)[:8]}")
    if isinstance(doc.get("total"), int):
        doc["total"] = 0
    # 路径也记：只记键名的话，「哪一条接口被清空了」在日志里查不出来——而
    # 2026-10-16 恰好需要知道这个（要确认那几条 `items` 是认识的那几条）。
    log.info("seat %s: emptied account-level %s on %s", seat, key, where or "?")
    return json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode()


def apply_share(raw: bytes, field: str, board: dict) -> bytes:
    """Show a seat its own allowance instead of the account's.

    The same numbers the mirror refuses on, handed to the interface, so a seat
    that is out sees that it is out — and so the page stops offering a feature
    the next request would be refused for. Two views of one number that disagree
    is the bug this avoids.
    """
    try:
        doc = json.loads(raw)
    except ValueError:
        return raw
    rows = doc.get(field) if isinstance(doc, dict) else None
    if not isinstance(rows, list):
        return raw
    changed = False
    for row in rows:
        if not isinstance(row, dict):
            continue
        mine = board.get(str(row.get("feature_name")))
        if mine is not None and row.get("remaining") != mine["left"]:
            row["remaining"] = mine["left"]
            changed = True
    if not changed:
        return raw
    return json.dumps(doc, separators=(",", ":"), ensure_ascii=False).encode()


def trim_fields(raw: bytes, keep: tuple[str, ...], seat: str) -> bytes:
    """Hand a passenger the part of an account-level record its interface needs.

    The subscription record carries the owner's renewal dates, currency and
    discounts. The interface needs to know there is a subscription and what it
    is called, and nothing else — so that is what it gets.

    The container is named rather than guessed at: `entitlement` is the measured
    shape of this response, and a document without it is left alone rather than
    emptied, because a body we do not recognise is a body we should not be
    inventing a replacement for.
    """
    if seat == "owner":
        return raw
    try:
        doc = json.loads(raw)
    except ValueError:
        return raw
    entitlement = doc.get("entitlement") if isinstance(doc, dict) else None
    if not isinstance(entitlement, dict):
        return raw
    kept = {name: entitlement[name] for name in keep if name in entitlement}
    log.info("seat %s: trimmed a subscription to %d fields", seat, len(kept))
    return json.dumps({"entitlement": kept}, separators=(",", ":"),
                      ensure_ascii=False).encode()


# ---------------------------------------------------------------------------
# Server-rendered data.
#
# Measured on 2026-10-14, and found by walking the real thing: a passenger who
# had never sent a message opened the chat to a sidebar of 15 owner
# conversations, while every API call came back filtered. Upstream serves two
# frontend builds. One loads the sidebar over `/backend-api/conversations`,
# which is filtered. The other server-renders it: the document, and every
# route's `.data`, carry the account's history inline as React Router's
# turbo-stream (`sidebarHistory` -> `{items,total,limit,offset}`), and
# `/c/<id>.data` carries the whole conversation. Which build a request gets is
# upstream's choice. It was the first document after every restart of this
# process, and nothing says it stays that way.
#
# The format is a flat array of values, one per line, with objects written as
# `{"_<key index>": <value index>}` and every string stored once and referenced
# by index from anywhere later in the stream. So a dropped conversation cannot
# be cut out of the text. Its entry is removed from the list that names it, and
# every value nothing references any more is overwritten in place. Indices do
# not move, so everything still referenced stays valid. A title shared with
# something still shown is still referenced, so it stays.
# ---------------------------------------------------------------------------

# One `enqueue("…")` per chunk of the stream, inlined in the document.
_ENQUEUE = re.compile(rb'streamController\.enqueue\(("(?:[^"\\]|\\.)*")\)')
# A deferred value settling: `P<id>:` resolved, `E<id>:` rejected.
_LINE_HEAD = re.compile(r"^[PE]\d+:")
# Tagged values whose arguments are data, not references (Date, URL, BigInt,
# RegExp, Symbol, Error). `P` names a deferred id, which is not an index either.
_LITERAL_TAGS = frozenset("DUBRYEP")


def is_loader(content_type: str) -> bool:
    """A route's `.data`: the same stream the document inlines, on its own."""
    return (content_type or "").split(";", 1)[0].strip().lower() == "text/x-script"


def filter_loader(raw: bytes, book, seat: str, html: bool) -> bytes:
    """Drop the conversations in server-rendered data that are not `seat`'s.

    Raises ValueError when a conversation that is not the seat's is reachable
    anywhere outside a list this function knows how to shorten. That is the
    shape nobody has measured yet, and handing it over whole is the leak.
    """
    if seat == "owner" or not _mentions_records(raw, html):
        return raw
    try:
        return _filter_loader(raw, book, seat, html)
    except ValueError:
        raise
    except Exception as error:                        # noqa: BLE001
        # Any other surprise is a shape nobody measured. Refused, not passed.
        raise ValueError(f"unreadable server-rendered data: {error!r}") from error


def _mentions_records(raw: bytes, html: bool) -> bool:
    """Whether there is a conversation record in here at all.

    Every one carries `current_node`; measured, the build that loads the sidebar
    over the API has none in its document. Looked for in the reassembled stream,
    because the inlined chunks can split the word in two.
    """
    if not html:
        return b"current_node" in raw
    return "current_node" in "".join(json.loads(m.group(1)) for m in _ENQUEUE.finditer(raw))


def _filter_loader(raw: bytes, book, seat: str, html: bool) -> bytes:
    if not html:
        text, hidden = _filter_stream(raw.decode("utf-8"), book, seat)
        return raw if text is None else _checked(text.encode("utf-8"), hidden)

    found = list(_ENQUEUE.finditer(raw))
    text, hidden = _filter_stream("".join(json.loads(m.group(1)) for m in found),
                                  book, seat)
    if text is None:
        return raw
    # All of it goes back in the first chunk and the rest are emptied: the
    # boundaries between chunks need not fall between lines, and the document
    # is already whole by the time anything here runs.
    literal = (json.dumps(text, ensure_ascii=False).replace("<", "\\u003c")
               .replace("\u2028", "\\u2028").replace("\u2029", "\\u2029")).encode()
    out, last = [], 0
    for n, match in enumerate(found):
        out += [raw[last:match.start(1)], literal if n == 0 else b'""']
        last = match.end(1)
    out.append(raw[last:])
    return _checked(b"".join(out), hidden)


def _checked(out: bytes, hidden: set[str]) -> bytes:
    """The rewrite, if no hidden conversation's id is left anywhere in it.

    The last word, and a blunt one: whatever the walk above missed, an id that
    is still in the bytes is still somewhere the page can read it.
    """
    if any(cid.encode() in out for cid in hidden):
        raise ValueError("a hidden conversation is still in the body")
    return out


def _filter_stream(text: str, book, seat: str) -> tuple[str | None, set[str]]:
    """The rewritten stream and the ids it hid; None when nothing had to change."""
    lines = text.split("\n")
    values: list = []
    spans: list[tuple[int, str, int, int]] = []       # line, head, start, length
    for n, line in enumerate(lines):
        if not line:
            continue
        head = _LINE_HEAD.match(line)
        body = json.loads(line[head.end():] if head else line)
        if isinstance(body, list):
            spans.append((n, head.group(0) if head else "", len(values), len(body)))
            values.extend(body)
        elif not isinstance(body, int):
            raise ValueError("unrecognised stream line")

    def fields(obj: dict) -> dict:
        return {values[int(k[1:])]: ref for k, ref in obj.items()
                if 0 <= int(k[1:]) < len(values)}

    gone: set[str] = set()

    def foreign(ref) -> bool:
        """Whether `ref` is a conversation that is not this seat's."""
        if not isinstance(ref, int) or not 0 <= ref < len(values):
            return False
        obj = values[ref]
        if not isinstance(obj, dict):
            return False
        named = fields(obj)
        if "current_node" not in named:
            return False
        at = named.get("conversation_id", named.get("id"))
        cid = values[at] if isinstance(at, int) and 0 <= at < len(values) else None
        if isinstance(cid, str) and book.owns(cid, seat):
            return False
        if isinstance(cid, str):
            gone.add(cid)
        return True

    totals = []                                        # (object, key ref, new total)
    hidden = 0
    for at, obj in enumerate(values):
        if not isinstance(obj, dict):
            continue
        named = fields(obj)
        items = named.get("items")
        if not isinstance(items, int) or not 0 <= items < len(values):
            continue
        listed = values[items]
        if not isinstance(listed, list) or (listed and isinstance(listed[0], str)):
            continue
        kept = [ref for ref in listed if not foreign(ref)]
        if len(kept) == len(listed):
            continue
        values[items] = kept
        hidden += len(listed) - len(kept)
        total = named.get("total")
        if isinstance(total, int) and 0 <= total < len(values) \
                and isinstance(values[total], int):
            key = next(k for k, ref in obj.items() if ref == total
                       and values[int(k[1:])] == "total")
            totals.append((at, key, max(0, values[total] - (len(listed) - len(kept)))))

    reachable = _reachable(values, [start for _, _, start, _ in spans])
    if any(foreign(ref) for ref in reachable):
        raise ValueError("a conversation outside any list")
    if not hidden:
        return None, set()

    free = sorted(set(range(len(values))) - reachable)
    for at, key, count in totals:
        # The count gets a slot of its own, because numbers are stored once and
        # the old one may be some other field's too. Any slot nothing references
        # will do, as long as it exists by the time the object's line is read.
        end = next(start + length for _, _, start, length in spans
                   if start <= at < start + length)
        slot = next((s for s in free if s < end), None)
        if slot is not None:
            free.remove(slot)
            values[slot] = count
            values[at][key] = slot
    for slot in free:
        values[slot] = None

    for n, head, start, length in spans:
        lines[n] = head + json.dumps(values[start:start + length],
                                     separators=(",", ":"), ensure_ascii=False)
    log.info("seat %s: hid %d server-rendered conversations", seat, hidden)
    return "\n".join(lines), gone


def _reachable(values: list, roots: list[int]) -> set[int]:
    """Every index the decoder can reach from the start of some line."""
    seen: set[int] = set()
    stack = list(roots)
    while stack:
        at = stack.pop()
        if not isinstance(at, int) or isinstance(at, bool) or not 0 <= at < len(values) \
                or at in seen:
            continue
        seen.add(at)
        value = values[at]
        if isinstance(value, dict):
            for key, ref in value.items():
                stack += [int(key[1:]), ref]
        elif isinstance(value, list) and value and isinstance(value[0], str):
            if value[0] == "N" and len(value) > 1 and isinstance(value[1], dict):
                for key, ref in value[1].items():
                    stack += [int(key[1:]), ref]
            elif value[0] not in _LITERAL_TAGS:
                stack += value[1:]                     # Z, S, M, and plugin types
        elif isinstance(value, list):
            stack += value
    return seen


class ClaimScanner:
    """Watches a send's event stream for the id upstream gives the new content.

    Measured: a new conversation's id is not in the request — the client sends
    `conversation_id: null` and invents a local one of its own — and it is not in
    `conversation/init`, whose response is entitlements and limits. It arrives
    once, inside the send stream:

        data: {"p":"","o":"add","v":{…},"conversation_id":"6acc3637-…"}

    which is the only moment anybody learns it, and therefore the only moment it
    can be claimed.
    """

    def __init__(self, key: str, seat: str, book) -> None:
        self._name = f'"{key}"'.encode()
        self._seat = seat
        self._book = book
        self._tail = b""
        # How many ids this stream has actually claimed. The caller needs it
        # because a claim is the one moment the account's view changes for a
        # seat — and anything cached from a moment ago is now wrong.
        self.claimed = 0

    def feed(self, chunk: bytes) -> None:
        if self._seat == "owner":
            return                       # the owner owns by default; nothing to write
        buf = self._tail + chunk
        start = 0
        while True:
            at = buf.find(self._name, start)
            if at < 0:
                break
            # Whitespace is skipped rather than assumed away: the live stream
            # sends `"conversation_id":"…"` with no space, and that is not a
            # guarantee about tomorrow.
            colon = buf.find(b":", at + len(self._name))
            if colon < 0:
                break
            begin = colon + 1
            while begin < len(buf) and buf[begin:begin + 1].isspace():
                begin += 1
            if begin >= len(buf):
                break                        # split across chunks; the tail keeps it
            end = buf.find(b'"', begin + 1)
            if end < 0:
                break
            value = buf[begin + 1:end].decode("utf-8", "replace")
            if value and self._book.claim(value, self._seat):
                self.claimed += 1
            start = end + 1
        self._tail = buf[-TAIL:]
