"""Splitting the account's allowances across the seats.

One account, several passengers, and upstream caps a handful of features per
account. Nothing upstream knows about seats, so the division happens here, and
it has two halves that have to agree: what each seat is **told** it has, and what
each seat is actually **allowed** to do.

**Where the numbers come from.** Measured on the free account, two interfaces
carry them and only one of them is divisible:

  * `POST /backend-api/conversation/init` answers with `limits_progress` — an
    absolute `remaining` per feature, plus the moment it refills:

        deep_research 2 · file_upload 2 · paste_text_to_file 3 · image_gen 1 · reason 11

  * `GET /backend-api/wham/usage` answers with a rolling window and
    `used_percent` — a **percentage**, not a count, and it is the account's, not
    anybody's. There is no number in it to divide, so messages stay
    account-level; the account's own throttle is the backstop there.

**How it is divided.** `remaining // seats`, and the remainder stays with the
owner. Any other rule can promise more than the account has — with `image_gen`
at 1, rounding up would hand three seats one image each out of the one that
exists, and the last of them would be refused by upstream rather than by us.

**Who can be charged.** Only features whose trigger this mirror can see. A
request is either the feature itself (`POST backend-api/files` is the upload) or
it says so in its body (deep research announces itself with
`connector:connector_openai_deep_research`). Two are reported and not enforced,
and the reason is worth keeping: `paste_text_to_file` shares its endpoint with
the upload, and `reason` depends on which model upstream decides to run — in
both cases a counter here would be counting something else.

**Reset.** Upstream refills on a schedule it announces in `reset_after`. When
that moment changes, the seat counters for that feature start again, because the
account's own count did.
"""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("mirror.quota")

# The path upstream answers the allowances on, and the field they live in.
LIMITS_PATH = "backend-api/conversation/init"
LIMITS_FIELD = "limits_progress"

# How long an answer is reused. The numbers move only when somebody spends
# something, and asking on every send would spend the account's request budget
# to save its feature budget.
CACHE_SECONDS = 60

# The connector a deep research turn announces itself with. Copied out of the
# bundle rather than guessed:
#     cQe = new Set(["connector:connector_openai_deep_research"])
DEEP_RESEARCH_HINT = "connector_openai_deep_research"

# A request can be refused for these, because the request *is* the feature: the
# mirror sees it coming and nothing has been spent yet.
REFUSABLE = {
    "deep_research": "a send whose body names the deep research connector",
    "file_upload": "the upload handshake",
}

# These can only be counted. The tool runs inside a turn, upstream decides
# whether to run it, and by the time the stream says so the allowance is already
# gone — so the seat is charged after the fact and refused on its *next* one.
# One over the share, once, and the direction is towards the account's own limit
# rather than away from it.
COUNTABLE = {
    "image_gen": "an image generated inside a turn",
}

# What says a turn used a countable feature. Read out of the send's own stream,
# because an image has no id anywhere else (see `isolate`).
COUNT_MARKS = {"image_gen": b'"image_gen"'}


def _expires_at(value: str | None) -> float | None:
    """The moment a window ends, as a number, or None when it cannot be read."""
    if not value:
        return None
    try:
        moment = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


