"""Node-level active probing and the three-state node health model.

What this is for
----------------
``ALGORITHM_PROXY.md`` §4 states the failing half of the current design in one
line: health has to be *measured*, not guessed.  Today a node only loses weight
after it has already hurt a user (the passive EWMA in ``proxy_health``), and it
never loses *traffic* — ``_FLOOR`` keeps every node, including a dead one, at 5%
of the picks.  This module adds the missing half:

  * a periodic **active probe** that finds a bad node before a user does, and
  * a **three-state** model (``healthy`` / ``degraded`` / ``unusable``) whose
    thresholds actually remove a node from new assignment.

Why the state lives beside the weights, not inside them
-------------------------------------------------------
``proxy_health`` answers "which node should this *request* leave through?", and
its answer is a *weight*: continuous, smoothed, floored above zero on purpose,
so that traffic never collapses onto a single surviving node.  This module
answers a different question — "may this *node* take new accounts at all?" — and
its answer is three-valued and must be able to say a hard no.  One record cannot
serve both semantics without one of them quietly winning, so they are kept
apart: ``proxy_health`` keeps weights (untouched), this module keeps state.

The machine (``ALGORITHM_PROXY.md`` §3, three rulings recorded 2026-09-15)
--------------------------------------------------------------------------
::

    healthy --consecutive probe failures >= NODE_DEGRADE_THRESHOLD--> degraded
    degraded --still not recovered NODE_UNUSABLE_THRESHOLD_S later--> unusable
    degraded  --probe recovered AND cooldown elapsed--> healthy
    unusable  --probe recovered AND cooldown elapsed--> healthy

  * **Consecutive** means a streak, not a window: one success clears the count.
    The streak is process-local state; a restart inherits nothing.
  * ``NODE_UNUSABLE_THRESHOLD_S`` is measured **from the moment the node entered
    ``degraded``**, not from the first failure — otherwise the degrade window
    would be counted twice and the effective duration would be one probe
    interval short of the configured value.
  * Recovery needs *continuous success for the whole cooldown*
    (``NODE_RECOVERY_COOLDOWN_S``), timed from the first success of the current
    run, and **any failure inside the window restarts it**.  That rule replaces
    "N consecutive successes", which can be reached by two samples taken a
    second apart and therefore measures nothing when the probe interval moves.

``unusable`` is a transition, not a label: the node's accounts are unbound and
the ``evacuate`` callback is invoked once, so the migration layer (§5) can move
them.  ``degraded`` only stops *new* assignment (§8 invariant 6).

Time is an argument
-------------------
Every state transition is evaluated against the ``now`` passed to
``probe_all``; ``None`` means "use this process's wall clock".  Nothing reads a
clock behind the caller's back, which is what lets the probe timeline be driven
deterministically in tests and replayed in an incident review.

Probe callables are injected
----------------------------
``probe_all`` takes ``async callable(proxy_url) -> bool``.  This module never
opens a socket itself: the probe target is a product decision (§4.3.4 two-tier
probing) and the transport belongs to whichever layer owns it.  A probe that
raises counts as a failure — an exception is not evidence of a healthy node.
"""

from __future__ import annotations

import asyncio
import inspect
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Sequence, Set, Tuple

from utils import configs
from utils.Logger import logger

__all__ = [
    "STATE_HEALTHY",
    "STATE_DEGRADED",
    "STATE_UNUSABLE",
    "NODE_PROBE_INTERVAL_S",
    "NODE_DEGRADE_THRESHOLD",
    "NODE_UNUSABLE_THRESHOLD_S",
    "NODE_RECOVERY_COOLDOWN_S",
    "probe_all",
    "node_state",
    "bind_account",
    "unbind_account",
    "node_accounts",
    "select_assignable",
    "snapshot_all_nodes",
    "ProbeScheduler",
]

STATE_HEALTHY = "healthy"
STATE_DEGRADED = "degraded"
STATE_UNUSABLE = "unusable"

NODE_STATES = (STATE_HEALTHY, STATE_DEGRADED, STATE_UNUSABLE)

# Deployment defaults, used only while ``configs`` does not declare the
# parameter itself (W3-A moves them into ``configs.py`` / ``.env.example``).
# Values are the ones fixed in ``IMPLEMENTATION_ROADMAP.md`` §1.2.
_DEFAULTS = {
    "NODE_PROBE_INTERVAL_S": 60.0,
    "NODE_DEGRADE_THRESHOLD": 3.0,
    "NODE_UNUSABLE_THRESHOLD_S": 600.0,
    "NODE_RECOVERY_COOLDOWN_S": 300.0,
}

