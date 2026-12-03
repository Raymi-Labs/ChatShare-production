"""账号维度三态熔断（CLOSED / OPEN / HALF_OPEN）的行为规格 —— 先红，实现见波次 2。

判据来源（只从设计文档派生，不从现有实现反推）：
  `docs/ALGORITHM_ANTIBAN.md` §4.1 状态机与转移条件、§4.3 请求准入门控、
  §7.3 完整状态机、§8 不变量 1 / 3 / 4 / 8。
  参数取自 §4.1 表与路线图 W1-A：open_threshold=3、open_window_s=60、
  min_dwell_s=15、CIRCUIT_429_COOLDOWN=900。

为什么不能照现有实现写断言：现有 `circuit.py` 只有整数退避级别
`_account_backoff_level`（没有 CircuitState、没有探针门控），从它反推出来的断言是
现状快照，会把「OPEN 期间冷却一过照样放行」这类缺陷一起冻结成回归基线。
本文件每一条断言都能在文档里找到出处。

本文件要求的新接口（波次 2 的实现目标；只读部分同时是 W4-A 的快照契约）
--------------------------------------------------------------------
写路径（走生产路径，测试不直接调用内部转移函数）：

    circuit.handle_response_error(token, bucket_id, status_code, detail, headers=None)
        · {429, challenge, auth_invalid} → 累计账号错误计数；达 open_threshold → OPEN
        · headers["Retry-After"] 是硬下界：实际退避 = max(上游值, 当前梯度值)（W2-B）
    guard.report_success(ctx)
        · 200：节奏前移 + 熔断器结算（§4.4 的 200 分支有两个动作）
        · HALF_OPEN 探针返回 2xx → 记探针成功；持续 min_dwell_s 无错 → CLOSED 且计数清零
    guard.acquire_context(token) / guard.release_context(ctx)
        · 账号 OPEN → deny(cooldown)
        · HALF_OPEN 且无探针在飞 → 放行唯一一个探针；探针在飞 → deny(bucket_degraded)

读路径（本文件提出的只读契约：只读、不改状态、只返回匿名信息）：

    circuit.CircuitState                             CLOSED / OPEN / HALF_OPEN
    circuit.circuit_state(token) -> CircuitState      未知 token → CLOSED
    circuit.snapshot_circuit_state(token) -> dict     {"state", "error_count",
                                                       "backoff_level", "next_available",
                                                       "last_error_kind"}
    circuit.maybe_open_halfopen(token)（可选）         显式结算 OPEN → HALF_OPEN

转移由准入路径、读路径或 maybe_open_halfopen() 中任一处驱动都可以：本文件只要求
「驱动过之后读得到正确的态」，不规定转移写在哪一层。

设计文档里的一处口径不一致（不在本文件断言范围内，留给 W1-B）：
§4.1 把 challenge 计入 open_threshold 的累计，§4.4 却写「403 + challenge → 立即 OPEN」。
本文件只用账号级 429 驱动累计，不测混合信号的累计语义。

隔离：不联网、不落盘、不写真实 data/；时钟由 fixture 打桩，时间推进不靠真实等待。
"""

import time
import uuid

import pytest

import utils.configs as configs
import utils.globals as globals
from utils.antiban import bucket, circuit, concurrency, cooldown, fingerprint, geo, guard

# 本文档 §4.1 的参数（可配，不是常数）。configs 里可能还没有这些名字，
# fixture 用 raising=False 设进去：名字不存在也要跑出**行为断言失败**，
# 而不是 setup 阶段的 AttributeError（那只能证明名字不存在）。
OPEN_THRESHOLD = 3      # CIRCUIT_OPEN_THRESHOLD
OPEN_WINDOW_S = 60      # CIRCUIT_OPEN_WINDOW_S
MIN_DWELL_S = 15        # CIRCUIT_MIN_DWELL_S
COOLDOWN_429_S = 900    # CIRCUIT_429_COOLDOWN

# 账号级 429 的归因依据（§5：detail 含 rate_limited → scope=account）
RATE_LIMITED_DETAIL = "rate_limited"


