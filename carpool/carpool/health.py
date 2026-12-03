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

## P0.4：`account_health` 的只读期开关

目标架构是「一个账号权威、一个运行态写者」：健康由控制面统一采集，本站不再
自己判、自己写。本模块因此支持一个**只读期**：`record_on` /
`record_probe_failed` 会拒绝落库并打一条 WARNING，而不是静默跳过。

**默认允许写入**（未设置 = 与部署前一致）：公益目录当前仍读本地
`account_health`，默认停写会让它永久停留在陈旧结论。需要进入只读期时，显式
设置 `CARPOOL_ACCOUNT_HEALTH_WRITE_ALLOW=0/false/no/off`；测试或运维工具可用
显式 `=1/true/yes/on` 作为白名单覆盖只读配置。判断只看这个环境变量，不看
文件是否存在之类的隐式信号。

**什么时候应该显式进入只读期**：等公益目录（及准入/展示）改读控制面之后，
再把写入关掉；在此之前保持默认。

只读期开始后，下面这些**读取点**会读到不再前进的数据（P0.4 的预期中间态）：

  * `health.rows_on` / `counts_on` / `state_of` / `events_on`：后台健康页；
  * `health.due_on`：调度读取（公益循环默认已关；若手动打开只会看到旧到期时间）；
  * `public_breaker.held_out_on` / `recheck_due_on` / `unavailable_tiers_on`：
    目录与准入；旧的 `session_dead` 会一直挡住新准入，直到数据侧收敛；
  * `public_benefit._eligible_on`（经 `held_out_on`）：账号目录与可借位判断；
  * `public_web` 的 `/internal/breaker/state`：镜像看到的 unhealthy 标记；
  * `slots.recover_on`：仍会因旧的死号行排导出任务；
  * `public_feedback.snapshot_on`、`public_admin` 仪表盘、`management` 导出、
    `console/queries`：展示与诊断。

读取路径本轮**不改判据**，只让数据停止前进。

