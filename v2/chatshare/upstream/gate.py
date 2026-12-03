"""上游闸口：所有出网请求的唯一入口（方案 1.4）。

它做四件事：
  1. 看卡放行 —— 号在冷却就直接拒绝，请求根本不出门
  2. 固定出门方式 —— 出口与指纹由账号决定，调用方不能自己挑
  3. 记结果 —— 每次请求的结果都写回状态卡
  4. 控节奏 —— 每用户每号最多 2 条在生成；总并发只记录不限制

为什么要有它：旧系统有 15 个模块各自建连接、各有各的冷却规则，结果
「历史详情读取」86% 来自一个每 30 秒的后台任务，728 次上游 429 全撞在一个号上。
一个门，门卫才知道这个号刚被限流。
"""
from __future__ import annotations

import asyncio
import random
import sqlite3
import threading
from collections import defaultdict
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import AsyncIterator, Literal

from chatshare import clock, config
from chatshare.db import Db
from chatshare.errors import AccountUnavailable, Cooling
from chatshare.upstream.credentials import read_credentials

# 请求类别。决定冷却粒度与并发口径。
Kind = Literal["generate", "history", "file", "research", "template", "credential", "probe"]

# 每次生成允许的并发（PRD Q55）。只对 generate 生效。
GENERATES_PER_USER_PER_ACCOUNT = 2

# 结果的粗分类。细分类在 outcome 里。
Verdict = Literal["ok", "rate_limited", "challenge", "auth_failed", "upstream_error", "network_error"]


@dataclass
class Outcome:
    """一次请求的结果。调用方必须如实汇报，不许把失败写成 ok。"""

    verdict: Verdict
    detail: str = ""
    retry_after: int | None = None  # 上游明确给出的等待秒数（通常是 429）
    status: int | None = None


@dataclass
class Lease:
    """一次已放行的出网许可。用完必须 release（或用 async with）。

    **凭据在这里，调用方不用自己去读库。** 以前 `pool`、`upstream` 的适配器、
    `proxy` 三处各自读 `account_credentials`，同一个口径写三遍——闸口已经是
    「按账号决定出门方式」的那一处（出口、指纹都在这里），凭据属于同一件事。

    `credentials` 标了 `repr=False`：dataclass 的默认 repr 会把字段值打出来，
    而这个字段是账号的登录令牌，一旦它出现在任何一条日志或异常信息里，
    就等于把号交出去了。
    """

    account_id: str
    kind: Kind
    user_id: str | None
    egress_url: str
    fingerprint: dict
    _gate: "Gate" = field(repr=False)
    credentials: dict = field(default_factory=dict, repr=False)
    _released: bool = field(default=False, repr=False)

    def credential(self, kind: str = "sess") -> str:
        """取一份凭据。没有就如实抛——调用方不该拿到空串继续往下走。

        空串会让上游回一个 401，看起来像「这个号被限制」，而这其实是
        「我们没有它的凭据」。两件事的处置完全不同，所以要在这里就分清楚。
        """
        value = self.credentials.get(kind)
        if not value:
            raise AccountUnavailable(f"账号 {self.account_id} 没有可用的上游凭据（{kind}）")
        return value

    async def release(self, outcome: Outcome) -> None:
        if self._released:
            return
        self._released = True
        await self._gate._settle(self, outcome)


