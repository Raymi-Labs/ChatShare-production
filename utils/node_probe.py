"""Production node probe: the two-tier target of ``INTERFACE_DESIGN.md`` §4.3.4, plus the
startup wiring that makes the wave-2 schedulers live code.

Why this module exists at all
-----------------------------
``utils/proxy_probe.py`` (W2-C) deliberately never opens a socket: it takes the probe as an
injected ``async callable(proxy_url) -> bool`` and says so — "the probe target is a product
decision (§4.3.4 two-tier probing) and the transport belongs to whichever layer owns it".
This module is that other layer. It owns exactly three things the state machine refused to:

  1. **What** a probe asks (the two tiers below),
  2. **How hard** it asks (concurrency and stagger, so a 50-node pool is not 50 connections
     opened in the same millisecond),
  3. **Who starts it** (``start_probe_scheduler`` / ``register_migration_job``, called from
     ``api/chat2api.app_start`` the way ``seed_expiry`` and ``antiban_heal`` are).

The two tiers (``INTERFACE_DESIGN.md`` §4.3.4: "第一级最小可达性探测；第二级打目标站点
轻量端点，同时拿到出口 IP 与地区")
--------------------------------------------------------------------------------------
::

    tier 1   http://cp.cloudflare.com/generate_204          plaintext, 204, no body
             └─ 出口能不能把一个请求送出去、拿回一个非错误响应。没有 TLS 握手，最便宜。
    tier 2   {configured upstream}/cdn-cgi/trace            HTTPS, plain text key=value
             └─ 产品真正走的那条路通不通 + 出口 IP + 出口地区，一次请求三件事。

Tier 1 gates tier 2: a node that cannot carry a plaintext request is not worth a TLS
handshake. Tier 2 is the verdict — it is the path real traffic takes.

Why ``/cdn-cgi/trace``: it is served by the Cloudflare edge that fronts the configured
upstream, it is a few hundred bytes of plain text, it needs no credentials, and it answers
with the *exit* identity (``ip=`` / ``loc=`` / ``colo=``) rather than the proxy host's.
That last property is what makes it worth more than a 200: the same request that proves
reachability also proves which country the node actually exits from.

Verdicts, and what is deliberately not one
------------------------------------------
Transport failures (connect refused, timeout, TLS, DNS) fail. A rejection aimed at the
*node* fails: 403 / 407 / 429 from the target. A probe carries no account credentials, so
those codes can only be about the exit IP — the account-vs-IP attribution question that
``ALGORITHM_PROXY.md`` §9 defers to the antiban layer does not exist here. Everything else
that arrives (404 on a mirror that has no ``/cdn-cgi/trace``, a 5xx from the site itself) is
**reachability**: the node carried a request to the site and got a response. Blaming a node
for the site's outage is how a probe turns one upstream problem into a whole-pool outage.

No upstream configured
----------------------
``configs`` makes "explicitly empty ``CHATGPT_BASE_URL``" a hard constraint: callers must
fail locally and never fall back to ``chatgpt.com``, because that re-opens an outbound path
the operator explicitly closed. The probe obeys it — with no configured target, tier 2 is
skipped and tier 1 (a generic reachability endpoint, not the product's upstream) decides.

Measurements are not weights
----------------------------
Probe outcomes deliberately do **not** go into ``utils/proxy_health``. W2-C split the two
registries on purpose ("one record cannot serve both semantics"): ``proxy_health`` holds the
*weights* used to pick an exit for a request, the three-state registry holds whether a node
may take accounts. Feeding probe failures into the weights would double-count one fault
(request failure + probe failure) and let a probe degrade a node that is serving users fine.
"""

from __future__ import annotations

import asyncio
import random
import threading
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

from utils import configs
from utils.Client import Client
from utils.Logger import logger
from utils.proxy_probe import ProbeScheduler

__all__ = [
    "TIER1_URL",
    "probe_node",
    "trace_url",
    "node_pool",
    "throttled",
    "last_measurement",
    "migration_job",
    "register_migration_job",
    "start_probe_scheduler",
    "stop_probe_scheduler",
    "probe_scheduler",
]

