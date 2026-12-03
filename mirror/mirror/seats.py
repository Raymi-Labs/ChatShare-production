"""Who is asking, and what belongs to them.

There is more than one upstream account now, and none of them has any idea that
more than one person uses it. Nothing in a conversation says who made it. So
ownership cannot be read from upstream — it has to be *written down here*, at
the moment the thing is created, by the only component that sees the creation:
this one.

**Everything here is keyed by (account, seat), not by seat.** Seat numbers are
scoped to an account — every account has its own `seat-1` — so a ledger that
only knew seat numbers would hand one account's conversations to a passenger on
a different account the moment two of them used the same seat number. That is
not a corner case; it is the normal case, and it is the whole reason for the
second half of every key in this file.

Two decisions worth stating plainly, because both are choices rather than
facts:

**Unclaimed content belongs to the owner seat of its account.** Each account
has a history that predates this file — the owner's own conversations, and
everything created before anybody was counting. Defaulting those to "nobody"
would make the owner open their own account and find it empty. Defaulting them
to the owner is both truer and kinder, and it means a missing or empty ledger
degrades to the old behaviour rather than to a blank screen.

**A browser with no pass is nobody.** It used to be the owner, which was right
while the only visitor was the person holding the account. Measured on
2026-10-14, after the domain went public: a clean browser with no cookie opened
`v3mvp.chatshare.tv` to a working composer and the owner's 26 conversations.
Now a seat is a *pass* — a cookie this process signs at `/enter`, after the
carpool site has named the seat over a connection the browser is not part of —
and anything else is refused. The owner is a seat like any other: reachable
only with a pass that says so.

A pass also carries **when it stops**, and the ledger remembers **when each
seat last changed hands**. A signature alone is not enough. A pass for seat-2
stays validly signed after seat-2 is resold, so without those two facts the
previous occupant would keep reading the next buyer's conversations — the leak
eviction exists to prevent, through the other door.

The ledger is a file rather than memory because losing it is not a restart
problem, it is a *leak*: every conversation would fall back to the owner seat
and be visible to everyone at once.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("mirror.seats")

# The cookie a passenger carries. Named with the same prefix as everything else
# this process owns, because upstream has never heard of it.
COOKIE = "__chatshare_seat"

# The account's own seat. Everything not claimed by a passenger is this one's.
OWNER = "owner"

# Seat names come from a cookie, which is attacker-controlled, and they are
# written into a file and into log lines. Anything outside this shape is treated
# as no seat at all rather than being sanitised into something plausible.
_SEAT_OK = re.compile(r"^[A-Za-z0-9_-]{1,32}$")

# Account ids come from the carpool site's answer and are written into a file
# name and into a cookie. Same treatment: outside this shape is not an account.
_ACCOUNT_OK = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

# A pass: `<account>.<seat>.<issued, ms>.<expires, s>.<mac>`. ASCII digits
# spelled out, because `\d` also matches digits from other scripts and `int()`
# would then have to be trusted with them.
#
# **The account is in it because a seat number is not unique any more.** Every
# account has its own seat-1, so "seat-1" alone does not say whose conversations
# come back. It also means a pass cannot be replayed onto a different account by
# anyone who can write a cookie: the account is inside the signature.
_PASS = re.compile(
    r"^([A-Za-z0-9_-]{1,64})\.([A-Za-z0-9_-]{1,32})(?:\.(b-[0-9]+)(?:\.g-([A-Za-z0-9_-]{1,128}))?)?\.([0-9]{1,16})\.([0-9]{1,12})"
    r"\.([A-Za-z0-9_-]{24})$")

# The longest a pass lives, whatever the entitlement says. The same thirty days
# the carpool site keeps a login for: shorter would sign people out of the chat
# while the site still knows them.
PASS_DAYS = 30


@dataclass(frozen=True)
class Pass:
    """Who a pass opens: one seat on one account."""

    account_id: str
    seat: str
    binding_id: str = ""
    grant_id: str = ""

    @property
    def scope(self) -> str:
        return self.seat + ("@" + self.binding_id if self.binding_id else "")


def valid_seat(value: str | None) -> str | None:
    """`value` if it has the shape of a seat name, else None."""
    if value and _SEAT_OK.match(value):
        return value
    return None


def valid_account(value: str | None) -> str | None:
    """`value` if it has the shape of an upstream account id, else None."""
    if value and _ACCOUNT_OK.match(value):
        return value
    return None


def pass_key(secret: str) -> bytes:
    """The key passes are signed with.

    Derived rather than used as-is, so one shared secret can authenticate the
    call to the carpool site and sign cookies without either standing in for the
    other. No secret is the local shape: a key for this process only, so passes
    stop working at a restart. That is fine for a walk on a laptop, and never
    production, where the compose file always provides one.
    """
    if not secret:
        return _LOCAL_KEY
    return hmac.new(secret.encode(), b"chatshare/seat-pass/v1", hashlib.sha256).digest()


# See `pass_key`. One per process rather than one per call, so a tool running in
# the same process (`smoke.py`) can sign a pass the app will accept.
_LOCAL_KEY = secrets.token_bytes(32)


def _mac(key: bytes, body: str) -> str:
    digest = hmac.new(key, body.encode(), hashlib.sha256).digest()[:18]
    return base64.urlsafe_b64encode(digest).decode()


def issue_pass(key: bytes, account_id: str, seat: str, ends_at: float,
               now: float | None = None, *, binding_id: str = "", grant_id: str = "") -> tuple[str, int]:
    """A pass for `seat` on `account_id`, good until `ends_at` or `PASS_DAYS`.

    Returns the cookie value and its max-age in seconds. Issued time is in
    milliseconds so it can be ordered against a release in the same second.
    """
    now = time.time() if now is None else now
    expires = int(min(ends_at, now + PASS_DAYS * 86400))
    if binding_id and not re.fullmatch(r"b-[0-9]+", binding_id):
        raise ValueError("invalid binding")
    identity = f"{account_id}.{seat}" + (f".{binding_id}" if binding_id else "")
    if grant_id:
        if not binding_id or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", grant_id):
            raise ValueError("invalid grant")
        identity += f".g-{grant_id}"
    body = f"{identity}.{int(now * 1000)}.{expires}"
    return f"{body}.{_mac(key, body)}", max(0, expires - int(now))


def read_pass(key: bytes, value: str | None, book_of=None, now: float | None = None) -> Pass | None:
    """The account and seat a pass names, or None when it is not one we honour.

    `book_of` maps an account id to that account's ownership ledger, which is
    what answers "has this seat changed hands since this pass was issued". It is
    a lookup rather than a `SeatBook` because the ledger is per account and the
    account is inside the pass — this is the one place that knows both.

    None for every reason alike — malformed, forged, expired, or issued before
    the seat last changed hands. The caller refuses all of them the same way.

    **The release is checked against the account in the pass, not globally.**
    Releases used to be a flat `seat -> moment` map, which was right while there
    was one account. With several, releasing `seat-1` on one account would have
    retired `seat-1` on every other one — the innocent passengers on those cars
    signed out for no reason, and no test would have noticed because the symptom
    is "everybody has to click again".
    """
    match = _PASS.match(value or "")
    if match is None:
        return None
    account_id, seat, binding_id, grant_id, issued, expires, mac = match.groups()
    if not hmac.compare_digest(mac, _mac(key, (value or "").rsplit(".", 1)[0])):
        return None
    if int(expires) <= (time.time() if now is None else now):
        return None
    if book_of is not None and not binding_id and int(issued) <= book_of(account_id).released_at(seat):
        return None
    if book_of is not None and not book_of(account_id).current(seat, binding_id or ""):
        return None
    return Pass(account_id=account_id, seat=seat, binding_id=binding_id or "", grant_id=grant_id or "")


class SeatBook:
    """Which seat each piece of content belongs to."""

    def __init__(self, path: str, on_claim=None) -> None:
        # Called with (seat, content_id) after a claim lands here. Synchronous on
        # purpose: claims happen inside a stream, where there is no await to be
        # had. The caller hands it a queue (see `ledger_sync`), not a request.
        self._on_claim = on_claim
        self._path = Path(path) if path else None
        self._lock = threading.RLock()
        self._owned: dict[str, str] = {}
        self._sidebar: dict[str, dict] = {}
        self._research: list[dict] = []
        # When each seat last changed hands, in milliseconds. A pass issued at or
        # before this belongs to the previous occupant.
        self._released: dict[str, int] = {}
        self._bindings: dict[str, str] = {}
        self._load()

    def _load(self) -> None:
        if self._path is None or not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text())
            if isinstance(raw, dict) and isinstance(raw.get("owned"), dict):
                owned, released = raw["owned"], raw.get("released") or {}
            elif isinstance(raw, dict):
                # The first format: the ownership map on its own, no releases.
                owned, released = raw, {}
            else:
                return
            self._research = raw.get("research", []) if isinstance(raw.get("research"), list) else []
            from .sidebar import meta
            sidebar = raw.get('sidebar')
            self._sidebar = {cid: {**meta(row), **{k: row[k] for k in ('is_visible', 'is_archived', 'detail_missing')
                                                   if type(row.get(k)) is bool}}
                             for cid, row in (sidebar.items() if isinstance(sidebar, dict) else ())
                             if isinstance(row, dict) and cid in owned}
            self._bindings = {str(k): str(v) for k, v in raw.get("bindings", {}).items()}
            self._owned = {str(k): str(v) for k, v in owned.items()}
            self._released = {str(k): v for k, v in released.items()
                              if isinstance(v, int)}
            log.info("seat ledger: %d owned items, %d releases",
                     len(self._owned), len(self._released))
        except Exception as exc:                      # noqa: BLE001
            # A corrupt ledger must not take the mirror down. Continuing with an
            # empty one means every passenger's own history reads as the owner's
            # and drops out of their view — lost, not leaked, since nobody is
            # the owner without a pass that says so.
            log.warning("seat ledger unreadable (%s); starting empty", exc)

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            # Written whole and renamed, so a crash mid-write cannot leave a
            # half-file that the next start would read as "nothing is owned".
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"owned": self._owned, "released": self._released, "bindings": self._bindings, "research": self._research, "sidebar": self._sidebar},
                                      ensure_ascii=False))
            tmp.replace(self._path)
        except Exception as exc:                      # noqa: BLE001
            log.warning("seat ledger not saved (%s)", type(exc).__name__)
            raise

    def bind(self, seat: str, binding_id: str) -> None:
        if not re.fullmatch(r"b-[0-9]+", binding_id):
            raise ValueError("invalid binding")
        with self._lock:
            self._bindings[seat] = binding_id
            self._save()

    def current(self, seat: str, binding_id: str) -> bool:
        with self._lock:
            return self._bindings.get(seat, "") == binding_id

    def scoped(self, seat: str, binding_id: str, *, account_wide: bool = False):
        return BoundBook(self, seat, binding_id, account_wide=account_wide)

    def owner_of(self, content_id: str) -> str:
        with self._lock:
            return self._owned.get(content_id, OWNER)

    def released_at(self, seat: str) -> int:
        """When `seat` last changed hands, in ms; 0 when it never has."""
        with self._lock:
            return self._released.get(seat, 0)

    def owns(self, content_id: str, seat: str) -> bool:
        if seat == OWNER:
            return True
        owner = self.owner_of(content_id)
        return owner == seat

    def claim(self, content_id: str, seat: str) -> bool:
        """Record `content_id` as this seat's, unless somebody already has it.

        Returns whether the claim was made. The first claim wins: a conversation
        is created inside exactly one send, and that send belongs to exactly one
        seat — so a second claim is either a retry or a different seat reaching
        for something that is not theirs, and neither should move it.
        """
        if not content_id or seat == OWNER:
            # The owner owns by default; recording it would only add rows that
            # say what the default already says.
            return False
        with self._lock:
            if content_id in self._owned:
                return False
            if self._on_claim is not None:
                self._on_claim(seat, content_id)
            self._owned[content_id] = seat
            try:
                self._save()
            except OSError:
                self._owned.pop(content_id, None)
                raise
        log.info("seat %s claimed %s", seat, content_id)
        return True

    def merge(self, owned: dict[str, str], released: dict[str, int] | None = None,
              bindings: dict[str, str] | None = None) -> int:
        """Adopt claims we do not already have. Returns how many were added.

        Existing binding ownership never moves. A legacy seat-only claim may
        acquire its binding only when the authenticated business snapshot proves
        the resource belongs to that seat's current user and binding. An absent
        proof leaves the legacy claim inaccessible to passengers.

        **The releases come with it, and a missing release is worse than a
        missing claim.** A release is what retires the previous occupant's pass:
        rebuild the claims without it and the pass for a seat that has changed
        hands becomes valid again — the previous occupant reads the new buyer's
        conversations, which is the leak all of this exists to prevent. Later of
        the two wins, because a release that happened is a fact.
        """
        added = 0
        with self._lock:
            if bindings is not None:
                # A complete authoritative snapshot; absent seats are revoked.
                self._bindings = dict(bindings)
            for content_id, seat in owned.items():
                previous = self._owned.get(content_id)
                plain, sep, binding = str(seat).partition("@")
                # `owned` is the authenticated business snapshot: its query
                # joins conversation.user_id to the current binding's user.
                proven_legacy = (sep and bindings is not None
                    and bindings.get(plain) == binding and previous == plain)
                if content_id and seat and (previous is None or proven_legacy):
                    self._owned[str(content_id)] = str(seat)
                    added += 1
            for seat, at in (released or {}).items():
                if int(at) > self._released.get(str(seat), 0):
                    self._released[str(seat)] = int(at)
            if added or released or bindings is not None:
                self._save()
        if added:
            log.info("ledger merged: %d claims adopted from the pool", added)
        return added

    def evict(self, seat: str, binding_id: str = "") -> int:
        """Forget everything this seat owns. Returns how many items were dropped.

        Called when a seat is sold to somebody new. Without it the ledger still
        maps the previous occupant's conversations to that seat number, and the
        new passenger opens the chat to find a stranger's history — measured on
        the real deployment, which is why this exists.

        **Content is forgotten, not deleted.** The conversations stay in the
        account; they just stop being claimed, which makes them the owner's
        again by the default every unclaimed thing already follows. That is the
        conservative direction: a passenger never inherits them, and the account
        holder can still find them.

        The owner seat cannot be evicted. It is not a seat that gets sold, and
        "everything unclaimed" is not a set this method could drop anyway.

        **The release time is written even when nothing was owned.** It is what
        retires the previous occupant's pass (`read_pass`), and a passenger who
        never sent a message still holds one.
        """
        if seat == OWNER:
            return 0
        with self._lock:
            if binding_id and self._bindings.get(seat) != binding_id:
                return 0
            scope = seat + ("@" + binding_id if binding_id else "")
            doomed = [key for key, value in self._owned.items() if value == scope]
            self._bindings.pop(seat, None)
            for key in doomed:
                del self._owned[key]
                self._sidebar.pop(key, None)
            self._released[seat] = int(time.time() * 1000)
            self._save()
        if doomed:
            log.info("seat %s evicted: %d items returned to the owner",
                     seat, len(doomed))
        return len(doomed)


class BoundBook:
    """An immutable request binding; late streams cannot claim for its successor."""
    def __init__(self, book: SeatBook, seat: str, binding_id: str, *, account_wide: bool = False):
        self.book, self.seat, self.binding_id = book, seat, binding_id
        self.account_wide = account_wide
        self.scope = seat + ("@" + binding_id if binding_id else "")

    def sidebar_rows(self):
        from .sidebar import CID
        with self.book._lock:
            if not self.book.current(self.seat, self.binding_id):
                return None
            return [(cid, dict(self.book._sidebar.get(cid, {})))
                    for cid, owner in reversed(self.book._owned.items())
                    if owner == self.scope and CID.fullmatch(cid)]

    def remember_sidebar(self, rows):
        from .sidebar import CID
        with self.book._lock:
            if not self.book.current(self.seat, self.binding_id):
                return
            changed = {}
            for cid, meta in rows:
                if (not isinstance(cid, str) or not CID.fullmatch(cid)
                        or self.book._owned.get(cid) != self.scope or not meta):
                    continue
                existing = self.book._sidebar.get(cid, {})
                updated = {**existing, **meta}
                if updated.get('detail_missing') is False:
                    updated.pop('detail_missing')
                if updated != existing:
                    changed[cid] = updated
            if changed:
                before = {cid: self.book._sidebar.get(cid) for cid in changed}
                self.book._sidebar.update(changed)
                try:
                    self.book._save()
                except OSError:
                    for cid, row in before.items():
                        if row is None:
                            self.book._sidebar.pop(cid, None)
                        else:
                            self.book._sidebar[cid] = row
                    raise

    def owns(self, content_id: str, seat: str) -> bool:
        with self.book._lock:
            if seat != self.seat or not self.book.current(seat, self.binding_id):
                return False
            if self.account_wide and content_id:
                # 共享账号里，签名文件 URL 可以比凭据活得更久、也能跨账号流传。
                # 只有**在本账号取得过证据**的文件才放行——上传能力是私有写入，
                # 不是共享对话数据。缺这一支时，一个泄漏的签名 URL 在换过账号
                # 的席位上也读得到字节（公益侧 2026-11 修过，本次移植）。
                # 移植自 public mirror-mvp seats.py:427-441。
                if content_id.startswith(("file-", "file_", "generated-library:")):
                    return content_id in self.book._owned
                if not content_id.startswith("upload:"):
                    return True
            return self.book.owns(content_id, self.scope)

    def knows(self, content_id, seat):
        """Signed storage IDs need account-local evidence even in shared mode.

        Ported from the public-benefit mirror. A leaked file id must not become
        readable just because the account observed some other file.
        """
        with self.book._lock:
            return (seat == self.seat and self.book.current(seat, self.binding_id)
                    and content_id in self.book._owned and self.owns(content_id, seat))

    def claim(self, content_id: str, seat: str) -> bool:
        with self.book._lock:
            if seat != self.seat or not self.book.current(seat, self.binding_id):
                return False
            return self.book.claim(content_id, self.scope)


    def research_relations(self, seat):
        with self.book._lock:
            if seat != self.seat or not self.book.current(seat, self.binding_id):
                return []
            return [dict(r, reports=list(r['reports'])) for r in self.book._research
                    if r.get('scope') == self.scope and self.owns(r['conversation'], seat)]

    def record_research(self, seat, conversation, tool, session, *, report=''):
        from .research import identifier
        with self.book._lock:
            if not all(identifier(v) for v in (conversation, tool, session)) or not self.owns(conversation, seat):
                return False
            existing = next((r for r in self.book._research
                             if r['tool'] == tool or r['session'] == session), None)
            if existing and (existing['scope'], existing['conversation'], existing['tool'], existing['session']) != (self.scope, conversation, tool, session):
                return False
            # Report reads only extend an already trusted creation; they do not create it.
            if report and (not existing or not identifier(report) or any(
                    report in r['reports'] and r is not existing for r in self.book._research)):
                return False
            previous = list(self.book._research)
            row = dict(existing) if existing else dict(scope=self.scope, conversation=conversation, tool=tool, session=session, reports=[])
            row['reports'] = list(row['reports'])
            if report and report not in row['reports']:
                row['reports'].append(report)
            self.book._research = [r for r in previous if r is not existing] + [row]
            try:
                self.book._save()
            except OSError:
                self.book._research = previous
                raise
            return True


def deadline(key: bytes, value: str | None) -> float | None:
    """Extract expiry only after authenticating the pass."""
    if read_pass(key,value) is None:
        return None
    return float(_PASS.fullmatch(value).group(6))


def renew_public_pass(key: bytes, value: str | None, authorized: Pass | None,
                      now: float | None = None) -> tuple[str, int] | None:
    """Extend a nearly expired credential only for the server-authorized lease.

    The caller must have checked the current public lease with its authority.
    This never renews the lease's idle deadline or grants new account access.
    """
    import time as _time
    now = _time.time() if now is None else now
    if authorized is None or not authorized.grant_id or read_pass(key, value, now=now) != authorized:
        return None
    match = _PASS.match(value or "")
    if match is None or int(match.group(6)) - now > 7 * 86400:
        return None
    return issue_pass(key, authorized.account_id, authorized.seat, now + PASS_DAYS * 86400,
                      now=now, binding_id=authorized.binding_id, grant_id=authorized.grant_id)
