"""Passive account breaker for the public pool (T1).

The mirror reports two strong, per-account signals it already observes on
authorized seat traffic:

* ``anonymous_document``: the upstream page served for a seat is the signed-out
  shell (no account data). The upstream frontend then shows its own login
  dialog, which users read as "I must log in with my own account".
* ``core_401``: a core API (``me``, ``conversation``, ``settings/user``) answered
  401 for a seat.

A tripped account is held out of *new* admissions only. Existing seats are not
cut; the mirror shows them a local notice instead of the upstream login.

State machine::

    (none) --signal threshold--> suspect --probe ok--> (none)
                                    |
                                    +--probe unhealthy--> dead --2 ok probes--> (none)

``MODE`` comes from ``CARPOOL_BREAKER_MODE``:

* ``shadow``: breaker rows are recorded and audited but never hold an
  account out. **The health gate still holds** in shadow: a Plus/Pro account
  whose latest probe confirms authentication failure gets no new
  admissions, and seated tabs are told it is unavailable.
* ``enforce``: the health gate, plus tripped breaker accounts.
* ``off`` (default, also for unknown values): passive signals and breaker rows
  do not exclude accounts. Confirmed authentication failures still do. Health
  isolation is independent of passive breaker configuration.

Every account the gate holds out is re-probed every ``public_health.BREAKER_RECHECK``
seconds, so a wrong verdict clears in minutes (``recheck_due_on``).

Thresholds:

* ``anonymous_document``: two within the window. A one-signal threshold was
  tried on 2026-11-03 and withdrawn the same day: the data behind it came from
  production, which did not carry the signal yet, so it could not show the
  false positives. In acceptance the first detector read every healthy
  Plus/Pro page as anonymous. The threshold goes back to the user only after
  the criterion is validated on real samples.
* ``core_401`` is easier to trigger by accident, so it keeps the higher bar.
* Free accounts are out of the passive signal path (``SIGNAL_TIERS``): their
  upstream page is often anonymous by design (..247735 and ..3b5625 had 20 such
  episodes in the same window while every send succeeded), so page anonymity
  cannot be read as a Free death signal. They are, however, inside the health
  loop and health isolation (``HEALTH_TIERS``): the directory offers them to new
  visitors, so a stale or dead Free account must be probed and held out exactly
  like a paid one.
"""
from __future__ import annotations

import os

from . import audit

ANON_WINDOW = 120
ANON_THRESHOLD = 2          # two anonymous documents within the window
CORE_401_WINDOW = 60
CORE_401_THRESHOLD = 5      # five core 401s ...
CORE_401_SEATS = 2          # ... from at least two distinct seats
SIGNAL_KEEP = 3600
DEAD_RECOVERY_PROBES = 2
UNHEALTHY = ('session_dead', 'anonymous_credential')
KINDS = ('anonymous_document', 'core_401')
# 公益健康循环与健康隔离覆盖的档位。Free 必须在内：目录会把 Free 展示给新
# 访客，不探它就分不清「活着的 Free」和「陈旧 ok / unchecked 的死号」。
HEALTH_TIERS = ('free', 'plus', 'pro')
# 被动 breaker 信号仍只覆盖 Plus/Pro。Free 的上游页面经常本来就是匿名的
# （..247735 / ..3b5625 在同一窗口里有 20 次 anonymous 记录，而每次发送都成功），
# 把页面匿名当成 Free 的死亡信号会不断误伤；健康探测是另一条独立判据。
SIGNAL_TIERS = ('plus', 'pro')
# 兼容既有调用名：public_health 和健康隔离都按这个集合工作。
TIERS = HEALTH_TIERS


def mode() -> str:
    """Unset or unknown disables passive signals, not confirmed-auth isolation."""
    value = os.environ.get('CARPOOL_BREAKER_MODE', 'off').strip().lower()
    return value if value in ('shadow', 'enforce', 'off') else 'off'


def _trip_on(c, account_id, reason, at, shadow):
    row = c.execute('SELECT state FROM pb_account_breaker WHERE account_id=?', (account_id,)).fetchone()
    if row is not None:
        return row['state']
    c.execute('INSERT INTO pb_account_breaker(account_id,state,reason,shadow,tripped_at,updated_at) '
              "VALUES (?,'suspect',?,?,?,?)", (account_id, reason, int(shadow), at, at))
    audit.record_on(c, 'breaker', 'pool.breaker.suspect', account_id,
                    ('shadow ' if shadow else '') + reason, at)
    return 'suspect'


def signal_on(c, account_id, kind, seat, at, *, current_mode=None) -> str:
    """Record one signal; trip the account when its window threshold is met.

    Returns the breaker state after the signal ('' when not tripped).
    """
    current_mode = current_mode or mode()
    if current_mode == 'off' or kind not in KINDS or not account_id or not has_tables(c):
        return ''
    row = c.execute('SELECT tier FROM accounts WHERE account_id=?', (account_id,)).fetchone()
    if row is None or row['tier'] not in SIGNAL_TIERS:
        return ''
    c.execute('INSERT INTO pb_breaker_signals(account_id,kind,seat,at) VALUES (?,?,?,?)',
              (account_id, kind, str(seat or '')[:80], at))
    c.execute('DELETE FROM pb_breaker_signals WHERE at<?', (at - SIGNAL_KEEP,))
    shadow = current_mode == 'shadow'
    if kind == 'anonymous_document':
        n = c.execute('SELECT COUNT(*) FROM pb_breaker_signals WHERE account_id=? AND kind=? AND at>?',
                      (account_id, kind, at - ANON_WINDOW)).fetchone()[0]
        if n >= ANON_THRESHOLD:
            return _trip_on(c, account_id, 'anonymous_document x%d/%ds' % (n, ANON_WINDOW), at, shadow)
    else:
        n, seats = c.execute('SELECT COUNT(*),COUNT(DISTINCT seat) FROM pb_breaker_signals '
                             'WHERE account_id=? AND kind=? AND at>?',
                             (account_id, kind, at - CORE_401_WINDOW)).fetchone()
        if n >= CORE_401_THRESHOLD and seats >= CORE_401_SEATS:
            return _trip_on(c, account_id, 'core_401 x%d seats %d/%ds' % (n, seats, CORE_401_WINDOW), at, shadow)
    row = c.execute('SELECT state FROM pb_account_breaker WHERE account_id=?', (account_id,)).fetchone()
    return row['state'] if row else ''