# Tier 1: Cloudflare's 204 endpoint. Plaintext HTTP, no body, no auth, anycast — one
# round trip answers "can this exit put a request on the internet and get an answer".
TIER1_URL = "http://cp.cloudflare.com/generate_204"
TIER1_TIMEOUT_S = 4.0

# Tier 2 rides the configured upstream (see ``trace_url``), so only the path is fixed here.
TIER2_PATH = "/cdn-cgi/trace"
TIER2_TIMEOUT_S = 6.0

# Target-site statuses that are about the node, not the moment: 403 (challenge/ban on this
# exit), 429 (rate limit on this exit), 407 (the proxy itself wants credentials we did not
# send). See the module docstring for why a probe's 403 is unambiguous.
_REJECT_STATUS = frozenset({403, 407, 429})

# Probing is ``asyncio.gather`` over every node (W2-C's semantics, left alone). Four at a
# time and a quarter-second of jitter is enough to keep a small pool prompt and a large one
# from firing its whole connection budget at the upstream in one tick.
_MAX_CONCURRENT_PROBES = 4
_PROBE_STAGGER_S = 0.25

# Migration sweep cadence. ``configs.py`` has no parameter for it yet (W3-A adds the
# threshold parameters, not this one), so it is read with a default and can be set later
# without touching this module.
_DEFAULT_MIGRATE_INTERVAL_S = 60
_MIN_INTERVAL_S = 15


def _redact(proxy_url: Optional[str]) -> str:
    """``redact_proxy`` from the antiban guard (§7.2: correlate, never reverse).

    Imported inside the function like ``proxy_probe`` and ``bucket`` do: the helper is six
    lines, and a module-level edge into the guard would drag the whole antiban stack onto
    the import path of anything that only wants the probe.
    """
    try:
        from utils.antiban.guard import redact_proxy
        return redact_proxy(proxy_url)
    except Exception:  # pragma: no cover - guard 不可用时也不回显原值
        return "proxy:?"


def _error_label(exc: BaseException) -> str:
    """Exception label that cannot echo the proxy URL back (see guard.py)."""
    try:
        from utils.antiban.guard import redacted_error_label
        return redacted_error_label(exc)  # type: ignore[arg-type]
    except Exception:  # pragma: no cover
        return type(exc).__name__


def _param(name: str, fallback: float) -> float:
    """Read a configuration parameter, upper- or lower-case, non-numeric means default.

    Mirrors ``proxy_probe._param`` / ``bucket._config_param``: both spellings are honoured
    (``configs.py`` uses ``pow_difficulty`` and ``POW_DIFFICULTY``), and a configuration
    error is logged rather than raised.
    """
    raw = None
    attr = name
    for attr in (name, name.lower()):
        raw = getattr(configs, attr, None)
        if raw is not None:
            break
    if raw is None:
        return float(fallback)
    try:
        return float(raw)
    except (TypeError, ValueError):
        logger.warning(
            f"[proxy][probe] ignoring non-numeric configs.{attr}={raw!r}; "
            f"using default {fallback}"
        )
        return float(fallback)


# ---------------------------------------------------------------------------
# Targets
# ---------------------------------------------------------------------------


def trace_url() -> Optional[str]:
    """Tier 2's URL: the configured upstream plus ``/cdn-cgi/trace``; ``None`` without one.

    An explicitly empty ``CHATGPT_BASE_URL`` means "no upstream", and ``configs`` requires
    callers to fail locally instead of falling back to a public host -- the fallback would
    re-open outbound traffic the operator switched off and send it somewhere unrelated to
    the configuration. The probe follows the same rule: no configured target, no tier 2.

    The *first* configured base is used rather than a random one (``pick_chatgpt_base_url``
    randomises). Latency is the node ranking's secondary key (§5), and it is only comparable
    across nodes if every node is measured against the same target; a random upstream would
    fold "different target" into "different speed".
    """
    bases = [str(url).strip() for url in (getattr(configs, "chatgpt_base_url_list", None) or [])
             if str(url or "").strip()]
    if not bases:
        return None
    base = bases[0]
    if "://" not in base:
        base = "https://" + base
    parsed = urlparse(base)
    if not parsed.netloc:
        return None
    return f"{parsed.scheme or 'https'}://{parsed.netloc}{TIER2_PATH}"


