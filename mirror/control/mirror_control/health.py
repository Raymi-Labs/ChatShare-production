"""号池健康：探一次、判一次、记下来。

## 判据从哪来

从 `fleet_health.py` 的模块文档来，而那份文档是**三次判错之后**写的：

  * 带存下来的 bearer 问 `/backend-api/me` → 24/25 报活，真机是登录页；
  * 问会话端点能不能换出令牌 → 能换出来，而令牌的 `exp` 是几天前；
  * 找页面里的 `logged-out` 字符串 → 两份变体的 JS 里都有，匿名页被判成登录态。

唯一分辨得出来的是：**页面里有没有账号自己的东西**（`email` / `planType` /
`id":"user-`）。所以 `ok` 的判据是它，不是「API 答了 200」。

`/backend-api/me` 这一发不是白问的：它把**软限流**和**会话死了**分开。
页面被降级成匿名、但 API 仍然答 200，说明会话还活着，过一会儿自己会好——
把它当成死号停掉，是这一整块最贵的误判。反过来，两个都拒（401/403），
才是真的要重新采凭据。

## 探测走镜像

探测不在业务站里发请求：业务站的容器里没有 SOCKS 支持，而**一个号就是一个
出口**。更重要的是，另写一个客户端量的会是另一个东西（见 `upstream.Gate.probe`
的文档）。所以业务站只是问镜像：「用这个号自己的那套东西，问你三个问题」。

## 这里没有任何自动处置

它只写两张表。停号、换出口、重新导出，都要人点（或另一个明确的决定）。
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime

from . import clock, ids
from .db import one

# 白天三十分钟一趟、夜里六小时一趟。商业付费账号失效到感知的窗口
# 从 2 小时压缩到 30 分钟以内；账号数少（~15 个），探测成本可忽略。
DAY_INTERVAL = 30 * clock.MINUTE
NIGHT_INTERVAL = 6 * clock.HOUR
# 北京时间几点到几点算夜里。用户在国内，而这是给人看的节奏。
NIGHT_START, NIGHT_END = 0, 8

# 同一个号两趟之间至少隔这么久：一轮里挑出来一堆号、其中两个都超时的时候，
# 别把同一个号连着探两遍。
MIN_GAP = 90 * clock.MINUTE

# 每轮最多探几个。一台机器一次一轮，多了只是让上游同一秒看到一串请求。
BATCH = 4

# 按号抖动的上限。所有号同一分钟到期、同时出网，在出口那边看起来像一次扫描。
JITTER = 15 * clock.MINUTE

# 探活没发出去（镜像不可达）之后多久再试。这不是号的问题，所以不增加坏计数，
# 只是别等满一个 2 小时的周期才发现镜像回来了。
RETRY_AFTER = 5 * clock.MINUTE

# 历史保留期。和审计一样：30 天足够回答「什么时候开始不对的」。
EVENT_KEEP_DAYS = 30

# 状态 → 后台上的说法。代码里用英文（稳定、可查），页面上写中文。
LABEL = {
    "ok": "正常",
    "soft_limited": "软限流",
    "anonymous_credential": "匿名凭据",
    "session_dead": "会话失效",
    "stale_credential": "凭据待刷新",
    "api_mismatch": "页面/API 不一致",
    "rate_limited": "被限流",
    "cf_challenge": "CF 挑战",
    "egress_drift": "出口漂移",
    "unreachable": "出口不可达",
    "upstream_error": "上游错误",
    "probe_failed": "探活没发出去",
    "no_credential": "没有凭据",
    "paused": "人工停用",
    "absent": "镜像里没有",
    "unchecked": "还没检查过",
    "stale": "检查过期",
    "unknown": "未知",
}

# 这些状态算「要人看」。表格里染成红/黄，其余的是中性。
# 注意两组不是按严重性分的，而是按「能不能归到号头上」：
# SERIOUS 里既有上游明确否定号的四种，也有需要立刻换出口/查网络的问题
# （cf_challenge / unreachable / egress_drift）。够不到、没验过、凭据旧了
# 都不能证明号坏了，所以 probe_failed / absent / stale_credential 在
# ATTENTION（黄），由人按建议分别去查网络、补探测、刷凭据。
SERIOUS = {"session_dead", "anonymous_credential", "cf_challenge",
           "api_mismatch", "unreachable", "no_credential", "egress_drift"}
ATTENTION = {"soft_limited", "rate_limited", "upstream_error", "probe_failed",
             "stale_credential", "stale", "unknown", "absent", "unchecked"}


def tone(state: str) -> str:
    if state in SERIOUS:
        return "bad"
    if state in ATTENTION:
        return "warn"
    return "good" if state == "ok" else ""


# 状态 → 一句人话（处置建议）。后台健康页直接显示它。
ADVICE = {
    "ok": "不用动。",
    "soft_limited": "先不动：会话还在，只是文档被降级了。1–2 小时后再看，"
                    "不要重新采凭据。",
    "anonymous_credential": "连续几次都只有匿名页：重新导出一份浏览器会话。",
    "session_dead": "会话真的没了：重新导出，或者导入一份新会话。",
    "stale_credential": "手里的凭据不是这个号当前在用的那一份（或本地会话已过期）："
                        "重新导出/刷新凭据后再判；不要因此换号。",
    "api_mismatch": "页面是登录态但 API 拒了：先把会话刷新一遍；持续这样再重新导出。",
    "rate_limited": "被限流了：等窗口过去，顺便看看同车是不是有人在猛用。",
    "cf_challenge": "出口被挑战了：换一个出口（不要重新采凭据）。",
    # 身份统一的硬不变式：一个槽位、一个固定 IP、一个固定账号。出口变了
    # **不自动改档案**（那会让身份在用户不知情时变掉），只标红由人处置。
    "egress_drift": "出口 IP 与建档时不一致：这个号的身份不再自洽。"
                    "人工确认后重新绑定/重建档案；这一批不会自动改档案。",
    "unreachable": "出口或网络的问题，不是号：检查这条出口，或者先把它挪到别的出口。",
    "upstream_error": "上游的问题：多个号同时这样时不要动号，去看平台状态。",
    "probe_failed": "探活请求没发出去：先看镜像是不是活着。",
    "no_credential": "这个号没有凭据：导入一份。",
    "paused": "人工停用中。要恢复就去号池页点「在用」。",
    "absent": "镜像说池子里没有这个号：查一下状态和凭据是不是不同步。",
    "unknown": "认不出这次的结果，看详情和最近的事件。",
}

# 这些状态不算「号坏了」，不累加 consecutive_bad。
# stale_credential 放在这里：它说的是我们的凭据旧了，不是号被上游否定了；
# 把它算进坏计数会让「连续匿名」升级成死号结论，正是这次要避免的误判。
NEUTRAL = {"ok", "paused", "probe_failed", "no_credential", "absent", "unknown",
           "stale_credential"}


def interval_at(at: int) -> int:
    """这个时刻该用多长的周期。"""
    hour = datetime.fromtimestamp(at, clock.BEIJING).hour
    return NIGHT_INTERVAL if NIGHT_START <= hour < NIGHT_END else DAY_INTERVAL


def _jitter(account_id: str) -> int:
    """按号固定的一段偏移。同一个号每轮都偏同样多，所以「为什么它在 14:07
    被探」有一个稳定的答案，而不是看起来随机。"""
    return int(ids.digest(account_id)[:8], 16) % JITTER


def _probe_credential_version(probe: dict) -> int | None:
    """探针回报的「它那一侧加载的是哪一版凭据」。

    只有镜像显式带回来时才算证据；缺字段、0 或非法值都当成「不知道」，
    不能拿它去猜一个结论。
    """
    value = probe.get("credential_version")
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        return None
    return value


def _session_token_expired(cookie_expires, at: int) -> bool:
    """本地会话 cookie 的到期时间已经过去。

    这不是「号被上游否定」，而是「我们手里这份凭据已经不能代表这个号」——
    处置是重新取凭据，不是换号。只认 session-token 的前缀，NextAuth 分块后
    的名字会带 `.0` / `.1`。
    """
    try:
        expires = json.loads(cookie_expires or "{}")
    except (TypeError, ValueError):
        return False
    if not isinstance(expires, dict):
        return False
    for name, deadline in expires.items():
        if (str(name).startswith("__Secure-next-auth.session-token")
                and isinstance(deadline, (int, float))
                and not isinstance(deadline, bool)
                and deadline <= at):
            return True
    return False


def _stale_evidence(probe: dict, local_version, session_expired: bool) -> str:
    """返回一句「凭据旧了」的证据；空串表示没有证据。

    两类证据都指向同一件事：这次匿名回答不能算到这个号头上。
    """
    if session_expired:
        return "本地会话 cookie 已过期：重新取凭据，别按死号处理"
    observed = _probe_credential_version(probe)
    if observed is not None and local_version and observed < local_version:
        return (f"探针加载的是凭据 v{observed}，本地已是 v{local_version}："
                "重新取凭据后再判")
    return ""


def classify(probe: dict, previous_bad: int = 0, *,
             local_version: int | None = None,
             session_expired: bool = False) -> tuple[str, str]:
    """镜像的三条回答 → `(状态, 详情)`。

    优先级：传输 > 挑战 > 限流 > 会话 > 页面。低优先级的不覆盖高优先级的
    结论：一个 403 挑战页里当然没有账号数据，但那不是「会话没了」。

    `local_version` / `session_expired` 是控制面自己的凭据事实，不是探针
    的推断：有了它们，同一个「上游说匿名」才能分清是号死了，还是我们手里
    的凭据旧了。分不清时保持原来的结论，不凭猜测放宽。
    """
    stale = _stale_evidence(probe, local_version, session_expired)
    if probe.get("state") == "absent":
        return "absent", "镜像的池子里没有这个号"
    if probe.get('probe_timeout'):
        stage = probe.get('probe_stage')
        stage = stage if stage in ('bootstrap', 'page', 'token', 'identity', 'plan', 'egress') else 'unknown'
        return 'probe_failed', '健康探测超时：' + stage
    page = int(probe.get("page") or 0)
    api = int(probe.get("api") or 0)
    error = str(probe.get("error") or "")
    if probe.get("challenge"):
        return "cf_challenge", f"页面 HTTP {page}，带 Cloudflare 挑战"
    if page == 429 or api == 429:
        return "rate_limited", f"页面 {page}，API {api}"
    if error and page == 0:
        return "unreachable", error
    plan_status = int(probe.get("plan_status") or 0)
    if plan_status == 429:
        return "rate_limited", "套餐验证 HTTP 429"
    if probe.get("plan_error"):
        if plan_status >= 500:
            return "upstream_error", "套餐验证上游故障"
        if plan_status not in (401, 403):
            return "probe_failed", "套餐验证未完成"
    if probe.get('identity_verified') is False and api==200:
        identity_state = probe.get('identity_state')
        if identity_state == 'anonymous':
            # 上游说匿名，但本地凭据版本落后/已过期时，这次结论属于旧凭据：
            # 先刷新凭据，不能升级成「这个号死了」。
            if stale:
                return 'stale_credential', stale
            return 'session_dead', '身份接口明确返回匿名用户'
        # A missing plan/account key is not evidence that authentication died.
        # api_mismatch still excludes new sales, unlike a transient probe failure.
        reason = probe.get('tier_state') if identity_state == 'verified' else identity_state
        allowed = {'account_missing', 'not_paid', 'plan_unknown', 'schema_unknown',
                   'account_mismatch', 'identity_missing', 'unverified'}
        reason = reason if reason in allowed else 'unverified'
        return 'api_mismatch', '身份/套餐核验未通过：' + reason
    if probe.get("signed_in"):
        if api in (401, 403):
            return "api_mismatch", f"页面是登录态，但 API {api}"
        if api == 200:
            return "ok", "页面带账号数据，API 200"
        # **API 没答 / 5xx 不等于健康。** 页面登录只能证明那一发文档拿到了
        # 账号数据；API 是另一条信道，它 500 或无响应时不能把号标成绿色。
        if api == 0 or api >= 500:
            return "upstream_error", f"页面是登录态，API {api or '没答'}"
        return "api_mismatch", f"页面是登录态，API {api}"
    # 页面匿名。下面这条分界就是「软限流」和「会话死」：
    if api in (401, 403):
        if stale:
            return 'stale_credential', stale
        return "session_dead", f"页面匿名，API {api}"
    if api == 200:
        if stale:
            return 'stale_credential', stale
        if previous_bad >= 2:
            return "anonymous_credential", "连续多次页面匿名，但 API 还答 200"
        return "soft_limited", "页面匿名，但 API 200——会话还在"
    if page >= 500 or api >= 500:
        return "upstream_error", f"页面 {page}，API {api}"
    if page == 0 or api == 0:
        return "unreachable", error or f"页面 {page}，API {api}"
    return "unknown", f"页面 {page}，API {api}"


def due_on(conn: sqlite3.Connection, at: int, limit: int = BATCH) -> list[str]:
    """这一轮该探谁。

    只看在用的号：停用的号不探（它的状态是人的决定，探出来的东西没有意义）。
    没有凭据的号也不探——它连门都进不去，那是一条要人处理的记录，不是一次探测。
    """
    rows = conn.execute(
        """SELECT a.account_id FROM accounts a
           LEFT JOIN account_health h ON h.account_id = a.account_id
           WHERE a.status = 'active'
             AND NOT EXISTS (SELECT 1 FROM account_serving_sites ss
                JOIN serving_site_activation p ON p.singleton=1
                WHERE ss.account_id=a.account_id AND ss.site='public')
             AND EXISTS (SELECT 1 FROM account_credentials c
                         WHERE c.account_id = a.account_id)
             AND (h.account_id IS NULL
                  OR (h.next_due_at <= ? AND h.checked_at <= ?))
           ORDER BY COALESCE(h.next_due_at, 0), a.account_id
           LIMIT ?""",
        (at, at - MIN_GAP, limit),
    ).fetchall()
    return [row["account_id"] for row in rows]


def record_on(conn: sqlite3.Connection, account_id: str, probe: dict,
              at: int, *, accumulate: bool = True) -> str:
    """记一次探测，返回判出来的状态。

    **出口漂移是单独一类**（身份统一之后才有意义）：探活拿到的出口 IP 与
    出口配置里固化下来的值不一致时，状态改成 `egress_drift`。它只影响这一页的
    颜色——不停服、不拦导出（用户定的口径：只标红，由人处理）。
    """
    previous = one(conn, "SELECT * FROM account_health WHERE account_id=?",
                   account_id)
    bad_before = int(previous["consecutive_bad"]) if previous is not None else 0
    # 判「凭据旧了」需要控制面自己的事实：最新版本号，以及会话 cookie 是否
    # 已过期。探针只回答「上游现在怎么说」，不会替我们判断它加载的是不是
    # 我们最新的那一份。
    latest = one(conn, """SELECT version, cookie_expires FROM account_credentials
                          WHERE account_id=? ORDER BY version DESC LIMIT 1""",
                 account_id)
    local_version = int(latest["version"]) if latest is not None else None
    session_expired = (_session_token_expired(latest["cookie_expires"], at)
                       if latest is not None else False)
    state, detail = classify(probe, bad_before, local_version=local_version,
                             session_expired=session_expired)
    observed = str(probe.get("exit_ip") or "")
    expected = one(conn, """
        SELECT e.exit_ip FROM accounts a LEFT JOIN egress e
             ON e.egress_id = a.egress_id
        WHERE a.account_id=?""", account_id)
    expected_ip = str(expected["exit_ip"] or "") if expected is not None else ""
    drift = ("出口 " + observed + " 与建档时 " + expected_ip + " 不一致"
             if observed and expected_ip and observed != expected_ip else "")
    if drift and state in ("ok", "soft_limited"):
        # 漂移只在一个本来就健康的号上单独标红；它**不能覆盖**挑战、会话
        # 失效、限流这些更严重的结论（否则恢复逻辑会认不出原状态）。
        state = "egress_drift"
        detail = drift
    elif drift:
        detail = (detail + "；" + drift)[:300]
    bad = 0 if state in NEUTRAL else bad_before + int(accumulate)
    last_ok = at if state == "ok" else (
        int(previous["last_ok_at"]) if previous is not None else 0)
    due = at + interval_at(at) + _jitter(account_id)
    if not accumulate and previous is not None and previous["next_due_at"]:
        due = int(previous["next_due_at"])
    conn.execute(
        """INSERT INTO account_health(account_id, state, page_status, api_status,
                                      signed_in, exit_ip, detail, consecutive_bad,
                                      checked_at, next_due_at, last_ok_at)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(account_id) DO UPDATE SET
               state=excluded.state, page_status=excluded.page_status,
               api_status=excluded.api_status, signed_in=excluded.signed_in,
               exit_ip=excluded.exit_ip, detail=excluded.detail,
               consecutive_bad=excluded.consecutive_bad,
               checked_at=excluded.checked_at, next_due_at=excluded.next_due_at,
               last_ok_at=excluded.last_ok_at""",
        (account_id, state, int(probe.get("page") or 0),
         int(probe.get("api") or 0), 1 if probe.get("signed_in") else 0,
         str(probe.get("exit_ip") or "")[:64], detail[:300], bad, at, due, last_ok),
    )
    conn.execute(
        """INSERT INTO account_health_events(account_id, state, page_status,
                                             api_status, exit_ip, detail, created_at)
           VALUES (?,?,?,?,?,?,?)""",
        (account_id, state, int(probe.get("page") or 0),
         int(probe.get("api") or 0), str(probe.get("exit_ip") or "")[:64],
         detail[:300], at),
    )
    identity_state = probe.get('identity_state', '')
    tier_state = probe.get('tier_state', '')
    conn.execute("""UPDATE account_health SET identity_state=?, identity_detail=?,
                    tier_state=?, plan_seen=? WHERE account_id=?""", (
        identity_state if identity_state in ('verified', 'anonymous', 'account_mismatch',
            'identity_missing', 'unverified') else '',
        detail[:300],
        tier_state if tier_state in ('verified', 'not_paid', 'account_missing',
            'schema_unknown', 'plan_unknown', 'unverified') else '',
        probe.get('plan_type') if probe.get('plan_type') in ('guest', 'free', 'plus', 'pro') else '',
        account_id))
    return state


def record_probe_failed(conn: sqlite3.Connection, account_id: str, why: str,
                        at: int) -> None:
    """记录本次 probe_failed 和观测时间，保留 last_ok_at 和账号坏计数。"""
    conn.execute(
        """INSERT INTO account_health(account_id, state, detail, checked_at,
                                      next_due_at)
           VALUES (?, 'probe_failed', ?, ?, ?)
           ON CONFLICT(account_id) DO UPDATE SET
               state=excluded.state, checked_at=excluded.checked_at,
               detail=excluded.detail, next_due_at=excluded.next_due_at""",
        (account_id, str(why)[:300], at, at + RETRY_AFTER),
    )


def rows_on(conn: sqlite3.Connection, state: str = "") -> list[dict]:
    """健康页的主表：**在用的号** + 它现在的状态。

    停用/下线的号不在这里：它们本来就不服务乘客，把 27 个「人工停用」的
    号混进这一页，会把这页上真正要处理的那两个埋掉（实测：上线第一页，
    软限流的两个号被 27 行「还没检查过」压在下面）。它们的最后体检结果
    仍然在库里，需要时从历史能看到。

    没有记录的号显示成「还没检查过」，不是绿色——**没测过不等于正常**。
    """
    sql = """SELECT a.account_id, a.tier, a.purpose, a.status,
                    h.state, h.page_status, h.api_status, h.signed_in,
                    h.exit_ip, h.detail, h.consecutive_bad, h.checked_at,
                    h.last_ok_at, h.next_due_at
             FROM accounts a LEFT JOIN account_health h
                  ON h.account_id = a.account_id
             WHERE a.status = 'active'"""
    args: tuple = ()
    if state:
        sql += " AND COALESCE(h.state, 'unchecked') = ?"
        args = (state,)
    sql += " ORDER BY COALESCE(h.checked_at, 0), a.account_id"
    return [dict(row) for row in conn.execute(sql, args).fetchall()]


def counts_on(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute(
        """SELECT COALESCE(h.state, 'unchecked') AS state, COUNT(*) AS n
           FROM accounts a LEFT JOIN account_health h
                ON h.account_id = a.account_id
           WHERE a.status = 'active'
           GROUP BY COALESCE(h.state, 'unchecked')""").fetchall()
    return {row["state"]: int(row["n"]) for row in rows}


def events_on(conn: sqlite3.Connection, account_id: str,
              limit: int = 20) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT * FROM account_health_events WHERE account_id=?
           ORDER BY id DESC LIMIT ?""",
        (account_id, limit),
    ).fetchall()


def purge_events_on(conn: sqlite3.Connection, at: int,
                    keep_days: int = EVENT_KEEP_DAYS) -> int:
    cur = conn.execute(
        "DELETE FROM account_health_events WHERE created_at < ?",
        (at - keep_days * clock.DAY,),
    )
    return cur.rowcount


def state_of(row: dict, at: int) -> str:
    """表格上显示的状态。`stale` 是**读的时候算**的，不写库：
    一个停了的调度器不会有机会给自己写「我卡住了」。"""
    if not row.get("checked_at"):
        return "unchecked"
    state = str(row.get("state") or "unknown")
    if state in ("ok", "paused"):
        limit = int(row.get("next_due_at") or 0) + interval_at(at)
        if at > limit:
            return "stale"
    return state