def probe_result_on(c, account_id, state, at) -> str:
    """Apply a health probe result to an open breaker. Returns the new state ('' = cleared)."""
    if not has_tables(c):
        return ''
    row = c.execute('SELECT * FROM pb_account_breaker WHERE account_id=?', (account_id,)).fetchone()
    if row is None:
        return ''
    tag = 'shadow ' if row['shadow'] else ''
    if state == 'ok':
        needed = 1 if row['state'] == 'suspect' else DEAD_RECOVERY_PROBES
        ok = row['ok_probes'] + 1
        if ok >= needed:
            c.execute('DELETE FROM pb_account_breaker WHERE account_id=?', (account_id,))
            c.execute('DELETE FROM pb_breaker_signals WHERE account_id=?', (account_id,))
            audit.record_on(c, 'breaker', 'pool.breaker.cleared', account_id, tag + 'probe ok x%d' % ok, at)
            return ''
        c.execute('UPDATE pb_account_breaker SET ok_probes=?,updated_at=? WHERE account_id=?', (ok, at, account_id))
        return row['state']
    if state in UNHEALTHY:
        if row['state'] != 'dead':
            c.execute("UPDATE pb_account_breaker SET state='dead',ok_probes=0,updated_at=? WHERE account_id=?",
                      (at, account_id))
            audit.record_on(c, 'breaker', 'pool.breaker.dead', account_id, tag + 'probe ' + state, at)
        else:
            c.execute('UPDATE pb_account_breaker SET ok_probes=0,updated_at=? WHERE account_id=?', (at, account_id))
        return 'dead'
    # Inconclusive (soft limit, transport, upstream error): keep holding, reset the streak.
    c.execute('UPDATE pb_account_breaker SET ok_probes=0,updated_at=? WHERE account_id=?', (at, account_id))
    return row['state']


def has_tables(c) -> bool:
    """Schema 37 present. Older schemas (mid-upgrade, rollback) behave as no breaker."""
    return c.execute("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name IN "
                     "('pb_account_breaker','pb_breaker_signals','pb_affinity_misses')").fetchone()[0] == 3


def held_out_on(c, current_mode=None) -> set[str]:
    """Confirmed auth failures are always excluded; passive breaker is optional."""
    current_mode = current_mode or mode()
    # 健康隔离覆盖健康循环探到的全部档位（含 Free）。Free 现在也在循环里，
    # 一条 unhealthy 结论会被同一循环的复探清理，不会再永久扣住账号（review F5）。
    held = {r[0] for r in c.execute(
        'SELECT h.account_id FROM account_health h JOIN accounts a ON a.account_id=h.account_id '
        "WHERE (h.state IN (?,?) OR (h.state='api_mismatch' AND h.api_status=401)) AND a.tier IN ({})".format(','.join('?' * len(TIERS))), (*UNHEALTHY, *TIERS))}
    if current_mode != 'off' and has_tables(c):
        held |= {r[0] for r in c.execute('SELECT account_id FROM pb_account_breaker WHERE shadow=0')}
    return held


def recheck_due_on(c, at, gap=300, current_mode=None) -> list[str]:
    """Accounts the health loop covers (``TIERS``, Free included) whose confirming
    probe is due (every ``gap`` seconds).

    Breaker accounts, and every account the health gate holds out (latest probe
    unhealthy) even without a breaker row. Without the second part one wrong
    ``session_dead`` waited for the normal 2-6 h cadence, holding the account
    out the whole time, in shadow too (review F2). A truly dead account stays
    held: its recheck records it unhealthy again, and only ``ok`` releases it
    (``public_health.probe_once``).
    """
    current_mode = current_mode or mode()
    held = ["(h.state IN (?,?) OR (h.state='api_mismatch' AND h.api_status=401))"]
    args = list(UNHEALTHY)
    if has_tables(c):
        held.append('a.account_id IN (SELECT account_id FROM pb_account_breaker)')
    if not held:
        return []
    return [r[0] for r in c.execute(
        "SELECT a.account_id FROM accounts a LEFT JOIN account_health h ON h.account_id=a.account_id "
        "WHERE a.status='active' AND a.tier IN ({}) AND ({}) AND COALESCE(h.checked_at,0)<=? "
        "ORDER BY COALESCE(h.checked_at,0), a.account_id".format(','.join('?' * len(TIERS)), ' OR '.join(held)),
        (*TIERS, *args, at - gap))]


def unavailable_tiers_on(c, eligible_tiers) -> list[str]:
    """Tiers whose every active account is held out (shown as '暂时不可用')."""
    held = held_out_on(c)
    out = []
    for tier, in c.execute("SELECT DISTINCT tier FROM accounts WHERE status='active' AND purpose<>'off'"):
        if tier in eligible_tiers:
            continue
        active = [r[0] for r in c.execute("SELECT account_id FROM accounts WHERE status='active' AND purpose<>'off' "
                                          'AND tier=?', (tier,))]
        if active and all(a in held for a in active):
            out.append(tier)
    return sorted(out)
