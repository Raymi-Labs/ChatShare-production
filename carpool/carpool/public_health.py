"""Periodic account health for the public pool (T1).

The public site never ran the health loop that ``carpool/app.py`` runs, so
``account_health`` stopped updating (last probe 2026-11-01) and admission could
not tell a dead account from a live one. This reuses the existing probe and
classifier unchanged:

* ``health.due_on`` picks due accounts (same cadence, MIN_GAP and BATCH),
  limited to the tiers the public pool actually offers (``public_breaker.TIERS``,
  Free included) before the batch limit;
* ``mirror.probe`` asks the mirror to probe with the account's own jar/egress;
* ``health.record_on`` classifies and records.

Breaker accounts and every account the health gate holds out additionally get
a confirming probe every ``BREAKER_RECHECK`` seconds, and every probe result
feeds ``public_breaker.probe_result_on``. Requested accounts (a breaker signal)
are probed on the next tick. Those extra probes never add to
``consecutive_bad``; only the normal cadence does (``probe_once``).

The probe must reach the mirror over the private compose network: both public
ingresses answer every ``/internal/`` path with 404 (measured on acceptance,
2026-11-03), and neither public compose sets ``CARPOOL_MIRROR_INTERNAL``. When
that variable is unset, ``PUBLIC_MIRROR_INTERNAL`` (the ``mirror`` service of
the same compose project) is used for probes.

## P0.4：公益循环默认开启

控制面已经覆盖全部账号的健康采集（见 `SINGLE_POOL_DESIGN.md` P0.4），但公益
目录当前仍读本地 `account_health`。在目录改读控制面之前关掉本循环，会让目录
永久停留在陈旧结论，所以**默认保持运行**（未设置 = 开，与部署前一致）。

只有显式设置 `CARPOOL_PUBLIC_HEALTH_LOOP=0/false/no/off` 才停。判断只看环境
变量，不看文件是否存在。

**什么时候应该显式关**：等公益目录（及准入/展示）改读控制面之后，再打开这个
关闭开关；在此之前不要关。

`public_web` 里的协程始终会被调度（那一层不在本轮改动范围），开关关闭时
`tick()` 直接返回，不探测、不写 `account_health`、不打心跳。启动时模块会打
一行日志说明当前是开还是关。
"""
from __future__ import annotations

import asyncio
import logging
import os

from . import clock, health, heartbeat, mirror, public_breaker
from .config import settings

log = logging.getLogger(__name__)

TICK_SECONDS = 60
CONCURRENCY = 2
BREAKER_RECHECK = 300
PUBLIC_MIRROR_INTERNAL = 'http://mirror:8899'

# 公益健康循环开关。默认不设置 = 开启（保持部署前行为）。
LOOP_ENV = "CARPOOL_PUBLIC_HEALTH_LOOP"


def loop_enabled() -> bool:
    """公益自己的健康循环是否打开（默认开启）。

    只有显式 `0/false/no/off` 才关闭；未设置、空值、未知值都按开启处理。
    默认开是刻意的：公益目录还读本地 `account_health`，在目录改读控制面之前
    停写会让结论永久停留在旧值。
    """
    raw = (os.environ.get(LOOP_ENV) or "").strip().lower()
    return raw not in ("0", "false", "no", "off")


def announce() -> None:
    """启动日志：明确打印循环和 `account_health` 写入现在是什么状态。"""
    log.info(
        "public health: loop=%s (%s unset means on; 0/false/no/off stops); "
        "account_health=%s (%s unset means writable; 0/false/no/off means read-only)",
        "on" if loop_enabled() else "off",
        LOOP_ENV,
        "writable" if health.writes_allowed() else "read-only",
        health.ACCOUNT_HEALTH_WRITE_ALLOW_ENV)


# 进程启动（首次导入）时就把当前模式打出来，避免“以为它在跑/以为它停了”。
announce()


def probe_route() -> str:
    """Configured internal address, else the same-compose mirror service."""
    return settings.mirror_internal or PUBLIC_MIRROR_INTERNAL


