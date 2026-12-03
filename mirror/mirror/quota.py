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

import asyncio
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

# ---------------------------------------------------------------------------
# Work's rolling percentage windows.
#
# Work is a different quota shape from the feature allowances above: upstream
# reports `rate_limit.primary_window` (5 h) and `secondary_window` (7 d) as
# **percent used**, not as a count. There is no number to divide, so each seat
# gets a **fixed 20%** of each window — not the account's remaining amount
# divided by occupancy, which would make one seat's spending shrink every other
# seat's allowance and was reported as exactly that.
#
# The mirror cannot see upstream's own accounting, so a seat's consumption is
# estimated: every Work send is counted, and the per-message percentage is a
# sliding average of the deltas observed between two polls. Cold start is 1%,
# which is a real measurement on this account rather than a guess.
#
# Degradation is deliberate: an unreachable usage endpoint keeps the last known
# window; older than 30 minutes it falls back to the cold-start 1%/message cap,
# which is conservative and, most importantly, **never unlimited**.
# ---------------------------------------------------------------------------
WORK_WINDOW_NAMES = ("primary_window", "secondary_window")
WORK_SEAT_PERCENT = 20.0
WORK_COLD_START_PERCENT = 1.0
WORK_POLL_SECONDS = 60.0
WORK_USAGE_STALE_SECONDS = 30 * 60.0
WORK_FIXED_RETRY_SECONDS = 60 * 60
WORK_DELTA_WINDOW = 10