# EWMA smoothing for probe round-trip time.  Probes are cheap and frequent, so a
# low alpha tracks a node's latency without one slow round dominating the sort.
_LATENCY_ALPHA = 0.3


def _param(name: str) -> float:
    """Read a node-probe parameter, preferring ``configs`` over the default.

    Both the upper-case and the lower-case spelling are honoured, matching the
    two conventions already in ``configs.py`` (``pow_difficulty`` vs
    ``POW_DIFFICULTY``).  A non-numeric value is a configuration error, not a
    crash: it is logged and the default is used.
    """
    attr = name
    raw = None
    for attr in (name, name.lower()):
        raw = getattr(configs, attr, None)
        if raw is not None:
            break
    if raw is None:
        return float(_DEFAULTS[name])
    try:
        return float(raw)
    except (TypeError, ValueError):
        logger.warning(
            f"[proxy][probe] ignoring non-numeric configs.{attr}={raw!r}; "
            f"using default {_DEFAULTS[name]}"
        )
        return float(_DEFAULTS[name])


def _threshold_param(name: str) -> int:
    """A count-shaped parameter, floored at 1 (a threshold of 0 removes nothing)."""
    value = int(_param(name))
    if value < 1:
        logger.warning(f"[proxy][probe] configs.{name}={value} is below 1; using 1")
        return 1
    return value


# Resolved at import so operators (and tests) can read the effective values from
# one place.  The state machine re-reads ``configs`` on every sweep, so moving a
# threshold at runtime changes behaviour immediately; these constants are the
# resolved *declaration*, not a cache of it.
NODE_PROBE_INTERVAL_S: float = _param("NODE_PROBE_INTERVAL_S")
NODE_DEGRADE_THRESHOLD: int = _threshold_param("NODE_DEGRADE_THRESHOLD")
NODE_UNUSABLE_THRESHOLD_S: float = _param("NODE_UNUSABLE_THRESHOLD_S")
NODE_RECOVERY_COOLDOWN_S: float = _param("NODE_RECOVERY_COOLDOWN_S")


def _redact(proxy_url: Optional[str]) -> str:
    """``redact_proxy`` from the antiban guard (§7.2: correlate, never reverse).

    Imported inside the function on purpose: ``utils.antiban.guard`` pulls in the
    whole antiban stack, while this module sits on the import path of
    ``utils.Client`` and ``chatgpt.fp``.  A hard import edge here would also turn
    any future ``antiban -> proxy_probe`` dependency into an import cycle.
    """
    from utils.antiban.guard import redact_proxy

    return redact_proxy(proxy_url)


def _error_label(exc: BaseException) -> str:
    """Exception label that cannot echo the proxy URL back (see guard.py)."""
    from utils.antiban.guard import redacted_error_label

    return redacted_error_label(exc)


@dataclass
class _NodeState:
    """Everything known about one node.  ``proxy_url`` is the raw key.

    The raw URL is the registry key because the migration layer needs the real
    endpoint to move an account onto.  It stays inside this process: every log
    line and every snapshot row goes through ``_redact`` first (§7.2).
    """

    proxy_url: str
    state: str = STATE_HEALTHY
    accounts: Set[str] = field(default_factory=set)
    probe_success_count: int = 0
    probe_failure_count: int = 0
    fail_streak: int = 0            # consecutive probe failures (§3 ruling 1)
    degraded_since: Optional[float] = None   # §3 ruling 2: unusable is timed from here
    recovery_since: Optional[float] = None   # first success of the current run
    state_since: float = 0.0        # last state change, §5's third sort key
    last_probe_ts: Optional[float] = None
    latency_ms: Optional[float] = None       # EWMA of probe round-trip time


_nodes: Dict[str, _NodeState] = {}
_lock = threading.Lock()
_cooldown_checked = False


def _entry_locked(proxy_url: str) -> _NodeState:
    """Get-or-create; caller holds ``_lock``."""
    entry = _nodes.get(proxy_url)
    if entry is None:
        entry = _NodeState(proxy_url=proxy_url)
        _nodes[proxy_url] = entry
    return entry


def _warn_if_cooldown_too_short() -> None:
    """§3 ruling 3 constraint: a cooldown shorter than the sample period is no cooldown."""
    global _cooldown_checked
    if _cooldown_checked:
        return
    _cooldown_checked = True
    interval = _param("NODE_PROBE_INTERVAL_S")
    cooldown = _param("NODE_RECOVERY_COOLDOWN_S")
    if cooldown < interval:
        logger.warning(
            f"[proxy][probe] NODE_RECOVERY_COOLDOWN_S={cooldown:g}s < "
            f"NODE_PROBE_INTERVAL_S={interval:g}s: the next sample already clears the "
            "cooldown, so recovery is not actually damped"
        )