class _Clock:
    """可推进的时钟。打的是 time.time() 本身——circuit / cooldown / guard 共用它。"""

    def __init__(self, now=None):
        self.now = float(time.time() if now is None else now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


@pytest.fixture(autouse=True)
def _isolate_antiban(monkeypatch):
    """清空既有模块级状态 + 掐断所有外部副作用（网络 / 盘 / SQLite / 真实代理）。"""
    cooldown._account_next_available.clear()
    cooldown._account_locks.clear()
    concurrency._account_semaphores.clear()
    concurrency._account_limits.clear()
    circuit._account_backoff_level.clear()
    circuit._bucket_network_errors.clear()
    globals.antiban_dead_tokens.clear()
    globals.error_token_list.clear()
    globals.antiban_bucket = {"buckets": {}, "account_index": {}}
    # 匿名计数是模块级全局，且本文件会推高 rate_limit 计数：先清零再断言，
    # 不让本文件读到上一个文件留下的数字（既有 antiban 测试文件同一约定）。
    getattr(circuit, "reset_circuit_stats", lambda: None)()
    getattr(cooldown, "reset_cooldown_stats", lambda: None)()
    getattr(guard, "reset_admission_stats", lambda: None)()

    monkeypatch.setattr(bucket, "assign_account", lambda token: None)
    monkeypatch.setattr(bucket, "get_bucket_proxy", lambda token: None)
    monkeypatch.setattr(bucket, "mark_used", lambda token: None)
    monkeypatch.setattr(geo, "get_geo", lambda proxy_url: None)
    monkeypatch.setattr(fingerprint, "ensure_extended", lambda token: {})
    monkeypatch.setattr(circuit, "_persist_dead", lambda: None)

    monkeypatch.setattr(configs, "enable_antiban", True)
    monkeypatch.setattr(configs, "strict_ip_binding", True)
    # 并发上限设 2：HALF_OPEN 下第二个请求被拒必须来自**探针门控**，
    # 而不是「槽位恰好只有 1 个」。门控顺序（探针门控在占槽位之前，§4.3）因此可判定。
    monkeypatch.setattr(configs, "account_max_concurrency", 2)
    monkeypatch.setattr(configs, "free_account_max_concurrency", 2)
    monkeypatch.setattr(configs, "account_concurrency_wait_seconds", 0.05)
    monkeypatch.setattr(configs, "account_min_interval_seconds", 60)
    monkeypatch.setattr(configs, "account_cooldown_jitter", 0.0)
    # 时钟被打桩时「等待」没有意义：max_wait=0 让 wait_or_skip 只做判定不做睡眠。
    monkeypatch.setattr(configs, "account_max_wait_seconds", 0)

    for name, value in (
        ("circuit_open_threshold", OPEN_THRESHOLD),
        ("circuit_open_window_s", OPEN_WINDOW_S),
        ("circuit_min_dwell_s", MIN_DWELL_S),
        ("circuit_429_cooldown", COOLDOWN_429_S),
    ):
        monkeypatch.setattr(configs, name, value, raising=False)
    yield


@pytest.fixture
def clock(monkeypatch):
    """可控时钟：推进的是所有模块共用的 time.time()，不产生真实等待。"""
    stub = _Clock()
    monkeypatch.setattr(time, "time", stub)
    return stub


@pytest.fixture
def token():
    """每个测试一个全新 token：实现新增的内存态字典不需要在 fixture 里逐个清空。"""
    return "tok-circuit-" + uuid.uuid4().hex[:12]


# ---------------------------------------------------------------------------
# 只读契约的读取助手。缺接口时以 pytest.fail 收场（测试失败，不是收集失败）
# ---------------------------------------------------------------------------

def _require(name):
    fn = getattr(circuit, name, None)
    if fn is None:
        pytest.fail(
            f"circuit.{name}() 不存在。本文件是 W2-A 的目标规格：三态熔断至少需要 "
            f"CircuitState / circuit_state() / snapshot_circuit_state()，"
            f"完整只读契约见模块 docstring。",
            pytrace=False,
        )
    return fn


def _snapshot(token):
    snap = _require("snapshot_circuit_state")(token)
    return snap if isinstance(snap, dict) else {}


_ALIASES = {"HALFOPEN": "HALF_OPEN", "HALF": "HALF_OPEN", "HALF-OPEN": "HALF_OPEN"}


def _state(token):
    """账号熔断态的归一读法：'CLOSED' / 'OPEN' / 'HALF_OPEN'。

    优先 circuit_state()（准入层读法），退回 snapshot_circuit_state()["state"]。
    没有记录 == 从未熔断 == CLOSED（初始态就是 CLOSED）。
    """
    reader = getattr(circuit, "circuit_state", None)
    raw = reader(token) if reader is not None else _snapshot(token).get("state")
    if raw is None:
        return "CLOSED"
    name = getattr(raw, "name", None)
    if name is None:
        name = getattr(raw, "value", None) if not isinstance(raw, str) else raw
    key = str(name).strip().upper().replace("-", "_").replace(" ", "_")
    return _ALIASES.get(key, key)


def _error_count(token):
    """窗口内累计的错误次数。没有记录视为 0（干净状态）。"""
    return int(_snapshot(token).get("error_count") or 0)


def _settle(token):
    """驱动一次可选的显式结算。转移也可以发生在准入路径或读路径上，两者都接受。"""
    fn = getattr(circuit, "maybe_open_halfopen", None)
    if fn is not None:
        fn(token)


def _report_error(token, status_code, detail, retry_after_s=None, bucket_id=None):
    """走 §4.4 的响应归因入口上报一次错误。

    retry_after_s 模拟上游 429 的 `Retry-After` header（W2-B 要求
    handle_response_error 接受 headers）；实现还没接受该参数时给出明确失败。
    """
    kwargs = {}
    if retry_after_s is not None:
        kwargs["headers"] = {"Retry-After": str(retry_after_s)}
    try:
        return circuit.handle_response_error(token, bucket_id, status_code, detail, **kwargs)
    except TypeError as exc:
        if kwargs:
            pytest.fail(
                f"circuit.handle_response_error() 尚未接受上游 headers（W2-B 目标）：{exc}",
                pytrace=False,
            )
        raise


def _drive_to_open(token):
    """用账号级 429 累计满 open_threshold 次错误 → OPEN（§4.1 CLOSED → OPEN）。"""
    for _ in range(OPEN_THRESHOLD):
        _report_error(token, 429, RATE_LIMITED_DETAIL)


def _expire_cooldown(clock, token):
    """把时间推进到 next_available 之后并结算——OPEN → HALF_OPEN 的触发条件（§4.1）。"""
    remaining = cooldown.get_next_available(token) - clock()
    clock.advance(max(0.0, remaining) + 1.0)
    _settle(token)


# ---------------------------------------------------------------------------
# 现象 1：在 open_threshold 次错误后转 OPEN（§4.1 / §7.3）
# ---------------------------------------------------------------------------

def test_open_after_threshold_errors(clock, token):
    """阈值以下保持 CLOSED，第 open_threshold 次错误转 OPEN。"""
    for _ in range(OPEN_THRESHOLD - 1):
        _report_error(token, 429, RATE_LIMITED_DETAIL)
    assert _state(token) == "CLOSED", (
        f"{OPEN_THRESHOLD - 1} 次错误（< open_threshold={OPEN_THRESHOLD}）不得熔断"
    )

    _report_error(token, 429, RATE_LIMITED_DETAIL)
    assert _state(token) == "OPEN", (
        f"open_window_s={OPEN_WINDOW_S}s 内累计 {OPEN_THRESHOLD} 次错误后必须转 OPEN（§4.1）"
    )
    assert _error_count(token) >= OPEN_THRESHOLD, (
        "OPEN 是「累计 open_threshold 次」的结果，计数不得在触发时被清零"
        "（只有 HALF_OPEN → CLOSED 才清零，§4.1）"
    )


def test_errors_outside_window_do_not_accumulate(clock, token):
    """窗口外的历史错误不计入：open_window_s 是滑动窗口，不是终身计数（§4.1）。"""
    for _ in range(OPEN_THRESHOLD - 1):
        _report_error(token, 429, RATE_LIMITED_DETAIL)

    clock.advance(OPEN_WINDOW_S + 1)

    _report_error(token, 429, RATE_LIMITED_DETAIL)
    assert _state(token) == "CLOSED", (
        f"{OPEN_THRESHOLD - 1} 次旧错误（已出 {OPEN_WINDOW_S}s 窗口）+ 1 次新错误 "
        f"不得凑成 OPEN；窗口过期后计数必须从零重新开始"
    )


# ---------------------------------------------------------------------------
# 现象 2：OPEN 状态下所有准入调用被拒绝（§4.3 / §7.3 / §8 不变量 3）
# ---------------------------------------------------------------------------

async def test_open_denies_every_admission(clock, token):
    """OPEN 的拒绝是 cooldown / 503（ACCOUNT_THROTTLED），且只针对这个账号。"""
    _drive_to_open(token)
    assert _state(token) == "OPEN"

    for attempt in range(2):
        ctx = await guard.acquire_context(token)
        try:
            assert ctx.admission_denied is True, f"OPEN 下第 {attempt + 1} 次准入不得放行"
            assert ctx.denial_reason == "cooldown", (
                f"OPEN 的拒绝原因是 cooldown（§4.3），实际 {ctx.denial_reason!r}"
            )
            assert ctx.denial_category == guard.CATEGORY_ACCOUNT_THROTTLED
            assert ctx.denial_status == 503
            assert ctx.concurrency_acquired is False
            assert ctx.retry_after_s > 0, (
                "Retry-After = next_available - now（§4.3），必须给出还要等多久"
            )
        finally:
            guard.release_context(ctx)

    # 对照组：同样一条准入路径，健康账号必须被放行。
    # 否则「被拒」可能只是全局拦截，证明不了这是账号维度的熔断。
    control = await guard.acquire_context(token + "-healthy")
    try:
        assert control.admission_denied is False, (
            "对照组失败：OPEN 的拒绝必须来自该账号的熔断态，不是全局拦截"
        )
    finally:
        guard.release_context(control)


# ---------------------------------------------------------------------------
# 现象 3：OPEN 态过 next_available 且无在飞请求 → HALF_OPEN（§4.1 / §7.3）
# ---------------------------------------------------------------------------

async def test_open_reaches_half_open_after_deadline(clock, token):
    """冷却到期后 OPEN 必须让位给 HALF_OPEN，第一个请求作为探针被放行。"""
    _drive_to_open(token)
    assert _state(token) == "OPEN"
    assert cooldown.get_next_available(token) > clock(), "OPEN 期间必须有未到期的退避"

    _expire_cooldown(clock, token)

    probe = await guard.acquire_context(token)
    try:
        assert probe.admission_denied is False, (
            "next_available 已过且无在飞请求 → 必须转入 HALF_OPEN 并放行探针；"
            "仍然被拒说明转移未实现"
        )
        assert probe.concurrency_acquired is True
    finally:
        guard.release_context(probe)

    _settle(token)
    assert _state(token) == "HALF_OPEN", (
        "到期后状态必须是 HALF_OPEN（不是 CLOSED：恢复要经过探针，§4.1）"
    )


# ---------------------------------------------------------------------------
# 现象 4：HALF_OPEN 下只有第一个请求被放行（§4.3 / §7.1 / §8 不变量 4）
# ---------------------------------------------------------------------------

async def test_half_open_admits_exactly_one_probe(clock, token):
    """探针在飞期间，同一账号的其余请求一律 deny(bucket_degraded)。"""
    _drive_to_open(token)
    _expire_cooldown(clock, token)

    probe = await guard.acquire_context(token)
    try:
        assert probe.admission_denied is False, "HALF_OPEN 的第一个请求是探针，必须放行"
        assert probe.concurrency_acquired is True

        # 探针仍在飞：并发上限是 2，所以「被拒」只能来自探针门控，
        # 而不是槽位恰好用完——门控必须在占槽位之前判定（§4.3）。
        for n in range(2, 4):
            other = await guard.acquire_context(token)
            try:
                assert other.admission_denied is True, (
                    f"第 {n} 个请求：HALF_OPEN 下不得有第二个在飞请求（§8 不变量 4）"
                )
                assert other.denial_reason == "bucket_degraded", (
                    f"其余请求的拒绝原因是 bucket_degraded（§4.3），实际 {other.denial_reason!r}"
                )
                assert other.denial_category == guard.CATEGORY_EXIT_DEGRADED
                assert other.denial_status == 503
                assert other.concurrency_acquired is False
            finally:
                guard.release_context(other)

        assert _state(token) == "HALF_OPEN"
    finally:
        guard.release_context(probe)


# ---------------------------------------------------------------------------
# 现象 5：探针成功 + 过 min_dwell_s → CLOSED，错误计数归零（§4.1 / §7.3）
# ---------------------------------------------------------------------------

async def test_probe_success_closes_after_min_dwell(clock, token):
    """探针 2xx 只是「观察到恢复」，等满 min_dwell_s 才回到 CLOSED。"""
    _drive_to_open(token)
    _expire_cooldown(clock, token)

    probe = await guard.acquire_context(token)
    assert probe.admission_denied is False
    assert _state(token) == "HALF_OPEN"

    await guard.report_success(probe)  # 探针返回 2xx
    assert _state(token) == "HALF_OPEN", (
        f"探针成功但 dwell 未满：不得提前关闭（§4.1 要求「2xx + 持续 {MIN_DWELL_S}s 无错」）"
    )

    clock.advance(MIN_DWELL_S + 1)
    _settle(token)
    assert _state(token) == "CLOSED", (
        f"探针成功且持续 {MIN_DWELL_S}s 无错后必须转 CLOSED（§4.1）"
    )
    assert _error_count(token) == 0, "转到 CLOSED 时错误计数清零（§4.1）"

    guard.release_context(probe)


# ---------------------------------------------------------------------------
# 现象 6：探针失败 → 回 OPEN，next_available 按梯度重新延长（§4.1 / §7.3）
# ---------------------------------------------------------------------------

async def test_probe_failure_reopens_with_fresh_backoff(clock, token):
    """探针拿到 4xx/5xx：回到 OPEN，并用梯度重新武装冷却，不得停在 HALF_OPEN。"""
    _drive_to_open(token)
    _expire_cooldown(clock, token)

    probe = await guard.acquire_context(token)
    try:
        assert probe.admission_denied is False
        before = cooldown.get_next_available(token)
        assert before <= clock(), "前提：HALF_OPEN 意味着冷却已经到期"

        _report_error(token, 429, RATE_LIMITED_DETAIL)  # 探针失败

        after = cooldown.get_next_available(token)
        assert _state(token) == "OPEN", "探针失败必须回到 OPEN（§4.1）"
        # after > before 由上面两条蕴含（before 在过去、after 在未来），不再单独断言：
        # 恒真的断言会伪装成分辨力（注入式验证：20 个错误实现无一条能打红它）
        assert after > clock(), "回到 OPEN 必须重新武装冷却，不能立刻再探"
        assert after - clock() >= COOLDOWN_429_S, (
            f"重新延长的时长不得短于当前梯度值（CIRCUIT_429_COOLDOWN={COOLDOWN_429_S}s）"
        )
    finally:
        guard.release_context(probe)


# ---------------------------------------------------------------------------
# 现象 7：Retry-After ≥ 上游 header 给出的值（§4.4 / §8 不变量 1）
# ---------------------------------------------------------------------------

def test_retry_after_never_shorter_than_upstream(clock, token):
    """实际退避 = max(上游 Retry-After, 当前梯度值)：上游值是硬下界。"""
    gradient_only = token + "-gradient"

    # 上游给的比梯度更严 → 取上游值
    _report_error(token, 429, RATE_LIMITED_DETAIL, retry_after_s=3600)
    assert cooldown.get_next_available(token) - clock() >= 3600, (
        "上游 Retry-After: 3600 是硬下界（§0 决策 2）：实际退避不得短于 3600s"
    )

    # 上游给的比梯度更松 → 取梯度值（max 的另一半）
    _report_error(gradient_only, 429, RATE_LIMITED_DETAIL, retry_after_s=10)
    backoff = cooldown.get_next_available(gradient_only) - clock()
    assert backoff >= COOLDOWN_429_S, (
        f"上游只给 10s 时必须取梯度 {COOLDOWN_429_S}s，实际 {backoff:.0f}s"
    )


# ---------------------------------------------------------------------------
# 现象 8：成功响应不缩短已有的 extend_cooldown 退避（§0 决策 8 / §8 不变量 8）
# ---------------------------------------------------------------------------

async def test_success_does_not_shorten_extended_cooldown(clock, token):
    """200 只前移节奏间隔，不覆盖更长的退避，也不越过 OPEN 直接回到 CLOSED。

    节奏冷却的单调不减由 cooldown.py 保证（本测试同时是它的回归护栏）；
    这里额外钉住熔断语义：§4.1 没有 OPEN → CLOSED 这条边，200 不能绕过探针。
    """
    _drive_to_open(token)
    assert _state(token) == "OPEN"

    before = cooldown.get_next_available(token)
    assert before - clock() > configs.account_min_interval_seconds, (
        "前提：429 设下的退避必须比常态节奏间隔更长，否则本测试不成立"
    )

    ctx = guard.AntibanContext(token=token, enabled=True)
    await guard.report_success(ctx)

    after = cooldown.get_next_available(token)
    assert after >= before, "成功一次不能把 429 设下的退避抹短（§0 决策 8）"
    assert _state(token) == "OPEN", (
        "200 不得让账号从 OPEN 提前回到 CLOSED：OPEN 只能经 HALF_OPEN 探针恢复（§4.1）"
    )


async def test_open_waits_for_old_request_even_after_semaphore_replacement(clock, token):
    old = await guard.acquire_context(token)
    try:
        _drive_to_open(token)
        concurrency._account_semaphores.pop(token, None)
        _expire_cooldown(clock, token)
        assert _state(token) == "OPEN"
        denied = await guard.acquire_context(token)
        assert denied.admission_denied
        guard.release_context(denied)
    finally:
        guard.release_context(old)
    _settle(token)
    assert _state(token) == "HALF_OPEN"


def test_stale_probe_release_does_not_release_new_generation(clock, token):
    _drive_to_open(token)
    _expire_cooldown(clock, token)
    old = guard.AntibanContext(token=token, enabled=True)
    assert guard._circuit_gate(old) is None
    _report_error(token, 429, RATE_LIMITED_DETAIL)
    _expire_cooldown(clock, token)
    current = guard.AntibanContext(token=token, enabled=True)
    assert guard._circuit_gate(current) is None
    try:
        guard.release_context(old)
        other = guard.AntibanContext(token=token, enabled=True)
        assert guard._circuit_gate(other) is other
        assert other.admission_denied
    finally:
        guard.release_context(current)


@pytest.mark.parametrize("stage", ["cooldown", "concurrency"])
async def test_cancelled_admission_returns_claimed_probe(monkeypatch, clock, token, stage):
    import asyncio

    async def cancel(*args, **kwargs):
        raise asyncio.CancelledError

    _drive_to_open(token)
    _expire_cooldown(clock, token)
    module, name = ((cooldown, "wait_or_skip") if stage == "cooldown"
                    else (concurrency, "acquire_lease"))
    with monkeypatch.context() as patch:
        patch.setattr(module, name, cancel)
        with pytest.raises(asyncio.CancelledError):
            await guard.acquire_context(token)
    probe = await guard.acquire_context(token)
    try:
        assert not probe.admission_denied
    finally:
        guard.release_context(probe)


async def test_request_queued_before_open_cannot_join_later_probe(monkeypatch, clock, token):
    real_acquire = concurrency.acquire_lease
    probe = None

    async def transition_while_waiting(request_token, **kwargs):
        nonlocal probe
        _drive_to_open(token)
        _expire_cooldown(clock, token)
        with monkeypatch.context() as patch:
            patch.setattr(concurrency, "acquire_lease", real_acquire)
            probe = await guard.acquire_context(token)
        return await real_acquire(request_token)

    monkeypatch.setattr(concurrency, "acquire_lease", transition_while_waiting)
    queued = await guard.acquire_context(token)
    try:
        assert queued.admission_denied
        assert not queued.concurrency_acquired
        assert not probe.admission_denied
    finally:
        guard.release_context(queued)
        guard.release_context(probe)


async def test_probe_transport_failure_reopens_without_a_bucket(clock, token):
    _drive_to_open(token)
    _expire_cooldown(clock, token)
    probe = await guard.acquire_context(token)
    try:
        await guard.report_network_error(probe, "TimeoutError")
        assert _state(token) == "OPEN"
        assert cooldown.get_next_available(token) > clock()
    finally:
        guard.release_context(probe)


async def test_stale_success_cannot_validate_new_probe(clock, token):
    _drive_to_open(token)
    _expire_cooldown(clock, token)
    old = await guard.acquire_context(token)
    await guard.report_error(old, 429, RATE_LIMITED_DETAIL)
    guard.release_context(old)
    _expire_cooldown(clock, token)
    current = await guard.acquire_context(token)
    try:
        await guard.report_success(old)
        clock.advance(MIN_DWELL_S + 1)
        _settle(token)
        assert _state(token) == "HALF_OPEN"
    finally:
        guard.release_context(current)


async def test_successful_probe_waits_out_dwell_without_another_probe(monkeypatch, clock, token):
    monkeypatch.setattr(configs, "account_min_interval_seconds", 0)
    monkeypatch.setattr(configs, "free_account_min_interval_seconds", 0)
    _drive_to_open(token)
    _expire_cooldown(clock, token)
    probe = await guard.acquire_context(token)
    await guard.report_success(probe)
    guard.release_context(probe)
    other = await guard.acquire_context(token)
    try:
        assert other.admission_denied
        assert _state(token) == "HALF_OPEN"
    finally:
        guard.release_context(other)
