"""全链路冒烟（W3-C）：三个跨模块的场景级验证。

规格来源：``docs/IMPLEMENTATION_ROADMAP.md`` W3-C（场景 1/2/3 逐条对应）。

**为什么必须有这个文件**：每个模块都有自己的测试文件，各自全绿，但那只证明「模块
自己成立」。它不证明 `guard` → `circuit` → `cooldown` → `concurrency` 串起来是对的，
也不证明探测器判定的节点状态真的会被迁移路径消费。今天已经在这类缝里抓到过真实缺陷
（探测结果没有作用在准入闸门上），所以这里断言的是**接口之间**的行为，不重复模块内部
的断言。

三个场景都走真实模块，只有三类东西是替身：
  * 时钟（``time.time``）：否则要真等 3600 秒；
  * 代理出口与网络：不发任何真实请求，节点用 RFC 5737 TEST-NET-3 地址；
  * 落盘（``_persist`` / ``routing_config`` 写入）：不碰真实 data/。

三者都是「外部世界」，不是被测逻辑本身。
"""

import time

import pytest

import utils.configs as configs
import utils.globals as globals
from utils import proxy_probe
from utils.antiban import bucket as antiban_bucket
from utils.antiban import circuit, cooldown, concurrency, fingerprint, geo, guard

_CREDENTIALS = "smokeuser:smokesecret"
_HOST_PREFIX = "203.0.113"


# --------------------------------------------------------------------------- 基础设施