def node_pool() -> List[str]:
    """Every node that may carry traffic, deduplicated, session templates excluded.

    Two sources, both of which are real exits:

      * ``routing.proxies`` -- the truth source for buckets and bindings
        (``bucket._sync_from_routing`` / ``resync_from_routing`` decide a bucket is dead by
        looking at exactly this list);
      * ``configs.proxy_url_list`` -- the deployment-level exits used when an account has no
        binding (``gateway.share`` picks from it).

    Missing a live exit here is not neutral: an unprobed node reads ``healthy`` (fail-open,
    §3 ruling 4), so anything left out keeps taking accounts with an unknown health record.

    ``{}`` templates are skipped. They are session-rotating URLs: probing one asks the
    provider for a brand-new session instead of measuring the node, which measures nothing
    and pays for a session. The routing pool never contains them; a legacy
    ``PROXY_URL`` entry might.
    """
    urls: List[str] = []
    try:
        from utils.routing import get_routing_config
        for proxy in get_routing_config().get("proxies", []) or []:
            url = (proxy or {}).get("proxy_url")
            if url:
                urls.append(str(url).strip())
    except Exception as exc:  # noqa: BLE001 - 池子读不到时退回部署级列表
        logger.warning(f"[proxy][probe] node pool unreadable from routing: {_error_label(exc)}")
    for url in getattr(configs, "proxy_url_list", None) or []:
        if url:
            urls.append(str(url).strip())
    skipped = 0
    pool: List[str] = []
    for url in dict.fromkeys(urls):
        if not url:
            continue
        if "{}" in url:
            skipped += 1
            continue
        pool.append(url)
    if skipped:
        logger.info(f"[proxy][probe] skipped {skipped} session-template node url(s)")
    return pool


# ---------------------------------------------------------------------------
# Throttling
# ---------------------------------------------------------------------------


def throttled(
    probe: Callable[[str], Awaitable[bool]],
    *,
    max_concurrency: int = _MAX_CONCURRENT_PROBES,
    stagger_s: float = _PROBE_STAGGER_S,
) -> Callable[[str], Awaitable[bool]]:
    """Cap how many probes are in flight at once and spread their start times.

    ``probe_all`` gathers every node at once, which is fine for five nodes and is a small
    self-inflicted incident at fifty: the whole pool would hit the upstream from every exit
    in the same tick, which is both a burst on our side and a pattern nobody can explain
    while reading the provider's connection log.

    The jitter is applied *before* the semaphore, so the coroutines wake up staggered and
    queue, rather than all piling onto the semaphore at the same instant.
    """
    limit = max(1, int(max_concurrency))
    semaphore = asyncio.Semaphore(limit)

    async def limited(proxy_url: str) -> bool:
        if stagger_s > 0:
            await asyncio.sleep(random.uniform(0.0, float(stagger_s)))
        async with semaphore:
            return await probe(proxy_url)

    return limited


# ---------------------------------------------------------------------------
# Measurement record (in-process; §7.1 read surface)
# ---------------------------------------------------------------------------

# proxy_url -> last probe record. Keyed by the raw URL for the same reason
# ``proxy_probe._nodes`` is: the raw endpoint stays inside this process, and every row that
# leaves it goes through ``_redact`` first.
_measurements: Dict[str, Dict[str, Any]] = {}
_measure_lock = threading.Lock()


def _record(proxy_url: str, *, ok: bool, tier: int, latency_ms: float,
            detail: Dict[str, Any]) -> None:
    record = {
        "ok": bool(ok),
        "tier": int(tier),
        "latency_ms": round(float(latency_ms), 2),
        "ts": time.time(),
    }
    record.update(detail)
    with _measure_lock:
        _measurements[str(proxy_url)] = record
    from utils import proxy_observations
    proxy_observations.record(proxy_url, record)