def _epoch(value) -> float | None:
    """A reset moment as a POSIX timestamp, or None when it cannot be read.

    Upstream has spelled this both as seconds-since-epoch and as an ISO string
    in the field the same name; accepting both is cheaper than being wrong
    about which build is deployed.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        moment = float(value)
        # Milliseconds are the other common spelling (`reset_at` in the live
        # client is seconds, but a build that switches must not read as 1970).
        return moment / 1000.0 if moment > 1e12 else moment
    try:
        moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (ValueError, TypeError):
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _windows(document: dict) -> dict[str, dict]:
    """The measured `rate_limit` windows, with unreadable ones dropped."""
    rate = document.get("rate_limit") if isinstance(document, dict) else None
    if not isinstance(rate, dict):
        return {}
    out = {}
    for name in WORK_WINDOW_NAMES:
        window = rate.get(name)
        if not isinstance(window, dict):
            continue
        used = window.get("used_percent")
        if isinstance(used, bool) or not isinstance(used, (int, float)):
            continue
        out[name] = {"used_percent": float(used),
                     "reset_at": _epoch(window.get("reset_at"))}
    return out


class WorkUsage:
    """Per-seat Work sends and the percentage windows they are measured against.

    Kept in the mirror's state directory, one file per account: losing it is not
    a restart problem, it is a seat getting its allowance back. The counters and
    the observed windows are written together, so a crash cannot leave a window
    that has no idea how many sends it should be divided across.

    **Per-window baselines.** The two windows reset on different schedules, so a
    seat's consumption is `sends - baseline` for each window rather than one
    shared counter. When a window's `reset_at` passes, its baseline moves to the
    current count: the seat gets its 20% back without the other window moving.
    """

    def __init__(self, path: str = "") -> None:
        self._path = Path(path) if path else None
        self._lock = threading.Lock()
        self._windows: dict[str, dict] = {}
        self._sends: dict[str, int] = {}
        self._since_poll = 0
        self._last_attempt = 0.0
        self._last_success = 0.0
        self._load()

    def _load(self) -> None:
        if self._path is None or not self._path.exists():
            return
        try:
            raw = json.loads(self._path.read_text())
            if not isinstance(raw, dict):
                return
            windows = raw.get("windows") or {}
            if isinstance(windows, dict):
                for name, window in windows.items():
                    if (name in WORK_WINDOW_NAMES and isinstance(window, dict)
                            and isinstance(window.get("used_percent"), (int, float))):
                        self._windows[name] = {
                            "used_percent": float(window["used_percent"]),
                            "reset_at": _epoch(window.get("reset_at")),
                            "observed_at": float(window.get("observed_at") or 0),
                            "deltas": [float(v) for v in (window.get("deltas") or [])
                                       if isinstance(v, (int, float))][-WORK_DELTA_WINDOW:],
                            "baseline": {str(k): int(v) for k, v in
                                         (window.get("baseline") or {}).items()
                                         if isinstance(v, (int, float))},
                        }
            self._sends = {str(k): int(v) for k, v in (raw.get("sends") or {}).items()
                           if isinstance(v, (int, float))}
            self._since_poll = int(raw.get("since_poll") or 0)
            self._last_attempt = float(raw.get("last_attempt") or 0)
            self._last_success = float(raw.get("last_success") or 0)
        except Exception as exc:                          # noqa: BLE001
            log.warning("work usage ledger unreadable (%s); starting empty", exc)

    def _save(self) -> None:
        if self._path is None:
            return
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_suffix(".tmp")
            tmp.write_text(json.dumps({
                "windows": self._windows,
                "sends": self._sends,
                "since_poll": self._since_poll,
                "last_attempt": self._last_attempt,
                "last_success": self._last_success,
            }, ensure_ascii=False))
            tmp.replace(self._path)
        except Exception as exc:                          # noqa: BLE001
            log.warning("work usage ledger not saved (%s)", exc)

    def _baseline_now(self) -> dict[str, int]:
        return {seat: int(count) for seat, count in self._sends.items()}

    def observe(self, document: dict, now: float | None = None) -> bool:
        """Adopt one `/wham/usage` answer. Returns whether any window was read."""
        now = time.time() if now is None else now
        windows = _windows(document)
        with self._lock:
            self._last_attempt = now
            if not windows:
                # An answer with no measurable window is not evidence that the
                # seat has no allowance; the last known value stays.
                self._save()
                return False
            sends = self._since_poll
            for name, fresh in windows.items():
                previous = self._windows.get(name)
                deltas = list(previous.get("deltas") or []) if previous else []
                baseline = (dict(previous.get("baseline") or {})
                            if previous else {})
                if previous is not None:
                    rolled = (previous.get("reset_at") is not None
                              and now >= float(previous["reset_at"]))
                    if rolled:
                        # The window this baseline belonged to is over; the
                        # seat starts the new one at zero.
                        deltas = []
                        baseline = self._baseline_now()
                    elif sends > 0:
                        delta = fresh["used_percent"] - float(previous["used_percent"])
                        if delta > 0:
                            deltas = (deltas + [delta / sends])[-WORK_DELTA_WINDOW:]
                        elif delta < 0:
                            # Usage fell: upstream rolled the window between two
                            # polls. The old per-message average belongs to a
                            # window that no longer exists.
                            deltas = []
                            baseline = self._baseline_now()
                self._windows[name] = {
                    "used_percent": fresh["used_percent"],
                    "reset_at": fresh["reset_at"],
                    "observed_at": now,
                    "deltas": deltas,
                    "baseline": baseline,
                }
            if sends:
                self._since_poll = 0
            self._last_success = now
            self._save()
        return True

    def record(self, seat: str) -> None:
        with self._lock:
            self._sends[seat] = int(self._sends.get(seat, 0)) + 1
            self._since_poll += 1
            self._save()

    def sends(self, seat: str) -> int:
        with self._lock:
            return int(self._sends.get(seat, 0))

    def last_attempt(self) -> float:
        with self._lock:
            return self._last_attempt

    def mark_attempt(self, now: float | None = None) -> None:
        """Record a look that produced no usable window.

        Without it an unreachable endpoint is retried on **every** send: the
        last attempt never moves, so the 60 s cadence becomes per-message
        traffic against a host that is already failing.
        """
        with self._lock:
            self._last_attempt = time.time() if now is None else now
            self._save()

    def check(self, seat: str, now: float | None = None) -> tuple[int, float] | None:
        """Whether this seat is over its fixed 20% share, and when to retry.

        Returns `(sends, retry_after)` when over, else None. A window older
        than 30 minutes is not trusted; the seat then rides the cold-start
        1%/message cap, which is conservative and never unlimited.
        """
        now = time.time() if now is None else now
        with self._lock:
            sends = int(self._sends.get(seat, 0))
            fresh = (self._windows
                     and now - self._last_success <= WORK_USAGE_STALE_SECONDS)
            triggered: list[float] = []
            if fresh:
                for window in self._windows.values():
                    reset_at = window.get("reset_at")
                    baseline = {str(k): int(v) for k, v in
                                (window.get("baseline") or {}).items()}
                    deltas = [float(v) for v in (window.get("deltas") or [])]
                    if reset_at is not None and now >= float(reset_at):
                        # The window has ended. The seat's consumption starts
                        # again; the next poll names the new reset moment.
                        baseline[seat] = sends
                        deltas = []
                        window["baseline"] = baseline
                        window["deltas"] = deltas
                        window["reset_at"] = None
                        self._save()
                    used = max(0, sends - int(baseline.get(seat, 0)))
                    per_message = (sum(deltas) / len(deltas)
                                   if deltas else WORK_COLD_START_PERCENT)
                    if used * per_message <= WORK_SEAT_PERCENT:
                        continue
                    retry = (max(0, int(reset_at - now)) if reset_at is not None
                             else WORK_FIXED_RETRY_SECONDS)
                    triggered.append(float(retry))
            elif sends * WORK_COLD_START_PERCENT > WORK_SEAT_PERCENT:
                # No fresh window: the same 1%/message cap, with a fixed
                # retry. Never unlimited, and never a promise about a reset
                # upstream did not tell us about.
                triggered.append(float(WORK_FIXED_RETRY_SECONDS))
            if not triggered:
                return None
            return sends, min(triggered)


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

    def __init__(self, gate, usage: Usage, seat_count: int, *,
                 work_path: str = "", work_enabled: bool = True) -> None:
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
        # Work's rolling windows are a **separate** quota shape from the feature
        # allowances above and are not subject to `quota_off`: that switch is
        # for testing the feature split, while this one is the product rule for
        # Work. Public benefit is out of scope (it keeps the shipped image), so
        # it is excluded here rather than left to a deployment accident.
        self._work = WorkUsage(work_path)
        self._work_enabled = bool(work_enabled and gate is not None)
        # Counting and polling run regardless; only the refusal is switched.
        self._work_enforce = bool(getattr(settings, "work_quota_enforce", False))
        self._work_task: asyncio.Task | None = None
        self._work_lock = asyncio.Lock()

    # -------------------------------------------------------------- Work

    async def work_poll(self) -> None:
        """Read one usage window and fold it into the seat estimate.

        A failed read is not an error the passenger can act on: the last known
        value stays, and `WorkUsage.check` degrades to the cold-start cap once
        it is 30 minutes old. Never unlimited.
        """
        if not self._work_enabled:
            return
        async with self._work_lock:
            try:
                document = await self._gate.work_usage()
            except Exception as exc:                  # noqa: BLE001
                log.warning("work usage unreadable (%s); keeping the last known window",
                            type(exc).__name__)
                self._work.mark_attempt()
                return
            if document is None:
                self._work.mark_attempt()
            else:
                self._work.observe(document)

    async def _work_poll_loop(self) -> None:
        while True:
            await asyncio.sleep(WORK_POLL_SECONDS)
            await self.work_poll()

    def ensure_polling(self) -> None:
        """Start the 60 s per-account poll on first use.

        Lazy rather than in `__init__` because a `Quota` is also built by unit
        tests with no running loop, and because an account with no Work traffic
        should not spend a request every minute.
        """
        if not self._work_enabled:
            return
        if self._work_task is None or self._work_task.done():
            try:
                self._work_task = asyncio.create_task(self._work_poll_loop())
            except RuntimeError:
                self._work_task = None          # no running loop (unit tests)

    async def work_check(self, seat: str) -> tuple[int, float] | None:
        """Whether this seat is over its fixed 20% Work share.

        Polls first when the cached window is older than a minute, so the
        estimate is against the account's current usage rather than whatever
        was true when the process started. Then asks the counter.
        """
        if not self._work_enabled:
            return None
        self.ensure_polling()
        if time.time() - self._work.last_attempt() >= WORK_POLL_SECONDS:
            await self.work_poll()
        over = self._work.check(seat)
        if over is not None and not self._work_enforce:
            log.info("work quota estimate over share for seat %s; not enforced", seat)
            return None
        return over

    def work_record(self, seat: str) -> None:
        """Count one Work send. Called only after upstream accepted it."""
        if self._work_enabled:
            self._work.record(seat)

    async def aclose(self) -> None:
        """Stop the per-account poll, if one was started."""
        if self._work_task is not None:
            self._work_task.cancel()
            await asyncio.gather(self._work_task, return_exceptions=True)
            self._work_task = None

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