# ---------------------------------------------------------------------------
# Registry (assignment bookkeeping, §4 "当前账号数")
# ---------------------------------------------------------------------------


def bind_account(proxy_url: str, account_id: str) -> bool:
    """Record that ``account_id`` is served by ``proxy_url``.

    Bookkeeping only — it deliberately does **not** refuse a degraded or even
    unusable node.  It records a fact: an account bound before the node went bad
    is still bound, and an operator may place an account by hand.  The threshold
    is enforced in ``select_assignable`` (§8 invariant 6), which is the only
    place that hands out *new* assignments.
    """
    if not proxy_url or not account_id:
        return False
    with _lock:
        _entry_locked(str(proxy_url)).accounts.add(str(account_id))
    return True


def unbind_account(proxy_url: str, account_id: str) -> bool:
    """Drop one binding.  Returns False when there was nothing to drop."""
    if not proxy_url or not account_id:
        return False
    with _lock:
        entry = _nodes.get(str(proxy_url))
        if entry is None or str(account_id) not in entry.accounts:
            return False
        entry.accounts.discard(str(account_id))
    return True


def node_accounts(proxy_url: str) -> List[str]:
    """Account ids currently bound to the node (sorted, empty for unknown nodes)."""
    with _lock:
        entry = _nodes.get(str(proxy_url))
        return sorted(entry.accounts) if entry else []


def node_state(proxy_url: str) -> str:
    """``healthy`` / ``degraded`` / ``unusable``.

    A node that has never been probed is reported ``healthy``: there is no
    evidence against it, and after a restart (state is in-memory) a fail-closed
    default would make every node unassignable until the first sweep.  "Never
    measured" is visible where it matters — ``probe_success_count`` and
    ``probe_failure_count`` are both zero in the snapshot.
    """
    with _lock:
        entry = _nodes.get(str(proxy_url))
        return entry.state if entry else STATE_HEALTHY


def select_assignable(
    candidates: Iterable[str],
    max_accounts: Optional[int] = None,
) -> Optional[str]:
    """Pick the node a new account should land on, or ``None`` (§5).

    Only ``healthy`` nodes are eligible — which is §8 invariant 6: a node below
    the removal threshold receives no new account, and a candidate set with no
    healthy node fails the assignment instead of falling back to a bad node (the
    caller shows the user a maintenance state).

    Ranking: account count ascending, then probe latency ascending, then the
    time of the last state change.  Country compatibility (§6.1) is the caller's
    job: the signature has no account to compare fingerprints against, so the
    caller pre-filters candidates by country.
    """
    cap = max_accounts
    if cap is None:
        cap = getattr(configs, "NODE_MAX_ACCOUNTS", None)
    ranked: List[Tuple[int, float, float, int, str]] = []
    with _lock:
        for index, proxy_url in enumerate(candidates):
            from utils.proxy_observations import admitted
            if not admitted(proxy_url):
                continue
            entry = _nodes.get(str(proxy_url))
            state = entry.state if entry else STATE_HEALTHY
            if state != STATE_HEALTHY:
                continue
            count = len(entry.accounts) if entry else 0
            if cap is not None and count >= int(cap):
                continue
            latency = entry.latency_ms if entry and entry.latency_ms is not None else float("inf")
            state_since = entry.state_since if entry else 0.0
            ranked.append((count, latency, state_since, index, str(proxy_url)))
    if not ranked:
        return None
    ranked.sort()
    return ranked[0][4]


def snapshot_all_nodes() -> List[Dict[str, Any]]:
    """Node-level metrics for the operations panel (§7.1).

    Keys are redacted node ids (§7.2) — the snapshot is meant to be logged,
    exported and pasted into an incident review, so it must correlate node rows
    without carrying the endpoint or its credentials.
    """
    with _lock:
        rows = [
            {
                "node_id": _redact(entry.proxy_url),
                "state": entry.state,
                "account_count": len(entry.accounts),
                "probe_success_count": entry.probe_success_count,
                "probe_failure_count": entry.probe_failure_count,
                "fail_streak": entry.fail_streak,
                "latency_ms": (
                    round(entry.latency_ms, 2) if entry.latency_ms is not None else None
                ),
                "state_since": entry.state_since,
                "last_probe_ts": entry.last_probe_ts,
            }
            for entry in _nodes.values()
        ]
    rows.sort(key=lambda row: row["node_id"])
    return rows


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------


