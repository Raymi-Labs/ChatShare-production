"""Per-proxy-node health tracking for weighted node selection.

Maintains a latency EWMA plus a time-windowed failure count per proxy URL, so
``weighted_choice`` can prefer fast, healthy nodes and downweight slow or
failing ones.  This replaces the uniform ``random.choice`` node pick in
``chatgpt/fp.py`` (and a few other call sites) with a health-aware pick.

Design notes:
- Health is ephemeral (in-memory only).  A restart starts fresh, which is fine
  because node quality drifts over time anyway.
- Failures are forgotten after ``_WINDOW`` seconds (slow-start recovery): a node
  that stops failing regains weight on its own, with no re-entry probe.
- ``_FLOOR`` keeps a minimum weight so no node is ever fully starved; this
  prevents the avalanche where all traffic collapses onto a single surviving
  node and immediately overloads it.
- Unknown nodes get full weight (1.0) so freshly added nodes are adopted right
  away — matching the operator flow of "swap in a faster node and have it take
  traffic immediately".
- Node keys are the *resolved* proxy URL (after any ``{}`` session-id fill).
  The current fleet uses fixed-node ``socks5h://`` URLs without ``{}``, so the
  key equals the template in ``configs.proxy_url_list`` and lookups line up.
"""

import random
import threading
import time

_WINDOW = 300.0        # seconds; failures older than this are forgotten
_ALPHA = 0.2           # EWMA smoothing factor for latency
_FLOOR = 0.05          # minimum selection weight (never fully excluded)
_FAIL_PENALTY = 0.3    # weight loss per recent failure (up to 3 counted)

# proxy_url -> {"ema": float|None, "fails": [ts, ...], "last": float}
_health = {}
_lock = threading.Lock()


def record(proxy_url, ok, latency_ms=None):
    """Record one request outcome for a proxy node.

    ``ok`` False marks a transport failure (node down / timeout / TLS error);
    ``latency_ms`` feeds the latency EWMA.  Both may be recorded together: a
    timed-out request still carries a latency signal (the timeout duration).
    """
    if not proxy_url:
        return
    now = time.time()
    with _lock:
        e = _health.setdefault(proxy_url, {"ema": None, "fails": [], "last": 0.0})
        e["fails"] = [t for t in e["fails"] if now - t <= _WINDOW]
        if latency_ms is not None:
            v = float(latency_ms)
            e["ema"] = v if e["ema"] is None else _ALPHA * v + (1.0 - _ALPHA) * e["ema"]
        if not ok:
            e["fails"].append(now)
        e["last"] = now


def _weight(candidate, now, min_ema):
    e = _health.get(candidate)
    if e is None:
        return 1.0
    fails = len([t for t in e["fails"] if now - t <= _WINDOW])
    fail_factor = 1.0 - min(fails, 3) * _FAIL_PENALTY
    lat_factor = 1.0
    ema = e.get("ema")
    if ema and min_ema:
        # Relative latency: fastest observed node keeps full weight, slower
        # nodes scale down proportionally (min_ema / own_ema).
        lat_factor = min_ema / max(ema, 1.0)
    return max(fail_factor * lat_factor, _FLOOR)


def weighted_choice(candidates):
    """Pick a node from ``candidates`` with probability proportional to health."""
    if not candidates:
        return None
    if len(candidates) == 1:
        return candidates[0]
    now = time.time()
    with _lock:
        emas = []
        for c in candidates:
            e = _health.get(c)
            if e and e.get("ema"):
                emas.append(e["ema"])
        min_ema = min(emas) if emas else None
        items = [(c, _weight(c, now, min_ema)) for c in candidates]
    total = sum(w for _, w in items)
    if total <= 0:
        return random.choice(candidates)
    r = random.random() * total
    acc = 0.0
    for c, w in items:
        acc += w
        if r <= acc:
            return c
    return items[-1][0]


# ---------------------------------------------------------------------------
# Node state and active probing: re-exported from ``utils.proxy_probe``
#
# Everything above is *selection weight* — passive, continuous, floored above
# zero so traffic never avalanche-collapses onto one node.  Node *state*
# (healthy / degraded / unusable) is a different question with a different
# answer shape: it has to be able to say "this node takes no new accounts", and
# it is driven by an active probe rather than by a user's failed request.  Both
# live in this package; only the weights live in this file.
#
# Re-exported rather than reimplemented so callers (and the ops panel) have one
# import site for "what does proxy_health know about a node", while the two
# semantics stay in separate modules.
# ---------------------------------------------------------------------------

from utils.proxy_probe import (  # noqa: E402  (deliberate: keeps the weights above untouched)
    NODE_DEGRADE_THRESHOLD,
    NODE_PROBE_INTERVAL_S,
    NODE_RECOVERY_COOLDOWN_S,
    NODE_UNUSABLE_THRESHOLD_S,
    STATE_DEGRADED,
    STATE_HEALTHY,
    STATE_UNUSABLE,
    ProbeScheduler,
    bind_account,
    node_accounts,
    node_state,
    probe_all,
    select_assignable,
    unbind_account,
)
from utils.proxy_probe import snapshot_all_nodes as _raw_snapshot_all_nodes

__all__ = [
    "record",
    "weighted_choice",
    "probe_all",
    "node_state",
    "bind_account",
    "unbind_account",
    "node_accounts",
    "select_assignable",
    "snapshot_all_nodes",
    "NODE_PROBE_INTERVAL_S",
    "NODE_DEGRADE_THRESHOLD",
    "NODE_UNUSABLE_THRESHOLD_S",
    "NODE_RECOVERY_COOLDOWN_S",
    "STATE_HEALTHY",
    "STATE_DEGRADED",
    "STATE_UNUSABLE",
    "ProbeScheduler",
]


def snapshot_all_nodes():
    """节点快照（``INTERFACE_DESIGN.md`` §7）：摘要 / state / success_rate /
    latency_ema / account_count。

    探测登记处（``utils.proxy_probe``）持有状态与两个累计计数；成功率与延迟的
    对外名字在这里补上——§7 的消费方（管理面板、W6 的节点列表）读的是这一份。

    ``success_rate`` 是**进程内**探针的成功占比（成功 / 成功+失败）；从未探过的
    节点是 ``None`` 而不是 0：0% 与「没测过」在面板上是两件事，后者不该被当成
    一个坏节点。``latency_ema`` 沿用探测侧那只从**成功**探针喂出来的 EWMA——
    把超时（60s）和拒绝（1ms）混进同一个均值，会让一个抖动的节点看起来最快。

    只读：不改状态、不建记录、不触发探测；代理 URL 与凭据不出现在行里（§7.2）。
    """
    rows = []
    for row in _raw_snapshot_all_nodes():
        success = int(row.get("probe_success_count") or 0)
        failure = int(row.get("probe_failure_count") or 0)
        total = success + failure
        enriched = dict(row)
        enriched["success_rate"] = round(success / total, 4) if total else None
        enriched["latency_ema"] = row.get("latency_ms")
        rows.append(enriched)
    return rows