class Usage:
    """How much of each feature each seat has spent, and since when."""

    def __init__(self, path: str, on_add=None) -> None:
        # Called with (feature, seat, total, window) after a count lands here.
        # Synchronous, and a queue on the other end — see `seats.SeatBook`.
        self._on_add = on_add
        self._path = Path(path) if path else None
        self._lock = threading.Lock()
        # feature -> {"reset": <the account's reset_after>, "used": {seat: n}}
        self._spent: dict[str, dict] = {}
        self._load()

    def _load(self) -> None:
        if self._path is None or not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text())
            if isinstance(raw, dict):
                self._spent = raw
        except Exception as exc:                      # noqa: BLE001
            # Unreadable counters mean every seat starts at zero, which spends
            # the account's allowance rather than hiding it from anybody.
            log.warning("usage ledger unreadable (%s); starting empty", exc)

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self._spent, ensure_ascii=False))
            tmp.replace(self._path)
        except Exception as exc:                      # noqa: BLE001
            log.warning("usage ledger not saved (%s)", exc)

    def used(self, feature: str, seat: str) -> int:
        with self._lock:
            return int(self._spent.get(feature, {}).get("used", {}).get(seat, 0))

    def add(self, feature: str, seat: str, count: int = 1) -> None:
        if seat == "owner":
            # The owner is not capped by this: the allowance is the account's,
            # and the owner is the account.
            return
        with self._lock:
            entry = self._spent.setdefault(feature, {"reset": None, "used": {}})
            entry["used"][seat] = int(entry["used"].get(seat, 0)) + count
            total = int(entry["used"][seat])
            window = str(entry.get("expires") or "")
            self._save()
        if self._on_add is not None:
            self._on_add(feature, seat, total, window)

    def merge(self, counters: list[dict]) -> int:
        """Adopt counts we do not already have. Returns how many were added.

        **Only fills gaps**, and only for keys this process has never recorded:
        a counter this process is keeping is by definition more current than the
        copy, and adopting the copy could hand a seat back allowance it has
        already spent.
        """
        added = 0
        with self._lock:
            for row in counters:
                feature = str(row.get("feature") or "")
                seat = str(row.get("seat") or "")
                if not feature or not seat:
                    continue
                entry = self._spent.setdefault(feature, {"reset": None, "used": {}})
                if seat not in entry["used"]:
                    entry["used"][seat] = int(row.get("used") or 0)
                    added += 1
            if added:
                self._save()
        if added:
            log.info("usage merged: %d counters adopted from the pool", added)
        return added

    def observe(self, feature: str, remaining: int, reset_after: str | None) -> None:
        """Record the window this number belongs to, and freeze its total once.

        **Not by comparing `reset_after`.** Upstream's value is *rolling* — it is
        roughly "now plus the window length", recomputed on every answer — so
        treating it as the window's identity made every single observation look
        like a new window. Measured: an allowance pinned by hand was recomputed
        on the very next look, and could not be pinned at all.

        A window ends at a *moment*, so that is what is stored and compared: the
        first moment upstream named, kept until it passes. Until it does, the
        total and the counters are left exactly as they are.

        When upstream names no moment we can read, nothing ever ends and the
        share simply stays frozen — the safe direction, because the account's own
        throttle is still underneath.
        """
        expires = _expires_at(reset_after)
        with self._lock:
            entry = self._spent.get(feature)
            if entry is None or self._ended(entry, expires):
                self._spent[feature] = {"expires": expires, "used": {},
                                        "total": int(remaining)}
                self._save()
                return
            if entry.get("expires") is None and expires is not None:
                entry["expires"] = expires          # start counting down
                self._save()
            if "total" not in entry:
                entry["total"] = int(remaining)
                self._save()

    @staticmethod
    def _ended(entry: dict, expires: float | None) -> bool:
        was = entry.get("expires")
        if was is None:
            return False        # no window to end; keep counting
        return time.time() >= float(was)

    def total(self, feature: str) -> int | None:
        """What the window held when it was first seen, or None if never seen."""
        with self._lock:
            value = self._spent.get(feature, {}).get("total")
            return None if value is None else int(value)


def spent_notes(board: dict, seat: str) -> tuple[str, ...]:
    """What the page should say about allowances a seat has run out of.

    The app does not disable a feature whose allowance is spent — measured, the
    attach buttons stay live — and the refusal it gets back is a 429, which it
    answers with its own generic "too many requests" wording. That sentence
    blames the account's rate limit rather than this seat's share, which is the
    wrong story and the reason this exists.

    Only features the mirror actually refuses or counts are mentioned. Saying
    "you are out of X" about something nothing enforces would be a lie, and the
    two that are reported-but-not-enforced are in the code precisely because a
    counter for them would be counting something else.
    """
    out = []
    for feature, row in sorted(board.items()):
        if feature not in REFUSABLE and feature not in COUNTABLE:
            continue
        if row["left"] > 0:
            continue
        if seat == "owner":
            out.append(f"账号的 {feature} 额度已用完（剩余 {row['account']}）")
        else:
            out.append(f"本席位的 {feature} 额度已用完"
                       f"（账号剩 {row['account']}，本席位分到 {row['share']}）")
    return tuple(out)