class _Counters:
    """进程内在途计数。重启即清零——这是对的：进程内的在途请求随进程一起消失。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_account: dict[str, int] = defaultdict(int)
        self._user_generates: dict[tuple[str, str], int] = defaultdict(int)

    def acquire(self, account_id: str, user_id: str | None, kind: Kind) -> None:
        with self._lock:
            self._by_account[account_id] += 1
            if kind == "generate" and user_id:
                self._user_generates[(user_id, account_id)] += 1

    def release(self, account_id: str, user_id: str | None, kind: Kind) -> None:
        with self._lock:
            if self._by_account[account_id] > 0:
                self._by_account[account_id] -= 1
            if kind == "generate" and user_id:
                key = (user_id, account_id)
                if self._user_generates[key] > 0:
                    self._user_generates[key] -= 1

    def user_generates(self, user_id: str, account_id: str) -> int:
        with self._lock:
            return self._user_generates.get((user_id, account_id), 0)

    def account_inflight(self, account_id: str) -> int:
        with self._lock:
            return self._by_account.get(account_id, 0)


class Gate:
    def __init__(self, db: Db) -> None:
        self.db = db
        self.counters = _Counters()

    # ---------- 放行 ----------

    async def acquire(self, account_id: str, kind: Kind, *, user_id: str | None = None,
                      recheck: bool = False) -> Lease:
        """申请放行。

        冷却中的号一律拒绝——**包括健康检查自己**。旧系统的检查任务会优先去
        敲正在冷却的号，等于主动撞已经被限流的门。

        `recheck=True` 只给「故障号定期复查」这一条路用：故障态在定义上就是
        「等人看一眼」，不放开就永远等不到那一眼。**这是唯一的例外**，
        除了复查之外任何地方都不许传它。
        """
        now = clock.now()
        card = await self.db.run_read(lambda conn: self._read_card(conn, account_id))
        if card is None:
            raise AccountUnavailable(f"账号不存在或不完整: {account_id}")

        (status, cooldown_until, reason, since, downgrade_at, egress_url,
         fingerprint, credentials) = card
        if status == "fault" and not recheck:
            raise AccountUnavailable(f"账号处于故障态: {account_id}")
        if cooldown_until > now:
            raise Cooling(account_id, cooldown_until, f"冷却中（{kind}）")

        if kind == "generate" and user_id:
            if self.counters.user_generates(user_id, account_id) >= GENERATES_PER_USER_PER_ACCOUNT:
                raise Cooling(account_id, now, "该用户在这个号上的生成数已达上限")

        self.counters.acquire(account_id, user_id, kind)
        return Lease(
            account_id=account_id,
            kind=kind,
            user_id=user_id,
            egress_url=egress_url,
            fingerprint=fingerprint,
            credentials=credentials,
            _gate=self,
        )

    @asynccontextmanager
    async def use(self, account_id: str, kind: Kind, *, user_id: str | None = None,
                  recheck: bool = False) -> AsyncIterator[Lease]:
        """没调用 release 就退出时，按「网络异常」记账——不假装成功。"""
        lease = await self.acquire(account_id, kind, user_id=user_id, recheck=recheck)
        try:
            yield lease
        except Cooling:
            raise
        except BaseException:
            await lease.release(Outcome("network_error", detail="调用方异常退出"))
            raise
        finally:
            if not lease._released:
                await lease.release(Outcome("network_error", detail="未汇报结果"))

    # ---------- 结算 ----------

    async def _settle(self, lease: Lease, outcome: Outcome) -> None:
        self.counters.release(lease.account_id, lease.user_id, lease.kind)
        now = clock.now()

        def job(conn: sqlite3.Connection) -> None:
            conn.execute(
                "INSERT INTO health_events(account_id, kind, verdict, detail, at) VALUES (?,?,?,?,?)",
                (lease.account_id, lease.kind, outcome.verdict, outcome.detail[:200], now),
            )
            if outcome.verdict == "ok":
                self._on_success(conn, lease.account_id, now, lease.kind)
            elif outcome.verdict == "rate_limited":
                self._on_rate_limited(conn, lease.account_id, now, outcome.retry_after, lease.kind)
            elif outcome.verdict == "challenge":
                self._on_challenge(conn, lease.account_id, now)
            elif outcome.verdict == "auth_failed":
                self._on_auth_failed(conn, lease.account_id, now, outcome.detail)
            # upstream_error / network_error 只记事件，不改状态：
            # 上游 5xx 或网络抖动不是这个号的错，把它判故障会让一次官方抖动
            # 把所有用户都换一遍号。

        await self.db.run_write(job)

    # ---------- 状态迁移 ----------
    #
    # 具体的 SQL 在下面的模块级函数里。**状态卡是账号健康的唯一来源**
    # （方案 1.4），所以写它的地方只能有一处——健康检查、复查、管理动作
    # 都调用同一组函数，不各自维护一份 SQL。两份 SQL 会各自漂移，
    # 而「繁忙升级为故障」这种带时限的规则漂移一次就很难查。

    def _on_success(self, conn, account_id: str, now: int, kind: Kind = "generate") -> None:
        mark_normal(conn, account_id, now)
        if kind != "generate":
            return
        # **节奏控制：正常聊天不拦，出问题才拦。**
        #
        # 判据是「这个号现在有没有压力」——它所在的出口还是不是健康。
        # 出口一旦吃过人机挑战就会被降级（`pool/egress_health`），
        # 从那一刻起这个号上的请求要放慢；出口恢复健康，节奏自动解除。
        #
        # **为什么不无条件限速**：v1 那套 antiban 的默认 `ACCOUNT_MIN_INTERVAL_SECONDS`
        # 是 60 秒，但它的总开关 `ENABLE_ANTIBAN` 在生产上是 **false**——因为无条件
        # 限速会把「发一句、等回复、再发一句」这种最正常的使用也拦下来。
        # 它自己文档里的目标写得很清楚：**正常聊天快，异常不扩散**。
        # 所以这里只做后半句；真要无条件限速，把 `ACCOUNT_PACE_ALL` 打开。
        #
        # 探活与历史读取不占用聊天的节奏，否则后台任务会在用户想说话的那一刻把号锁住。
        interval = config.settings.account_min_interval
        if interval <= 0:
            return
        if not config.settings.account_pace_all and _egress_healthy(conn, account_id):
            return
        spread = int(interval * max(0.0, config.settings.account_interval_jitter))
        offset = random.randint(-spread, spread) if spread else 0
        pace(conn, account_id, now + max(1, interval + offset), now)

    def _on_rate_limited(self, conn, account_id: str, now: int, retry_after: int | None,
                         kind: Kind) -> None:
        """429 只影响**账号**，不动出口。

        旧系统遇到 429 会换出口重试并永久改绑——429 是号被限流，不是出口坏了；
        换出口会让号在 IP 之间跳，那正是风控要找的信号。

        升级时限按「用户是否真的发不出消息」定，不看计数：
        生成被限流 = 用户当场发不出话，30 分钟不恢复就该换号；
        历史、探测被限流 = 用户还能聊，可以等更久。
        冷却是 15 分钟，比「10 分钟内 5 次」的观察窗口还长，所以按计数升级
        在实际流量下几乎不会触发——按后果升级才是对的。
        """
        wait = max(int(retry_after or 0), config.settings.cooldown_429)
        upgrade = (config.settings.busy_upgrade_minutes * 60 if kind == "generate"
                   else config.settings.busy_upgrade_hours * 3600)
        enter_busy(conn, account_id, now, now + wait, "上游限流", upgrade)

    def _on_challenge(self, conn, account_id: str, now: int) -> None:
        """人机挑战：**这个号和它所在的出口一起冷下来**，退避时间比 429 长得多。

        为什么比 429 长（v1 `CIRCUIT_403_COOLDOWN` 默认 3600）：429 是「这个号被
        限流」，等一会儿就好；挑战是「这台机器看起来不像人」，而**它认的是出口 IP**。
        按 15 分钟退避等于冷却刚过就再撞一次，把 IP 越撞越黑。

        为什么连出口一起（v1 叫「整桶降级」）：同一个出口上最多挂 3 个号，
        挑战既然是 IP 级的，那 3 个号现在都在同一个火里。只冷一个，
        另外两个会接着把 IP 打下去。

        **出口那一步不在这里做**：`egress` 表的写入口只有一个（`pool/egress.py`），
        闸口只负责把「挑战」这条证据记下来（上面那条 `health_events`），
        由 `pool/egress.degrade_challenged` 按证据统一处置——两份 SQL 会各自漂移。
        """
        enter_busy(conn, account_id, now, now + config.settings.challenge_cooldown,
                   "人机挑战", config.settings.busy_upgrade_hours * 3600)
        count = conn.execute(
            "SELECT COUNT(*) FROM health_events WHERE account_id=? AND verdict='challenge' AND at>?",
            (account_id, now - clock.DAY),
        ).fetchone()[0]
        if count >= 3:
            enter_fault(conn, account_id, now, "人机挑战反复出现")

    def _on_auth_failed(self, conn, account_id: str, now: int, detail: str) -> None:
        """鉴权失败先判繁忙——可能只是令牌过期，续期能救。

        明确的封禁由维护任务写成 fault，这里不越权判定。
        """
        enter_busy(conn, account_id, now, now + config.settings.cooldown_429,
                   f"鉴权失败: {detail[:60]}", config.settings.busy_upgrade_hours * 3600)

    # ---------- 读取 ----------

    @staticmethod
    def _read_card(conn: sqlite3.Connection, account_id: str):
        """把放行要用的一切**一次读完**：状态卡、出口、指纹、凭据。

        一次读完是有意的：分成几次读，就会有人只读一半然后自己补另一半
        （凭据就是这么变成三处各读一遍的）。
        """
        row = conn.execute(
            """SELECT c.status, c.cooldown_until, c.reason, c.since, c.downgrade_at,
                      a.egress_id, COALESCE(g.url,''), a.fingerprint
               FROM state_cards c
               JOIN accounts a ON a.account_id = c.account_id
               LEFT JOIN egress g ON g.egress_id = a.egress_id
               WHERE c.account_id = ? AND a.status <> 'disabled'""",
            (account_id,),
        ).fetchone()
        if row is None:
            return None
        import json
        credentials = read_credentials(conn, account_id)
        return (row[0], row[1], row[2], row[3], row[4], row[6],
                json.loads(row[7] or "{}"), credentials)


# ---------------------------------------------------------------------------
# 状态卡写入（唯一一处）
# ---------------------------------------------------------------------------

def mark_normal(conn: sqlite3.Connection, account_id: str, now: int) -> None:
    """回到正常。**只有真的成功过才调它**——用它把号「洗白」会让故障号重新接客。

    写成 INSERT ... ON CONFLICT 而不是纯 UPDATE：**导入时卡片还不存在**，
    纯 UPDATE 会静默影响 0 行，于是号被标成「正常」却没有状态卡，
    而闸口是 JOIN 状态卡读的——那个号此后一律被告知「不存在或不完整」，
    从外面看就是「导入了但不干活」。新增一个号时有且只有这一次要建卡。
    """
    conn.execute(
        """INSERT INTO state_cards(account_id, status, reason, cooldown_until, since, downgrade_at, updated_at)
           VALUES (?, 'normal', '', 0, ?, 0, ?)
           ON CONFLICT(account_id) DO UPDATE SET
             status='normal', reason='', cooldown_until=0, downgrade_at=0,
             since = CASE WHEN state_cards.status='normal' THEN state_cards.since ELSE excluded.since END,
             updated_at = excluded.updated_at""",
        (account_id, now, now),
    )


def enter_busy(conn: sqlite3.Connection, account_id: str, now: int,
               cooldown_until: int, reason: str, upgrade_after: int, *,
               confirm: bool = False) -> None:
    """进入繁忙。

    升级时限只武装一次：从**第一次**进入繁忙起算，不因为又收到一个 429 而重置。
    否则持续被限流的号永远等不到升级。

    `confirm=False`（默认）时**故障优先于繁忙**：一次偶然的繁忙观测不该把已经
    确认过的故障冲掉，否则一个被限流的故障号会在两个状态之间来回跳。

    `confirm=True` 表示这次是有意复查得到的证据，允许把故障降为繁忙。
    这种情况只有一个来源：故障复查（`pool.health.recheck`）——
    故障态的定义就是「等人看一眼」，那一眼的结果必须能生效，
    否则复查做完了状态却一动不动。
    """
    keep_fault = 0 if confirm else 1
    conn.execute(
        """INSERT INTO state_cards(account_id, status, reason, cooldown_until, since, downgrade_at, updated_at)
           VALUES (?, 'busy', ?, ?, ?, ?, ?)
           ON CONFLICT(account_id) DO UPDATE SET
             status = CASE WHEN ? = 1 AND state_cards.status = 'fault'
                           THEN 'fault' ELSE 'busy' END,
             reason = excluded.reason,
             cooldown_until = MAX(state_cards.cooldown_until, excluded.cooldown_until),
             since = CASE WHEN state_cards.status='busy' THEN state_cards.since ELSE excluded.since END,
             downgrade_at = CASE WHEN state_cards.downgrade_at > 0 THEN state_cards.downgrade_at
                                 ELSE excluded.downgrade_at END,
             updated_at = excluded.updated_at""",
        (account_id, reason, cooldown_until, now, now + upgrade_after, now, keep_fault),
    )


def enter_fault(conn: sqlite3.Connection, account_id: str, now: int, reason: str,
                *, since: int | None = None) -> None:
    """进入故障。等人看一眼，不再主动出网。

    `since` 可以显式给：繁忙升级为故障时要用**第一次进入繁忙**的时刻——
    那是用户第一次用不了的时刻，补时从这里算（方案 4.6）。默认是现在。
    """
    conn.execute(
        """INSERT INTO state_cards(account_id, status, reason, cooldown_until, since, downgrade_at, updated_at)
           VALUES (?, 'fault', ?, 0, ?, 0, ?)
           ON CONFLICT(account_id) DO UPDATE SET
             status='fault', reason=excluded.reason, cooldown_until=0,
             since=excluded.since, downgrade_at=0, updated_at=excluded.updated_at""",
        (account_id, reason, now if since is None else since, now),
    )


def _egress_healthy(conn: sqlite3.Connection, account_id: str) -> bool:
    """这个号所在的出口还是不是健康的。

    没有出口的号按「没有压力」算：它根本出不了网，`client.request` 会直接拒绝
    （`AccountMisconfigured`），节奏在这里拦它没有意义。

    `'healthy'` 这个字面量与 `pool/egress.py` 的 `STATE_HEALTHY` 是同一个值。
    `upstream` 不能引用 `pool`（分层是单向的），所以这里只能写字面量——
    改那个常量时必须同时改这里，`tests/rule/test_gate.py` 有一条测试盯着。
    """
    row = conn.execute(
        "SELECT g.state FROM accounts a LEFT JOIN egress g ON g.egress_id = a.egress_id"
        " WHERE a.account_id = ?",
        (account_id,),
    ).fetchone()
    if row is None or row[0] is None:
        return True
    return str(row[0]) == "healthy"


def pace(conn: sqlite3.Connection, account_id: str, until: int, now: int) -> None:
    """给一个**正常的**号设一个「下次可用的时刻」。这就是节奏控制。

    用它而不是 `enter_busy`：繁忙是要升级成故障的（`downgrade_at`），而节奏不是
    故障，只是「这辆车刚拉过一趟，歇一下」。所以状态保持 `normal`，
    `downgrade_at` 保持 0——闸口读的判据只有 `cooldown_until`，
    它已经能表达「这个时刻之前别用」，不需要借用繁忙那套语义。

    只抬不放：并发下两次成功可能乱序落库，取 MAX 才不会把先设的那个短的盖掉。
    """
    conn.execute(
        """INSERT INTO state_cards(account_id, status, reason, cooldown_until, since, downgrade_at, updated_at)
           VALUES (?, 'normal', '', ?, ?, 0, ?)
           ON CONFLICT(account_id) DO UPDATE SET
             cooldown_until = MAX(state_cards.cooldown_until, excluded.cooldown_until),
             updated_at = excluded.updated_at
           WHERE state_cards.status = 'normal'""",
        (account_id, until, now, now),
    )