async def probe_once(db, account_id: str, *, on_cadence: bool = True, guard=None) -> str:
    """Probe and record one account.

    * ``on_cadence=False`` marks a probe outside the normal 2-6 h cadence
      (recheck, signal-requested probe): its bad result does not add to
      ``consecutive_bad``, so rechecks every few minutes cannot turn a soft
      limit into ``anonymous_credential`` (review F3).
    * A held-out account (latest probe unhealthy) is released only by a probe
      whose session is healthy. Inconclusive results keep it held: with
      rechecks every few minutes, letting them overwrite the verdict would put
      truly dead accounts back into admission on every transient error.
    * A healthy session seen through a drifted egress is recorded
      ``egress_drift`` (flagged for a person, as before T1; the slot egress
      check in ``serviceability`` is a separate gate) but counts as ``ok`` for
      the health gate and the breaker. Before this, such an account stayed
      held for as long as the drift lasted.
    """
    hold = public_breaker.UNHEALTHY
    result = await mirror.probe(account_id, probe_route())
    def commit(c):
        if guard is not None and not guard(c):
            return 'account_changed'
        at = clock.now()
        if result is None:
            health.record_probe_failed(c, account_id, '镜像不可达', at, hold=hold, hold_api_401=True)
            state = 'probe_failed'
        else:
            state = health.record_on(c, account_id, result, at, accumulate=on_cadence,
                                     hold=hold, hold_api_401=True)
        verdict = 'ok' if state == 'egress_drift' and health.session_ok(result) else state
        if state != health.READ_ONLY:
            public_breaker.probe_result_on(c, account_id, verdict, at)
        return state
    return await db.run(commit)


async def tick(db, requested: set[str]) -> dict:
    # 显式关闭（0/false/no/off）：不探测、不写 account_health、不打心跳。
    # `public_web` 仍会调度这个协程，但关闭时它只是一次空转（见模块文档）。
    if not loop_enabled():
        requested.clear()
        return {}
    now = clock.now()

    # The directory offers Free accounts to new visitors, so Free must be
    # probed on the same cadence as Plus/Pro: a stale `ok` or `unchecked` Free
    # row otherwise looks admissible while the account may be dead. The tier
    # filter still runs in SQL before the batch limit, so a tier outside the
    # public pool cannot fill every batch.
    due = await db.read(lambda c: health.due_on(c, now, tiers=public_breaker.TIERS))
    confirm = await db.read(lambda c: public_breaker.recheck_due_on(c, now, BREAKER_RECHECK))
    forced = set(requested)
    requested.clear()
    order = []
    for account_id in [*forced, *confirm, *due]:
        if account_id not in order:
            order.append(account_id)
    if not order:
        await db.run(lambda c: heartbeat.beat_on(c, now, '本轮没有到期的号', name=heartbeat.HEALTH))
        return {}
    gate = asyncio.Semaphore(CONCURRENCY)
    # A recheck whose normal due time has passed is the cadence probe: it may
    # add to consecutive_bad. MIN_GAP keeps such accounts out of ``due``
    # because rechecks keep checked_at fresh.
    cadence = set(due) | set(await db.read(lambda c: [r[0] for r in c.execute(
        'SELECT account_id FROM account_health WHERE next_due_at<=? AND account_id IN ({})'.format(','.join('?' * len(order))), (now, *order))]))

    async def one(account_id):
        async with gate:
            return await probe_once(db, account_id, on_cadence=account_id in cadence)

    states = await asyncio.gather(*(one(a) for a in order))
    tally: dict[str, int] = {}
    for state in states:
        tally[state] = tally.get(state, 0) + 1
    note = ' · '.join(f'{k} {v}' for k, v in tally.items())
    await db.run(lambda c: heartbeat.beat_on(c, clock.now(), note, name=heartbeat.HEALTH))
    log.info('public health: probed %d (%s)', len(order), note)
    return tally