class Quota:
    """The account's allowances, divided, and who has spent what."""

    def __init__(self, gate, usage: Usage, seat_count: int) -> None:
        self._gate = gate
        self._usage = usage
        self._seats = max(1, seat_count)
        settings = getattr(gate, "settings", None)
        self._off = {f.strip() for f in
                     (getattr(settings, "quota_off", "") or "").split(",")
                     if f.strip()}
        self._cached: dict[str, dict] = {}
        self._at = 0.0
        self._lock = threading.Lock()

    async def limits(self) -> dict[str, dict]:
        """feature -> {"remaining": int, "reset_after": str}, as upstream has it."""
        now = time.monotonic()
        with self._lock:
            if now - self._at < CACHE_SECONDS:
                return self._cached
        try:
            rows = await self._gate.limits(LIMITS_PATH, LIMITS_FIELD)
        except Exception as exc:                      # noqa: BLE001
            log.warning("allowances unreadable (%s); leaving the seats ungoverned", exc)
            return self._cached
        with self._lock:
            self._cached = rows
            self._at = now
        for feature, row in rows.items():
            self._usage.observe(feature, int(row.get("remaining") or 0),
                                row.get("reset_after"))
        return rows

    def share(self, feature: str) -> int:
        """One seat's cut of the window, with the remainder kept by the owner.

        Fixed for the window, from the total frozen when the window was first
        seen — never from what is left on the account now, which moves whenever
        anybody at all spends something. Deriving it from the live figure is what
        made one seat's spending shrink every other seat's allowance, and it was
        reported as exactly that.
        """
        total = self._usage.total(feature)
        return 0 if total is None else max(0, total // self._seats)

    async def board(self, seat: str) -> dict[str, dict]:
        """What this seat has, for the seat page and for upstream's own limits view."""
        rows = await self.limits()
        out = {}
        for feature, row in rows.items():
            remaining = int(row.get("remaining") or 0)
            share = remaining if seat == "owner" else self.share(feature)
            used = self._usage.used(feature, seat)
            if self._off and ("all" in self._off or feature in self._off):
                # 调试开关：不按席位份额卡，按账号余量走（`left = remaining`）。
                share = remaining + used
            out[feature] = {
                "account": remaining,
                "share": share,
                "used": used,
                # Never negative: a seat that somehow spent past its share reads
                # as zero, not as a debt.
                "left": max(0, share - used) if seat != "owner" else remaining,
                "reset_after": row.get("reset_after"),
                "refusable": feature in REFUSABLE,
                "countable": feature in COUNTABLE,
            }
        return out

    async def notes(self, seat: str) -> tuple[str, ...]:
        """The page's own words about what this seat has run out of."""
        return spent_notes(await self.board(seat), seat)

    def charge(self, seat: str, feature: str, count: int = 1) -> None:
        """Record a use that could only be counted after it happened.

        The other half of `spend`, and the opposite moment: `spend` decides
        before the request leaves, which is possible for the features whose use
        is visible in the request itself (`REFUSABLE`). A `COUNTABLE` one is not
        — the tool runs inside the turn, upstream decides — so it is recorded
        here, when the stream says it happened, and the seat is over its share
        once rather than refused.

        This is the only door to the usage counter that the request path uses,
        and it exists so that a caller holding a `Quota` cannot reach for the
        counter's own method and miss it: measured in production, `_counting`
        called `usage.add` on a `Quota`, which has no such method — so **every
        turn that generated an image** raised inside the response stream, and the
        passenger saw the reply never arrive.
        """
        self._usage.add(feature, seat, count)

    async def spend(self, seat: str, feature: str) -> str | None:
        """Charge a seat for one use, or say why it cannot.

        Returns None when the use is allowed. The owner is never refused: the
        allowance belongs to the account, and the owner is the account.
        """
        if seat == "owner" or feature not in REFUSABLE:
            return None
        if self._off and ("all" in self._off or feature in self._off):
            self._usage.add(feature, seat, 1)
            return None
        row = (await self.board(seat)).get(feature)
        if row is None:
            return None                    # upstream is not reporting it; do not invent one
        if row["left"] <= 0:
            return (f"席位的 {feature} 额度已用完"
                    f"（账号剩 {row['account']}，本席位分到 {row['share']}）")
        self._usage.add(feature, seat, 1)
        return None