注意：本模块只守 `record_on` / `record_probe_failed`。`slot_mapping.py`、
`chrome_imports.py`、`console/health2.py` 的直写，以及
`public_pool_return.py` 的整表删除，不经过这两个函数，不在本轮只读守卫内。
"""
from __future__ import annotations

import logging
import os
import sqlite3
from datetime import datetime

from . import clock, ids
from .db import one

log = logging.getLogger(__name__)

# 写入开关。默认未设置 = 允许写；显式 false = 只读期；显式 true = 白名单放行。
ACCOUNT_HEALTH_WRITE_ALLOW_ENV = "CARPOOL_ACCOUNT_HEALTH_WRITE_ALLOW"

# `record_on` 在只读期返回的哨兵值：调用方据此知道「这次没有落库」。
READ_ONLY = "read_only"


def writes_allowed() -> bool:
    """`account_health` 是否允许写入（默认允许）。

    默认（未设置）= 允许写，保持部署前行为。只有显式 `0/false/no/off` 才进入
    只读期；显式 `1/true/yes/on` 可覆盖只读配置（测试/运维白名单）。
    """
    raw = (os.environ.get(ACCOUNT_HEALTH_WRITE_ALLOW_ENV) or "").strip().lower()
    return raw not in ("0", "false", "no", "off")


def _refuse_write(account_id: str, operation: str) -> None:
    """拒绝一次写入，并留下可检索的明确日志（不是静默跳过）。"""
    log.warning(
        "account_health 只读期：拒绝 %s 写入 account_id=%s；"
        "需要写入请显式设置 %s=1",
        operation, account_id, ACCOUNT_HEALTH_WRITE_ALLOW_ENV)

# 白天两小时一趟、夜里六小时一趟。夜里用的人少，探得勤没有意义，
# 反而多给上游添流量。
DAY_INTERVAL = 2 * clock.HOUR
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
SERIOUS = {"session_dead", "anonymous_credential", "cf_challenge",
           "api_mismatch", "unreachable", "no_credential", "egress_drift"}
ATTENTION = {"soft_limited", "rate_limited", "upstream_error", "probe_failed",
             "stale", "unknown", "absent", "unchecked"}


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
NEUTRAL = {"ok", "paused", "probe_failed", "no_credential", "absent", "unknown"}


def interval_at(at: int) -> int:
    """这个时刻该用多长的周期。"""
    hour = datetime.fromtimestamp(at, clock.BEIJING).hour
    return NIGHT_INTERVAL if NIGHT_START <= hour < NIGHT_END else DAY_INTERVAL


def _jitter(account_id: str) -> int:
    """按号固定的一段偏移。同一个号每轮都偏同样多，所以「为什么它在 14:07
    被探」有一个稳定的答案，而不是看起来随机。"""
    return int(ids.digest(account_id)[:8], 16) % JITTER


def session_ok(probe: dict, tier: str = "") -> bool:
    """会话本身正常：`classify` 判 `ok`。出口漂移不影响这个结论（见 `record_on`）。

    `tier` 只看这个号自己的档位；Free 的正常形态要靠它（见 `_free_ok`）。
    """
    return classify(probe, tier=tier)[0] == "ok"


def _free_ok(probe: dict, tier: str) -> bool:
    """这次探测的形状是不是「一个正常的 Free 号」。

    背景：上游的套餐检查只认 plus/pro——Free 号的 `identity_verified` 永远是
    `False`（镜像要看到 plus/pro 才置 True），但 Free 号本身是能用的。
    所以不能把「套餐验证没通过」一律当死号。

    判据必须窄，四条缺一不可：
      * `identity_state == 'verified'`：`/me` 明确认出了**这个账号本人**
        （email + id + account_id 都对得上；匿名或别人的账号都不算）；
      * `tier_state == 'not_paid'`：套餐检查真的返回了免费档（guest/free），
        而不是 account_missing / plan_unknown / schema_unknown 这些「不知道」；
      * `probe['signed_in']`：页面确实渲染出了账号数据——这与 Free 无关，
        是这个号能不能服务乘客的那条老判据；
      * `tier == 'free'`：**库里这个号自己的档位就是 free**。一条记成 plus
        的号如果上游掉成免费档，那是要人看的掉档，不是「正常 Free」。

    任何「没通过套餐检查」的其它理由（身份匿名、账号对不上、套餐字段读不出来）
    都不落进这一支——它们仍然走下面的结论不明/死号判断。
    """
    return (tier == "free"
            and probe.get("identity_state") == "verified"
            and probe.get("tier_state") == "not_paid"
            and bool(probe.get("signed_in")))


def classify(probe: dict, previous_bad: int = 0,
             tier: str = "") -> tuple[str, str]:
    """镜像的三条回答 → `(状态, 详情)`。

    优先级：传输 > 挑战 > 限流 > 会话 > 页面。低优先级的不覆盖高优先级的
    结论：一个 403 挑战页里当然没有账号数据，但那不是「会话没了」。

    `tier` 是这个号在库里的档位（`record_on` 从 `accounts` 查出来传进来）。
    它只用来识别「正常的 Free 号」；不传时按「档位未知」保守处理，
    不会把任何号放宽成 `ok`。
    """
    if probe.get("state") == "absent":
        return "absent", "镜像的池子里没有这个号"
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
        # 先认「正常的 Free 号」：它永远过不了 plus/pro 的套餐验证，但那不是
        # 会话死了。判据见 `_free_ok`，窄到三条身份/套餐事实都对得上才算。
        if _free_ok(probe, tier):
            return 'ok', 'Free 号身份已验证，套餐为免费档（正常）'
        # A signed-in page whose plan check was asked without a bearer proves
        # nothing about the session: the plan endpoint shows no plan to a
        # cookie-only request (measured 2026-11-03, healthy Plus ..1f87a9).
        # Inconclusive, not dead. A missing `bearer` field means a mirror older
        # than the bearer probe, which never sends one: same case (review F4a,
        # new site + old mirror). Only an explicit bearer makes it session_dead.
        if probe.get('bearer') is not True and probe.get('signed_in'):
            return 'probe_failed', '套餐验证没拿到令牌，结论不明'
        return 'session_dead', '会话身份或实际套餐未通过验证'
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
        return "session_dead", f"页面匿名，API {api}"
    if api == 200:
        if previous_bad >= 2:
            return "anonymous_credential", "连续多次页面匿名，但 API 还答 200"
        return "soft_limited", "页面匿名，但 API 200——会话还在"
    if page >= 500 or api >= 500:
        return "upstream_error", f"页面 {page}，API {api}"
    if page == 0 or api == 0:
        return "unreachable", error or f"页面 {page}，API {api}"
    return "unknown", f"页面 {page}，API {api}"


def due_on(conn: sqlite3.Connection, at: int, limit: int = BATCH,
           tiers: tuple[str, ...] = ()) -> list[str]:
    """这一轮该探谁。

    只看在用的号：停用的号不探（它的状态是人的决定，探出来的东西没有意义）。
    没有凭据的号也不探——它连门都进不去，那是一条要人处理的记录，不是一次探测。

    `tiers` 非空时只挑这些档位，**在 LIMIT 之前**过滤。先取再滤的话，不探的档位
    （公益的 Free）`next_due_at` 永远不往后推，每轮都占满 BATCH，付费号一次都轮
    不到（复核 F1：4 Free + 3 Plus 模拟 24 小时探测 0 次）。
    """
    tier_sql = ""
    if tiers:
        tier_sql = " AND a.tier IN ({})".format(",".join("?" * len(tiers)))
    rows = conn.execute(
        """SELECT a.account_id FROM accounts a
           LEFT JOIN account_health h ON h.account_id = a.account_id
           WHERE a.status = 'active'""" + tier_sql + """
             AND EXISTS (SELECT 1 FROM account_credentials c
                         WHERE c.account_id = a.account_id)
             AND (h.account_id IS NULL
                  OR (h.next_due_at <= ? AND h.checked_at <= ?))
           ORDER BY COALESCE(h.next_due_at, 0), a.account_id
           LIMIT ?""",
        (*tiers, at, at - MIN_GAP, limit),
    ).fetchall()
    return [row["account_id"] for row in rows]


def record_on(conn: sqlite3.Connection, account_id: str, probe: dict,
              at: int, *, accumulate: bool = True,
              hold: tuple[str, ...] = (), hold_api_401: bool = False) -> str:
    """记一次探测，返回判出来的状态。

    **只读期（P0.4）**：默认允许写；显式设置
    `CARPOOL_ACCOUNT_HEALTH_WRITE_ALLOW=0/false/no/off` 时不写库，直接返回
    `READ_ONLY` 并打一条 WARNING。判据本身不变，所以只读期不会让读到旧数据的
    调用方看到不同的分类结果。

    **出口漂移是单独一类**（身份统一之后才有意义）：探活拿到的出口 IP 与
    出口配置里固化下来的值不一致时，状态改成 `egress_drift`。它只影响这一页的
    颜色——不停服、不拦导出（用户定的口径：只标红，由人处理）。

    公益专用 hold_api_401 只在**这次探测确实带了 Bearer**（`probe['bearer']
    is True`）时，把专属账号探测的 API 401 归为 session_dead；403 不按此规则
    归类。没带 Bearer 的 401 是「我们没带令牌」，不能拿来判死：镜像在刷新
    令牌失败时会置空 token，而 cookie-only 的 `/me` 完全可能答 401——那说明
    不了会话死活，只说明这一问没问对。它仍记 `api_mismatch`（准入侧照样按
    401 隔离，不放宽），但详情写明「结论不明」。

    历史 api_mismatch/401 的隔离保留到复探正常；但**如果这一次的观察本身
    就是没带 Bearer 的 401**，不把历史判决升级成 session_dead——否则同一条
    非判死的观察连探两次就会把自己变成死号。

    以下开关只给公益的健康循环用（`public_health.probe_once`），默认值就是原来的行为：

      * `accumulate=False`：节奏之外的加探（5 分钟复查、信号触发的立即探测）。
        坏结果**不累加** consecutive_bad，`next_due_at` 也不往后推。
        `previous_bad>=2` 判 `anonymous_credential` 的前提是「连续几个 2 小时周期
        都匿名」；复查 5 分钟一次，累加的话软限流 10 分钟就会被升级成挡住准入
        （复核 F3）。不推 `next_due_at`，正常节奏那一趟照样到期、照样累加。
      * `hold`：这些状态只有「会话正常」能替换。结论不明的结果（镜像不通、上游 5xx、
        限流……）只记事件，不覆盖原结论。否则复查越勤，真死号被一次不明结果
        放回准入的机会越多。「会话正常」指 `classify` 判 `ok`，包括随后因出口
        漂移改记成 `egress_drift` 的那种：漂移是身份问题，按原口径只标红、由人
        处理（T1 之前健康门不存在，漂移本来就不挡准入；槽位出口是否一致另由
        `serviceability.eligible` 核对）。它不是会话失效，不能让一个已恢复的
        号一直被健康门挡住。
    """
    if not writes_allowed():
        _refuse_write(account_id, "record_on")
        return READ_ONLY
    previous = one(conn, "SELECT * FROM account_health WHERE account_id=?",
                   account_id)
    bad_before = int(previous["consecutive_bad"]) if previous is not None else 0
    identity = one(conn, """
        SELECT a.tier, e.exit_ip FROM accounts a LEFT JOIN egress e
             ON e.egress_id = a.egress_id
        WHERE a.account_id=?""", account_id)
    account_tier = str(identity["tier"] or "") if identity is not None else ""
    state, detail = classify(probe, bad_before, tier=account_tier)
    session_ok = state == "ok"
    # Public admission: a dedicated account probe returning 401 is a confirmed
    # API authentication rejection only when this probe actually carried a
    # bearer. Without one, 401 is "we did not present a token", which says
    # nothing about the session; keep it inconclusive (api_mismatch) instead of
    # upgrading it to session_dead. The 401 exclusion in public_breaker still
    # holds the account out of admission, so this does not relax the gate.
    current_no_bearer_401 = (int(probe.get('api') or 0) == 401
                             and probe.get('bearer') is not True)
    if hold_api_401 and state == 'api_mismatch' and int(probe.get('api') or 0) == 401:
        if probe.get('bearer') is True:
            state, detail = 'session_dead', '账号探测 API 401，认证不可用，等待恢复验证'
        else:
            detail = '页面是登录态但 API 401；这次没带 Bearer，结论不明'
    previous_api_401 = bool(hold_api_401 and not current_no_bearer_401
                            and previous is not None
                            and previous['state'] == 'api_mismatch' and previous['api_status'] == 401)
    observed = str(probe.get("exit_ip") or "")
    expected_ip = str(identity["exit_ip"] or "") if identity is not None else ""
    drift = ("出口 " + observed + " 与建档时 " + expected_ip + " 不一致"
             if observed and expected_ip and observed != expected_ip else "")
    if drift and state in ("ok", "soft_limited"):
        # 漂移只在一个本来就健康的号上单独标红；它**不能覆盖**挑战、会话
        # 失效、限流这些更严重的结论（否则恢复逻辑会认不出原状态）。
        state = "egress_drift"
        detail = drift
    elif drift:
        detail = (detail + "；" + drift)[:300]
    bad = 0 if state in NEUTRAL else bad_before + (1 if accumulate else 0)
    last_ok = at if state == "ok" else (
        int(previous["last_ok_at"]) if previous is not None else 0)
    due = at + interval_at(at) + _jitter(account_id)
    if not accumulate and previous is not None and previous["next_due_at"]:
        due = int(previous["next_due_at"])
    kept, kept_detail = state, detail
    if (previous is not None and (previous["state"] in hold or previous_api_401)
            and not session_ok and state not in hold):
        kept, kept_detail, bad = ("session_dead" if previous_api_401 else previous["state"]), previous["detail"] or "", bad_before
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
        (account_id, kept, int(probe.get("page") or 0),
         int(probe.get("api") or 0), 1 if probe.get("signed_in") else 0,
         str(probe.get("exit_ip") or "")[:64], kept_detail[:300], bad, at, due, last_ok),
    )
    conn.execute(
        """INSERT INTO account_health_events(account_id, state, page_status,
                                             api_status, exit_ip, detail, created_at)
           VALUES (?,?,?,?,?,?,?)""",
        (account_id, state, int(probe.get("page") or 0),
         int(probe.get("api") or 0), str(probe.get("exit_ip") or "")[:64],
         detail[:300], at),
    )
    return state


def record_probe_failed(conn: sqlite3.Connection, account_id: str, why: str,
                        at: int, *, hold: tuple[str, ...] = (), hold_api_401: bool = False) -> None:
    """记录本次 probe_failed 和观测时间，保留 last_ok_at 和账号坏计数。

    当前状态在 `hold` 里时只更新观测时间：探活没发出去不能解除一个已判死的号
    （见 `record_on`）。

    **只读期（P0.4）**：默认允许写；显式设置
    `CARPOOL_ACCOUNT_HEALTH_WRITE_ALLOW=0/false/no/off` 时不写库、不改观测
    时间，并打一条 WARNING。显式 true 可作为白名单覆盖。
    """
    if not writes_allowed():
        _refuse_write(account_id, "record_probe_failed")
        return
    if hold or hold_api_401:
        row = one(conn, "SELECT state,api_status FROM account_health WHERE account_id=?", account_id)
        if row is not None and (row["state"] in hold or (hold_api_401 and row['state'] == 'api_mismatch' and row['api_status'] == 401)):
            conn.execute("UPDATE account_health SET checked_at=? WHERE account_id=?",
                         (at, account_id))
            return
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