def last_measurement(proxy_url: str) -> Optional[Dict[str, Any]]:
    """The most recent probe's raw reading for one node, or ``None``.

    This is where the *last sample* lives -- exit ip, exit country, which tier answered.
    ``proxy_probe.snapshot_all_nodes()`` next door carries the latency EWMA and the state;
    the two are different readings of the same node, not two copies of one.

    ``exit_ip`` is part of the record on purpose (§4.3.4 wants the exit identity on screen)
    but is deliberately kept out of logs and snapshots: it is the node's public face, and
    §7.2's rule is that a node appears outside this process as a digest only.

    Returns a copy: callers are reporters, not writers of the measurement.
    """
    with _measure_lock:
        record = _measurements.get(str(proxy_url))
        return dict(record) if record else None


# ---------------------------------------------------------------------------
# The probe itself
# ---------------------------------------------------------------------------


def _parse_trace(body: Any) -> Dict[str, Any]:
    """Pull ``ip`` / ``loc`` / ``colo`` out of a ``/cdn-cgi/trace`` body.

    Bounded parse: the body is a handful of ``key=value`` lines, so only the first lines are
    read and only three keys are kept. A body that is not the trace (a challenge page, an
    error page) yields nothing rather than an exception -- the transport already answered.
    """
    if not isinstance(body, str) or not body:
        return {}
    fields: Dict[str, str] = {}
    for line in body.splitlines()[:32]:
        key, sep, value = line.partition("=")
        if sep and key in ("ip", "loc", "colo"):
            fields[key] = value.strip()
    identity: Dict[str, Any] = {}
    ip = fields.get("ip")
    if ip and len(ip) <= 64:
        identity["exit_ip"] = ip
    loc = (fields.get("loc") or "").upper()
    if len(loc) == 2 and loc.isalpha():
        identity["exit_country"] = loc
    colo = fields.get("colo")
    if colo and len(colo) <= 8:
        identity["colo"] = colo
    return identity


def _record_country(proxy_url: str, country: Optional[str]) -> None:
    """Hand a measured exit country to the geo cache, but only where geo lookups are on.

    The geo cache is read on the request path (``guard.acquire_context`` takes
    ``accept-language`` / ``oai-language`` / timezone from it, ``fingerprint`` takes the
    account's timezone from it), and ``IP_GEO_PROVIDER`` is the operator's switch for
    "derive locale from IP". A health probe must not reach past that switch and quietly
    change the headers of every request.

    With the switch on, this is the same intent with better evidence: the country here comes
    from the **exit IP's own report**, where ``geo.get_geo`` resolves the proxy hostname and
    asks a third party about that address -- for a node whose exit rotates, the hostname is
    not where the traffic leaves from.
    """
    if not country:
        return
    if str(getattr(configs, "ip_geo_provider", "") or "").strip().lower() != "ip-api":
        return
    try:
        from utils.antiban import geo as antiban_geo
        antiban_geo.record_measured_country(proxy_url, country)
    except Exception as exc:  # noqa: BLE001 - 地域记录是探测的副产品
        logger.debug(f"[proxy][probe] geo record failed for {_redact(proxy_url)}: "
                     f"{_error_label(exc)}")


async def _discard(client: Client) -> None:
    """Give the probe's connection back as a closed one, not as a pool entry.

    Probes come once a minute per node, so reusing the socket buys nothing, while leaving it
    in the shared pool would hold a keep-alive connection to a node for a whole idle TTL.
    """
    try:
        await client.discard()
    except Exception as exc:  # pragma: no cover - 归还失败不改变探测结论
        logger.debug(f"[proxy][probe] client discard failed: {_error_label(exc)}")