class _Clock:
    """可推进的时钟。打的是 ``time.time()`` 本身——circuit / cooldown / guard 共用它。"""

    def __init__(self, now=None):
        self.now = float(time.time() if now is None else now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """清空全部进程内状态 + 掐断外部副作用（网络 / 盘 / SQLite / 真实代理）。"""
    cooldown._account_next_available.clear()
    cooldown._account_locks.clear()
    concurrency._account_semaphores.clear()
    concurrency._account_limits.clear()
    concurrency._semaphore_owners.clear()
    circuit._account_backoff_level.clear()
    circuit._bucket_network_errors.clear()
    circuit._account_circuits.clear()
    globals.antiban_dead_tokens.clear()
    globals.error_token_list.clear()
    globals.antiban_bucket = {"buckets": {}, "account_index": {},
                              "account_preferred": {}, "account_since": {}}
    proxy_probe._nodes.clear()
    for reset in ("reset_circuit_stats", "reset_cooldown_stats", "reset_admission_stats"):
        for module in (circuit, cooldown, guard):
            getattr(module, reset, lambda: None)()

    monkeypatch.setattr(antiban_bucket, "_persist", lambda: None)
    monkeypatch.setattr(
        antiban_bucket, "update_single_binding",
        lambda token, proxy_name="", proxy_url="", group_name=None: {"proxy_url": proxy_url},
    )
    monkeypatch.setattr(geo, "get_geo", lambda proxy_url: None)
    monkeypatch.setattr(fingerprint, "ensure_extended", lambda token: {})
    monkeypatch.setattr(circuit, "_persist_dead", lambda: None)
    monkeypatch.setattr(configs, "enable_antiban", True)
    monkeypatch.setattr(configs, "strict_ip_binding", False)
    monkeypatch.setattr(configs, "account_min_interval_seconds", 0)
    monkeypatch.setattr(configs, "free_account_min_interval_seconds", 0)
    monkeypatch.setattr(configs, "account_max_wait_seconds", 0)
    monkeypatch.setattr(configs, "account_cooldown_jitter", 0.0)
    monkeypatch.setattr(configs, "account_concurrency_wait_seconds", 0.05)
    yield
    proxy_probe._nodes.clear()


@pytest.fixture
def clock(monkeypatch):
    stub = _Clock()
    monkeypatch.setattr(time, "time", stub)
    return stub


@pytest.fixture
def token():
    return "tok-smoke-" + str(id(object()))[-8:]


def _node(octet: int) -> str:
    return f"socks5h://{_CREDENTIALS}@{_HOST_PREFIX}.{octet}:1080"


def _put_bucket(octet: int, *, accounts=(), status="healthy", degraded_at=None,
                degraded_until=0) -> str:
    proxy_url = _node(octet)
    bucket_id = f"bkt::{proxy_url}"
    globals.antiban_bucket["buckets"][bucket_id] = {
        "proxy_url": proxy_url, "proxy_name": f"node-{octet}", "group": "",
        "accounts": list(accounts), "last_request_at": {}, "status": status,
        "degraded_until": degraded_until, "degraded_at": degraded_at,
        "created_at": 0, "plan_type": None,
    }
    return bucket_id


def _probe(result):
    async def probe(proxy_url):
        return bool(result)
    return probe


# ---------------------------------------------------------------------------
# 场景 1：3 次 429 → OPEN → 等冷却 → HALF_OPEN → 探针成功 → CLOSED
# ---------------------------------------------------------------------------

async def test_scenario_one_rate_limit_to_recovery(clock, token):
    """从限流到恢复的完整回路，全部经 ``guard`` 的对外接口驱动。

    这条链路的每个接口都有各自的单元测试，但没有一条测试走过**整条**：准入被拒 →
    冷却到期 → 恰好一个探针 → 探针成功 → 持续无错 → 恢复放行。任何一环接错，
    效果都是「账号再也发不出请求」或「被限的号被重新投入流量」。
    """
    threshold = configs.circuit_open_threshold
    for _ in range(threshold):
        circuit.handle_response_error(token, None, 429, "rate_limited")

    assert circuit.circuit_state(token) is circuit.CircuitState.OPEN
    denied = await guard.acquire_context(token)
    try:
        assert denied.admission_denied, "OPEN 期间准入必须被拒"
        assert denied.retry_after_s > 0, "拒绝必须告诉调用方还要等多久"
    finally:
        guard.release_context(denied)

    # 冷却到期前不允许任何请求通过；到期后恰好放行一个探针
    remaining = cooldown.get_next_available(token) - clock()
    clock.advance(max(0.0, remaining) - 1.0)
    still_denied = await guard.acquire_context(token)
    try:
        assert still_denied.admission_denied, "冷却未到期不得放行"
    finally:
        guard.release_context(still_denied)

    clock.advance(2.0)
    probe = await guard.acquire_context(token)
    assert not probe.admission_denied, "冷却到期后必须让位给 HALF_OPEN 的探针"
    assert probe.concurrency_acquired, "探针是被放行的请求，应该拿到并发槽位"
    assert circuit.circuit_state(token) is circuit.CircuitState.HALF_OPEN

    second = await guard.acquire_context(token)
    try:
        assert second.admission_denied, "HALF_OPEN 期间不得有第二个在飞请求"
    finally:
        guard.release_context(second)

    # 探针 2xx：观察到恢复，但还要等满观察窗
    await guard.report_success(probe)
    assert circuit.circuit_state(token) is circuit.CircuitState.HALF_OPEN, "观察窗未满不得提前关闭"

    clock.advance(configs.circuit_min_dwell_s + 1)
    settled = await guard.acquire_context(token)
    try:
        assert not settled.admission_denied, "观察窗满后必须恢复放行"
        assert circuit.circuit_state(token) is circuit.CircuitState.CLOSED
        assert circuit.snapshot_circuit_state(token)["error_count"] == 0
    finally:
        guard.release_context(settled)


# ---------------------------------------------------------------------------
# 场景 2：节点探测失败 → degraded → 账号迁移 → 新节点承接
# ---------------------------------------------------------------------------

async def test_scenario_two_node_probe_failure_migrates_the_account(clock, token):
    """探测器测出节点坏了，账号要真的搬到健康节点上。

    这条断言的是**两个登记处之间**的传递：``proxy_probe`` 测出的状态，必须被
    ``bucket`` 的迁移判定消费；否则探测只是一个统计口径，账号会一直留在坏节点上。
    """
    bad_id = _put_bucket(230, accounts=[token])
    good_id = _put_bucket(231)
    globals.antiban_bucket["account_index"][token] = bad_id
    globals.antiban_bucket["account_preferred"][token] = bad_id
    globals.antiban_bucket["account_since"][token] = clock() - 10_000  # 已过最短停留

    # 探测连续失败到降级阈值
    for _ in range(configs.node_degrade_threshold):
        await proxy_probe.probe_all([_node(230)], _probe(False), now=clock())
    assert proxy_probe.node_state(_node(230)) == "degraded"
    assert antiban_bucket.node_health(bad_id) == "degraded", "迁移判定必须看到探测结论"

    # degraded 持续超过 grace 才迁（§5：degraded 持续 > T）
    clock.advance(configs.node_migrate_degraded_grace_s + 1)
    moved = await antiban_bucket.migrate_account(
        token, "node_degraded", now=clock(), probe=_probe(True))

    assert moved == good_id, f"账号应迁到健康节点，实际 {moved!r}"
    assert globals.antiban_bucket["account_index"][token] == good_id
    # 不变量 1：一个账号同一时刻只在一个节点上
    assert token not in globals.antiban_bucket["buckets"][bad_id]["accounts"]
    assert token in globals.antiban_bucket["buckets"][good_id]["accounts"]


async def test_scenario_two_b_healthy_node_is_never_abandoned(clock, token):
    """反向断言：节点健康时不得迁移（§8 不变量 2，防抖动）。

    没有这条，上面那个场景可以用「永远迁移」这种错误实现通过。
    """
    good_id = _put_bucket(232, accounts=[token])
    _put_bucket(233)
    globals.antiban_bucket["account_index"][token] = good_id
    globals.antiban_bucket["account_preferred"][token] = good_id
    globals.antiban_bucket["account_since"][token] = clock() - 10_000

    moved = await antiban_bucket.migrate_account(
        token, "node_degraded", now=clock(), probe=_probe(True))

    assert moved is None, "健康节点上的账号不得因为另一个节点更快就被搬走"
    assert globals.antiban_bucket["account_index"][token] == good_id


# ---------------------------------------------------------------------------
# 场景 3：Arkose 出现 → 账号 OPEN + 独立冷却，且不得早于挑战冷却窗恢复
# ---------------------------------------------------------------------------

async def test_scenario_three_challenge_opens_account_and_holds_longer(clock, token):
    """人工验证是**强信号**：单次即 OPEN，冷却用独立常量，不走 429 梯度。

    合并进累计池会让它「再来两次才算数」，与「出现任何挑战即退服、不自动重试挑战」
    直接冲突；用 429 的梯度则会让一个已被人工处置的号比普通限流更早被放回流量。
    """
    ctx = guard.AntibanContext(token=token, enabled=True)
    await guard.report_error(ctx, 403, "ark0se required")

    assert circuit.circuit_state(token) is circuit.CircuitState.OPEN, "挑战单次即 OPEN"
    wait = cooldown.get_next_available(token) - clock()
    assert wait >= configs.circuit_challenge_cooldown_s, (
        f"挑战冷却不得短于 CIRCUIT_CHALLENGE_COOLDOWN_S="
        f"{configs.circuit_challenge_cooldown_s}s，实际 {wait:.0f}s"
    )
    assert wait > circuit.current_backoff_seconds(0), "挑战冷却不得退化回 429 的第一级梯度"

    denied = await guard.acquire_context(token)
    try:
        assert denied.admission_denied
        assert denied.retry_after_s >= configs.circuit_challenge_cooldown_s - 1
    finally:
        guard.release_context(denied)


async def test_scenario_three_b_challenge_does_not_wait_for_a_threshold(clock, token):
    """对照：同样的 403 挑战只发生一次就走完，不需要凑 ``circuit_open_threshold``。"""
    assert configs.circuit_open_threshold > 1, "前提：阈值大于 1，否则本对照无意义"
    ctx = guard.AntibanContext(token=token + "-single", enabled=True)
    await guard.report_error(ctx, 403, "turnstile required")
    assert circuit.circuit_state(ctx.token) is circuit.CircuitState.OPEN