def _set_state(
    entry: _NodeState,
    new_state: str,
    now: float,
    evacuated: List[Tuple[str, List[str]]],
) -> None:
    """Apply one transition.  Caller holds ``_lock``.

    Account unbinding happens here, in the same critical section as the state
    change, so no observer can see an ``unusable`` node that still owns accounts
    (§3: "迁出全部账号").  Notifying the migration layer happens outside the
    lock — see ``probe_all`` — because that callback may do I/O and must not be
    able to deadlock the registry.
    """
    previous = entry.state
    if previous == new_state:
        return
    entry.state = new_state
    entry.state_since = now
    node_id = _redact(entry.proxy_url)

    if new_state == STATE_UNUSABLE:
        elapsed = now - entry.degraded_since if entry.degraded_since is not None else 0.0
        account_ids = sorted(entry.accounts)
        entry.accounts.clear()
        entry.degraded_since = None
        entry.recovery_since = None
        evacuated.append((entry.proxy_url, account_ids))
        logger.error(
            f"[proxy][node] {node_id} unusable after {elapsed:.0f}s degraded; "
            f"evacuated {len(account_ids)} account(s)"
        )
        return

    entry.degraded_since = None
    entry.recovery_since = None
    if new_state == STATE_DEGRADED:
        entry.degraded_since = now
        logger.warning(
            f"[proxy][node] {node_id} degraded: {entry.fail_streak} consecutive probe "
            f"failures (threshold {_threshold_param('NODE_DEGRADE_THRESHOLD')}); "
            "no new accounts will be assigned"
        )
    else:
        logger.info(f"[proxy][node] {node_id} recovered: healthy again after the cooldown")


def _apply_probe_result(entry: _NodeState, ok: bool, now: float,
                        evacuated: List[Tuple[str, List[str]]]) -> None:
    """Fold one probe outcome into the state machine.  Caller holds ``_lock``."""
    if ok:
        entry.probe_success_count += 1
        entry.fail_streak = 0
        if entry.state == STATE_HEALTHY:
            entry.recovery_since = None
            return
        # Continuous success, timed from the first success of this run: any
        # failure below clears the mark, so a flapping node never banks time.
        if entry.recovery_since is None:
            entry.recovery_since = now
        if now - entry.recovery_since >= _param("NODE_RECOVERY_COOLDOWN_S"):
            _set_state(entry, STATE_HEALTHY, now, evacuated)
        return

    entry.probe_failure_count += 1
    entry.fail_streak += 1
    entry.recovery_since = None  # §3 ruling 3: a failure inside the window restarts it

    if entry.state == STATE_HEALTHY:
        if entry.fail_streak >= _threshold_param("NODE_DEGRADE_THRESHOLD"):
            _set_state(entry, STATE_DEGRADED, now, evacuated)
        return

    if entry.state == STATE_DEGRADED:
        # "Still not recovered, NODE_UNUSABLE_THRESHOLD_S after degrading": the
        # clock is the degraded entry time (ruling 2), and a node whose recovery
        # never completed has not recovered regardless of the probes in between.
        if entry.degraded_since is not None:
            if now - entry.degraded_since >= _param("NODE_UNUSABLE_THRESHOLD_S"):
                _set_state(entry, STATE_UNUSABLE, now, evacuated)
        return

    # unusable + a failing probe: the node stays unusable, and nothing else
    # happens — evacuation is a transition, not a per-sweep action.


async def _run_probe(probe: Callable[[str], Awaitable[bool]], proxy_url: str) -> Tuple[bool, float]:
    """Run one probe, returning ``(ok, elapsed_ms)``.  Never raises for a node."""
    started = time.perf_counter()
    try:
        ok = bool(await probe(proxy_url))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - a raising probe is a failed probe
        logger.warning(
            f"[proxy][probe] {_redact(proxy_url)} raised {_error_label(exc)}; counted as failure"
        )
        ok = False
    return ok, (time.perf_counter() - started) * 1000.0