async def _probe_tiers(client: Client, proxy_url: str) -> Tuple[bool, int, Dict[str, Any]]:
    """Run both tiers. Returns ``(ok, tier_that_decided, detail)``."""
    try:
        tier1 = await client.get(TIER1_URL, timeout=TIER1_TIMEOUT_S)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 传输失败就是探测失败
        return False, 1, {"error": _error_label(exc)}
    status1 = int(getattr(tier1, "status_code", 0) or 0)
    if not 200 <= status1 < 400:
        return False, 1, {"status": status1}

    target = trace_url()
    if target is None:
        # No configured upstream: tier 1 already answered reachability, and tier 2 must not
        # invent a target (see ``trace_url``).
        return True, 1, {"status": status1, "tier2": "skipped"}

    try:
        tier2 = await client.get(target, timeout=TIER2_TIMEOUT_S)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001
        return False, 2, {"error": _error_label(exc)}
    status2 = int(getattr(tier2, "status_code", 0) or 0)
    if status2 <= 0:
        return False, 2, {"error": "no_response"}
    if status2 in _REJECT_STATUS:
        return False, 2, {"status": status2}
    identity = _parse_trace(getattr(tier2, "text", None))
    _record_country(proxy_url, identity.get("exit_country"))
    return True, 2, {"status": status2, **identity}


async def probe_node(proxy_url: str) -> bool:
    """Probe one node. Returns whether it can carry a request to the target site.

    Never raises for a node: a probe that blows up is a failed probe, and (in the startup
    path) an exception escaping here would be a process that cannot boot because a proxy was
    down. ``asyncio.CancelledError`` is the one exception that propagates -- cancellation is
    the caller's decision, not a node's verdict.
    """
    started = time.perf_counter()
    client: Optional[Client] = None
    ok = False
    tier = 0
    detail: Dict[str, Any] = {}
    try:
        client = Client(proxy=proxy_url, timeout=TIER2_TIMEOUT_S)
        ok, tier, detail = await _probe_tiers(client, proxy_url)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 建客户端失败同样是节点不可用
        detail = {"error": _error_label(exc)}
    finally:
        if client is not None:
            await _discard(client)
    _record(proxy_url, ok=ok, tier=tier, latency_ms=(time.perf_counter() - started) * 1000.0,
            detail=detail)
    if not ok:
        reason = detail.get("status") or detail.get("error") or "unknown"
        logger.warning(
            f"[proxy][probe] {_redact(proxy_url)} failed at tier {tier}: {reason}"
        )
    return ok


# ---------------------------------------------------------------------------
# Startup wiring (§3 ruling 4's compensating clause lives here)
# ---------------------------------------------------------------------------

_probe_scheduler: Optional[ProbeScheduler] = None
_probe_task: Optional[asyncio.Task] = None


async def start_probe_scheduler(*, interval_s: Optional[float] = None) -> Optional[ProbeScheduler]:
    """Start the periodic probe, with the first sweep beginning **immediately**.

    ``ALGORITHM_PROXY.md`` §3 ruling 4 reads an unprobed node as ``healthy`` and pays for it
    with a compensating clause: the startup path must run the first sweep as early as
    possible, because until it does, a dirty node keeps taking accounts with nothing known
    against it. Awaiting that sweep here would be the wrong fix -- it needs the network, and
    a pool of unreachable nodes would hold startup for one timeout per batch. ``start()``
    creates the task and returns: the loop schedules the sweep as soon as startup yields,
    and slow or dead nodes delay only the sweep.

    Never raises: the caller is a startup hook, and no proxy is worth a process that cannot
    boot. Idempotent: a second call returns the running scheduler instead of stacking a
    second probe loop on top of the first. ``interval_s`` overrides the configured period
    (tests, and any future per-deployment override).
    """
    global _probe_scheduler, _probe_task
    if not getattr(configs, "enable_antiban", False):
        return None
    if _probe_task is not None and not _probe_task.done():
        return _probe_scheduler
    try:
        from utils.antiban import bucket as antiban_bucket
        scheduler = ProbeScheduler(
            # A callable, not a list: the pool changes under us (proxies added or retired),
            # and reading it fresh each sweep is what keeps a new node from staying unprobed.
            nodes=node_pool,
            probe=throttled(probe_node),
            # §3: a node that turns unusable hands over its accounts so §5 can migrate them.
            evacuate=antiban_bucket.evacuate_node,
            interval_s=interval_s,
        )
        _probe_task = scheduler.start()
        _probe_scheduler = scheduler
        logger.info(
            f"[proxy][probe] scheduler started: interval={scheduler.interval_s:g}s, "
            f"{len(node_pool())} node(s) in the pool"
        )
        return scheduler
    except Exception as exc:  # noqa: BLE001 - 探测接线失败不能拦住进程启动
        logger.error(f"[proxy][probe] scheduler start failed: {_error_label(exc)}")
        return None


async def stop_probe_scheduler() -> None:
    """Stop the probe loop. Idempotent; used by tests and by any future shutdown hook."""
    global _probe_scheduler, _probe_task
    scheduler, _probe_scheduler = _probe_scheduler, None
    _probe_task = None
    if scheduler is None:
        return
    try:
        await scheduler.stop()
    except Exception as exc:  # pragma: no cover - 停机路径不该抛
        logger.debug(f"[proxy][probe] scheduler stop failed: {_error_label(exc)}")


def probe_scheduler() -> Optional[ProbeScheduler]:
    """The running probe scheduler, or ``None`` when it is not up.

    Read-only handle: "is the probe actually running?" is the first question an operator
    asks when node health looks stale (§7.1), and it is the only way to answer it without
    reaching into module privates.
    """
    return _probe_scheduler


def migration_interval_s() -> int:
    """Migration sweep cadence, floored so a misconfigured value cannot busy-loop."""
    value = int(_param("NODE_MIGRATE_INTERVAL_S", _DEFAULT_MIGRATE_INTERVAL_S))
    if value < _MIN_INTERVAL_S:
        logger.warning(
            f"[proxy][migrate] NODE_MIGRATE_INTERVAL_S={value} is below {_MIN_INTERVAL_S}s; "
            f"using {_MIN_INTERVAL_S}s"
        )
        return _MIN_INTERVAL_S
    return value


async def migration_job() -> Dict[str, Any]:
    """Scheduler entry point for one migration sweep. Never raises.

    An exception out of a scheduled job is a scheduler-level incident, so it is logged and
    swallowed here -- same discipline as ``payment_reconcile.reconcile_job``. ``bucket`` is
    imported at call time because the module is imported at startup, when the antiban stack
    may not be loaded yet.
    """
    from utils.antiban import bucket as antiban_bucket
    try:
        return await antiban_bucket.migrate_unhealthy_accounts()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - 一轮迁移失败不该摘掉定时任务
        logger.error(f"[proxy][migrate] sweep failed: {_error_label(exc)}")
        return {}


def register_migration_job(scheduler: Any, *, interval_s: Optional[int] = None) -> Optional[str]:
    """Put the migration sweep on the application's ``AsyncIOScheduler``. Returns the job id.

    Same scheduler as ``seed_expiry`` / ``antiban_heal``, so ``max_instances`` / ``coalesce``
    mean the same thing for all of them. The job takes no probe: the sweep's "measure a round"
    step (§5) is already served by the standing probe scheduler, which refreshes every node's
    latency once per interval -- running a second measurement round from the sweep would
    re-probe the pool and double-count the results into the state machine.

    Returns ``None`` when antiban is off, when registration fails, or when the job is already
    on the scheduler; never raises (it is called from startup).
    """
    if not getattr(configs, "enable_antiban", False):
        return None
    seconds = int(interval_s) if interval_s is not None else migration_interval_s()
    try:
        from utils.antiban import bucket as antiban_bucket  # noqa: F401  (fail fast if absent)
        scheduler.add_job(
            id="antiban_migrate", func=migration_job, trigger="interval",
            seconds=max(int(seconds), _MIN_INTERVAL_S), max_instances=1, coalesce=True,
            replace_existing=True,
        )
    except Exception as exc:  # noqa: BLE001
        logger.error(f"[proxy][migrate] scheduler registration failed: {_error_label(exc)}")
        return None
    logger.info(f"[proxy][migrate] sweep scheduled every {seconds}s")
    return "antiban_migrate"