async def probe_all(
    nodes: Sequence[str],
    probe: Callable[[str], Awaitable[bool]],
    now: Optional[float] = None,
    evacuate: Optional[Callable[[str, List[str]], Any]] = None,
) -> Dict[str, Any]:
    """Probe every node once and fold the results into the state machine.

    ``nodes``     proxy URLs to probe (duplicates are probed once, order kept).
    ``probe``     ``async callable(proxy_url) -> bool``; injected so the probe
                  target and transport stay outside this module.
    ``now``       timestamp the transitions are evaluated against; ``None`` uses
                  this process's wall clock.
    ``evacuate``  optional ``callable(proxy_url, account_ids)``, called **once**
                  per transition into ``unusable``, with the accounts that were
                  just unbound.  The first argument is the raw proxy URL because
                  the migration layer needs the real endpoint; redact before
                  logging it.  May be a coroutine function.  It is a
                  notification: the unbinding has already happened, and a raising
                  callback does not undo it.

    Returns a summary whose node keys are redacted ids: ``probed`` count, the
    ``states`` reached this round, and the ``transitions`` that fired.
    """
    _warn_if_cooldown_too_short()
    ts = time.time() if now is None else float(now)
    urls = list(dict.fromkeys(str(node) for node in nodes if node))

    if urls:
        results = await asyncio.gather(*(_run_probe(probe, url) for url in urls))
    else:
        results = []

    evacuated: List[Tuple[str, List[str]]] = []
    transitions: List[Dict[str, str]] = []
    with _lock:
        for proxy_url, (ok, elapsed_ms) in zip(urls, results):
            entry = _entry_locked(proxy_url)
            entry.last_probe_ts = ts
            # Latency only from successful probes: a refused connection is 1ms and
            # a timeout is 60s, so mixing failures into one EWMA makes a flapping
            # node look like the fastest one in the pool.
            if ok:
                entry.latency_ms = (
                    elapsed_ms
                    if entry.latency_ms is None
                    else _LATENCY_ALPHA * elapsed_ms + (1.0 - _LATENCY_ALPHA) * entry.latency_ms
                )
            before = entry.state
            _apply_probe_result(entry, ok, ts, evacuated)
            if entry.state != before:
                transitions.append(
                    {"node_id": _redact(proxy_url), "from": before, "to": entry.state}
                )
        states = {_redact(url): _nodes[url].state for url in urls}
        tallies = {state: sum(1 for value in states.values() if value == state)
                   for state in NODE_STATES}

    for proxy_url, account_ids in evacuated:
        if evacuate is None:
            continue
        try:
            outcome = evacuate(proxy_url, account_ids)
            if inspect.isawaitable(outcome):
                await outcome
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - evacuation already happened
            logger.error(
                f"[proxy][migrate] evacuate callback failed for {_redact(proxy_url)}: "
                f"{_error_label(exc)}"
            )

    summary: Dict[str, Any] = {"probed": len(urls), "transitions": transitions}
    summary.update(tallies)
    summary["states"] = states
    return summary


class ProbeScheduler:
    """Background driver: one sweep per ``NODE_PROBE_INTERVAL_S``.

    Sequential by construction — a sweep that overruns its interval delays the
    next one instead of overlapping it, because two concurrent sweeps would
    double-count the streak and could race the same node's transitions.

    Wiring (W3-D) lives in ``utils/node_probe``: ``start_probe_scheduler`` builds this
    class with the production two-tier probe and the §5 evacuation hook and calls
    ``start()`` from the application startup hook.  ``start()`` returns as soon as the
    task is created, so the **first sweep begins immediately** rather than one interval
    later — that is §3 ruling 4's compensating clause for reading unprobed nodes as
    ``healthy``: the later the first measurement, the longer a dirty node can take
    accounts.
    """

    def __init__(
        self,
        nodes: Any,
        probe: Callable[[str], Awaitable[bool]],
        evacuate: Optional[Callable[[str, List[str]], Any]] = None,
        interval_s: Optional[float] = None,
    ) -> None:
        self.nodes = nodes  # sequence, or a callable returning one (pool can change)
        self.probe = probe
        self.evacuate = evacuate
        self.interval_s = _param("NODE_PROBE_INTERVAL_S") if interval_s is None else float(interval_s)
        self._task: Optional[asyncio.Task] = None

    def _node_list(self) -> List[str]:
        source = self.nodes() if callable(self.nodes) else self.nodes
        return list(source or [])

    async def run(self) -> None:
        """Probe forever.  Cancellation is the only way out."""
        while True:
            try:
                await probe_all(self._node_list(), self.probe, evacuate=self.evacuate)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - a sweep must not kill the loop
                logger.error(f"[proxy][probe] sweep failed: {_error_label(exc)}")
            await asyncio.sleep(self.interval_s)

    def start(self) -> asyncio.Task:
        """Start the background task; returns it so the caller can await it."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self.run(), name="proxy-probe-scheduler")
        return self._task

    async def stop(self) -> None:
        """Cancel the task and wait for it to unwind."""
        task = self._task
        self._task = None
        if task is None or task.done():
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
