"""429 归因与上游 Retry-After 传递 —— 访问保护层归因规格（W1-B）。先红，实现见波次 2。

判据来源（只从设计文档派生，不从现有实现反推）：
  `docs/ALGORITHM_ANTIBAN.md` §5（429 归因：账号 / 节点 / 端点三分，分类优先级，
  「不确定时归 account」的保守默认）、§4.4 与 §7.2（响应归因流程）、§8 不变量 1
  （Retry-After 上游值是硬下界）与不变量 7（归因为 node 时账号 backoff_level 不递增）。
  参数与口径取自 `docs/IMPLEMENTATION_ROADMAP.md` §1.1 与 `docs/ALGORITHM_ANTIBAN.md`
  §5.1（`Retry-After` 的两种合法格式）/ §5.2（退避梯度目标值）：
  `CIRCUIT_429_COOLDOWN=900`（梯度 900 → 1800 → 3600，`MAX_LEVEL=2` 封顶）、
  `CIRCUIT_CHALLENGE_COOLDOWN_S=3600`、`CIRCUIT_403_COOLDOWN=1800`。

为什么不能照现有实现写断言：现有 `circuit.handle_response_error` 没有 `headers` 入参、
429 只有账号级分支（一律按整数退避加倍）、没有节点归因、挑战冷却复用 403 的时长且
不改熔断态。从它反推出来的断言是现状快照，会把「节点被限也当成账号被限」「上游要求
等 1 小时我们只等 15 分钟」这类缺陷一起冻结成回归基线。本文件每条断言都能在文档里
找到出处。

本文件要求 / 沿用的接口（波次 2 的实现目标）
-------------------------------------------
    circuit.handle_response_error(token, bucket_id, status_code, detail, headers)
        W2-B 新增 `headers` 入参：§4.4 的归因流程要从上游响应头里读 `Retry-After`。
    circuit.classify_429(headers, detail) -> "account" | "node"
        §4.4 的 `scope = classify_429(headers, detail)`；判定表是 §5。
    circuit.circuit_state(token) / circuit.snapshot_circuit_state(token)
        三态熔断的只读契约（与 W1-A 的 `tests/test_circuit_halfopen.py` 同一份契约，
        不另造名字）：`snapshot_circuit_state(token)["backoff_level"]` 是本文件观测
        账号退避等级的读口。
    cooldown.get_next_available(token) / cooldown.get_cooldown_stats()
    bucket.get_bucket_meta(bucket_id)
        已有公开读取口，用来观测 `extend_cooldown` / `degrade_bucket` 的实际效果。

本套件不覆盖（设计文档未规定，或属其他工作项）
---------------------------------------------
  * 端点作用域：§5 第三行只能由**跨端点聚合**判定（「仅特定 `path_coarse` 出现 429，
    其他端点正常」），单个响应决定不了；§7 的「阶段二目标」表也把它列为未排期。
    因此 `handle_response_error` 的签名里**没有 `path_coarse`**——这是有意的省略，
    不是遗漏；`classify_429` 只返回 account / node 两个作用域。
    TODO（阶段二）：端点维度独立退避落地时，把 `path_coarse` 加回入参并在此补断言。
  * 节点聚合信号：§5 第二行的「同一 bucket 多账号同时 429」需要跨账号状态，而阈值与
    窗口未规定；本文件只覆盖单响应可判定的那半（`detail` 含 `too_many_requests`）。
  * 熔断态在准入层的后果（OPEN 后拒绝请求）属 W3-B，不在归因层。

一处已裁定的口径（§4.1 / §4.4，2026-09-15）：challenge **单次即 OPEN**，不参与
`open_threshold` 的累计；累计池只留 {429, auth_invalid}。§4.1 的转移表与 §4.4 的
challenge 分支已同步该裁定，本文件的现象 4 / 5 直接断言它。

另一处已裁定（2026-09-15）：§7 原把「节点维度 Retry-After 上游值传递」列为阶段二，
现已移出——§4.4 的 node 分支写的是 `degrade_bucket(bucket_id, retry_after)`，而
`retry_after = max(上游值, 梯度值)`，与本轮同范围。现象 2 因此钉住降级时长。

隔离：不联网、不落盘、不写真实 data/；时钟打桩，不产生真实等待。
"""

import time
import uuid

import pytest

import utils.configs as configs
import utils.globals as globals
from utils.antiban import bucket, circuit, cooldown, guard

# 路线图 §1.1 的参数基线 + `ALGORITHM_ANTIBAN.md` §5.2 的梯度目标值。
# fixture 用 raising=False 设进去：configs 里可能还没有这些名字，名字不存在也要跑出
# **行为断言失败**，而不是 setup 阶段的 AttributeError。
COOLDOWN_429_S = 900                  # CIRCUIT_429_COOLDOWN（§5.2：level 0；configs 默认值已按路线图 §1.1 降到 900）
CHALLENGE_COOLDOWN_S = 3600           # CIRCUIT_CHALLENGE_COOLDOWN_S（§5.2：独立常量，不乘 level）
COOLDOWN_403_S = 1800                 # CIRCUIT_403_COOLDOWN（configs 现状默认 3600）

# §5 的信号特征：账号侧标记与节点侧标记
ACCOUNT_SIGNALS = ("rate_limited", "chat_limit", "message_cap")
NODE_SIGNAL = "too_many_requests"

# 测量容差。时钟已打桩，理论上是精确值；留一点余量防止某个实现模块在 import 期
# 就绑定了真实的 time.time（那样会有毫秒级漂移）。远小于相邻梯度之差（900s）。
_SLACK_S = 5.0


class _Clock:
    """可推进的时钟。打的是 `time.time()` 本身——circuit / cooldown / bucket 共用它。"""

    def __init__(self, now=None):
        self.now = float(time.time() if now is None else now)

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += float(seconds)


@pytest.fixture(autouse=True)
def _isolate_antiban(monkeypatch):
    """清空模块级状态 + 掐断外部副作用（网络 / 落盘 / 真实代理）。"""
    cooldown._account_next_available.clear()
    cooldown._account_locks.clear()
    circuit._account_backoff_level.clear()
    circuit._bucket_network_errors.clear()
    globals.antiban_dead_tokens.clear()
    globals.error_token_list.clear()
    original_buckets = globals.antiban_bucket
    globals.antiban_bucket = {"buckets": {}, "account_index": {}}
    # 匿名计数是模块级全局：先清零，免得上一个测试文件留下的数字混进来。
    getattr(circuit, "reset_circuit_stats", lambda: None)()
    getattr(cooldown, "reset_cooldown_stats", lambda: None)()

    monkeypatch.setattr(bucket, "_persist", lambda: None)
    monkeypatch.setattr(bucket, "mark_used", lambda token: None)
    monkeypatch.setattr(circuit, "_persist_dead", lambda: None)

    monkeypatch.setattr(configs, "enable_antiban", True)
    for name, value in (
        ("circuit_429_cooldown", COOLDOWN_429_S),
        ("circuit_403_cooldown", COOLDOWN_403_S),
        ("circuit_challenge_cooldown_s", CHALLENGE_COOLDOWN_S),
    ):
        monkeypatch.setattr(configs, name, value, raising=False)
    yield
    globals.antiban_bucket = original_buckets


@pytest.fixture
def clock(monkeypatch):
    """可控时钟：推进的是所有模块共用的 time.time()，不产生真实等待。"""
    stub = _Clock()
    monkeypatch.setattr(time, "time", stub)
    return stub


@pytest.fixture
def token():
    """每个用例一个全新账号：实现新增的内存态字典不必逐个清空。"""
    return "tok-attribution-" + uuid.uuid4().hex[:12]


def _put_bucket(bucket_id, token, status="healthy"):
    globals.antiban_bucket["buckets"][bucket_id] = {
        "proxy_url": "socks5h://w1b-testonly:secret@203.0.113.7:1080",
        "proxy_name": "w1b-testonly",
        "group": "",
        "accounts": [token],
        "last_request_at": {},
        "status": status,
        "degraded_until": 0,
        "created_at": 0,
    }
    return bucket_id


def _report_error(token, bucket_id, status_code, detail, headers=None):
    """按 §4.4 的入口上报一次响应归因。

    走真实入口而不是直接调内部分类函数：本文件要钉的是「上游这么答，我们这么动」，
    内部分类器只是实现细节。`headers` 是 W2-B 的新入参——实现还没接受它时给出明确
    失败（缺的是签名，不是行为），而不是把一个 TypeError 丢给读者猜。
    """
    try:
        return circuit.handle_response_error(token, bucket_id, status_code, detail, headers=headers or {})
    except TypeError as exc:
        if "headers" in str(exc):
            pytest.fail(
                f"circuit.handle_response_error() 尚未接受 headers 入参（W2-B 的目标签名）：{exc}",
                pytrace=False,
            )
        raise  # 与签名无关的 TypeError 是真 bug，原样抛出，不要伪装成「接口还没做」


def _require(name):
    fn = getattr(circuit, name, None)
    if fn is None:
        pytest.fail(
            f"circuit.{name}() 不存在。三态熔断的只读契约见 tests/test_circuit_halfopen.py "
            f"与本文件 docstring：至少需要 CircuitState / circuit_state() / snapshot_circuit_state()。",
            pytrace=False,
        )
    return fn


_ALIASES = {"HALFOPEN": "HALF_OPEN", "HALF": "HALF_OPEN", "HALF-OPEN": "HALF_OPEN"}


def _state(token):
    """账号熔断态的归一读法：'CLOSED' / 'OPEN' / 'HALF_OPEN'。没有记录 == CLOSED。"""
    reader = getattr(circuit, "circuit_state", None)
    raw = reader(token) if reader is not None else _require("snapshot_circuit_state")(token).get("state")
    if raw is None:
        return "CLOSED"
    name = getattr(raw, "name", None)
    if name is None:
        name = getattr(raw, "value", None) if not isinstance(raw, str) else raw
    key = str(name).strip().upper().replace("-", "_").replace(" ", "_")
    return _ALIASES.get(key, key)


def _backoff_level(token):
    """§3 的账号实体字段 backoff_level（0..N）。没有记录视为 0。"""
    snap = _require("snapshot_circuit_state")(token) or {}
    return int(snap.get("backoff_level") or 0)


def _remaining(token, clock):
    """账号此刻的剩余冷却秒数。"""
    return cooldown.get_next_available(token) - clock()


def _forget_cooldown(token):
    """清掉冷却残留，只做**测量前**的状态准备，不作为断言对象。

    `extend_cooldown` 单调不减（§0 决策 8）：上一级梯度留下的冷却会盖住下一级的
    读数，所以「下一次 429 落在哪一级」只有在没有残留时测得出来。
    """
    cooldown._account_next_available.pop(token, None)


def _assert_backoff(got, want, why):
    assert abs(got - want) <= _SLACK_S, f"退避应为 {want}s，实测 {got:.1f}s：{why}"


# ---------------------------------------------------------------------------
# 现象 1：429 + detail 含 rate_limited → scope=account，backoff_level 递增（§5 / §4.4）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("signal", ACCOUNT_SIGNALS)
def test_429_account_signal_extends_cooldown_and_advances_backoff_level(signal, clock, token):
    """账号侧限流标记 → 延长该账号冷却 + 等级加一，不动节点。"""
    bucket_id = _put_bucket("bkt::w1b-account", token)

    _report_error(token, bucket_id, 429, {"detail": signal})
    _assert_backoff(
        _remaining(token, clock), COOLDOWN_429_S,
        f"§5 第一行：detail 含 {signal} → scope=account → extend_cooldown(token, 梯度值)",
    )
    assert _backoff_level(token) == 1, (
        "§4.4：账号作用域命中后 backoff_level = min(level + 1, MAX_LEVEL)，"
        "第一次命中应是 1（梯度值在递增**之前**取，所以第一次仍是第一级）"
    )
    # §4.4 的字面 reason：rate_limit。延长原因进的是有界枚举，不是上游原文。
    assert cooldown.get_cooldown_stats()["extend_reasons"].get("rate_limit", 0) >= 1, (
        "延长冷却的 reason 必须是 rate_limit 枚举（§4.4 / §6 可观测性）"
    )
    assert bucket.get_bucket_meta(bucket_id).get("status") == "healthy", (
        "账号自己的速率限制不该把整个出口降级：§5 把账号级与节点级的应对分开，"
        "节点降级的代价是桶内所有账号一起退服"
    )

    # 等级确实递增了：第二次命中落到第二级，不是再来一次第一级
    _forget_cooldown(token)
    _report_error(token, bucket_id, 429, {"detail": signal})
    _assert_backoff(
        _remaining(token, clock), 2 * COOLDOWN_429_S,
        "backoff_level 未递增：第二次账号级 429 仍是第一级退避",
    )


# ---------------------------------------------------------------------------
# 现象 2：429 + scope=node → degrade_bucket，账号 backoff_level 不变（§5 / §8 不变量 7）
# ---------------------------------------------------------------------------

def test_generic_429_keeps_node_healthy(clock, token):
    bucket_id = _put_bucket("bkt::generic-429", token)
    _report_error(token, bucket_id, 429, {"code": NODE_SIGNAL})
    assert bucket.get_bucket_meta(bucket_id)['status'] == 'healthy'
    assert _backoff_level(token) == 1


@pytest.mark.parametrize("upstream_s", [0, 3600])
def test_generic_429_keeps_retry_after_on_account(upstream_s, clock, token):
    bucket_id = _put_bucket("bkt::generic-retry", token)
    _report_error(token, bucket_id, 429, {"code": NODE_SIGNAL},
                  headers={"Retry-After": str(upstream_s)})
    assert bucket.get_bucket_meta(bucket_id)['status'] == 'healthy'
    _assert_backoff(_remaining(token, clock), max(upstream_s, COOLDOWN_429_S), 'Retry-After remains a floor')


# ---------------------------------------------------------------------------
# 现象 3：429 + 上游 Retry-After: 3600 → extend_cooldown 实际时长 ≥ 3600s
#           （§0 决策 2 / §1 A 级证据 / §8 不变量 1）
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("header_name", ["Retry-After", "retry-after"])
def test_429_upstream_retry_after_is_a_hard_lower_bound(header_name, clock, token):
    """上游给出的等待时间是硬下界，梯度值不得把它压短。

    HTTP 头名大小写不敏感（RFC 9110 §5.1），而调用点传进来的通常是 httpx 的
    headers（键为小写），两种写法都必须读得到。
    """
    bucket_id = _put_bucket("bkt::w1b-retry-after", token)
    upstream_s = 3600

    _report_error(
        token, bucket_id, 429, {"detail": "rate_limited"},
        headers={header_name: str(upstream_s)},
    )

    got = _remaining(token, clock)
    assert got >= upstream_s, (
        f"上游 Retry-After: {upstream_s} 是硬下界（§8 不变量 1）："
        f"实际只等了 {got:.1f}s，梯度值 {COOLDOWN_429_S}s 把它压短了"
    )
    assert got <= upstream_s + _SLACK_S, (
        f"§4.4 是 max(上游值, 梯度值)，不是两者相加：实测 {got:.1f}s 超过上游给的 {upstream_s}s"
    )


# §5.1（2026-09-15 裁定）：Retry-After 的两种合法形式都要解析。
#   delay-seconds  直接取秒数
#   HTTP-date      与当前时间求差；负数按 0
#   解析失败（格式非法 / 日期不可解析）→ 按 0，退回梯度值；解析失败不是错误
# ---------------------------------------------------------------------------

# 刻意取一个既不是 900 也不是 1800 的秒数：用它才能证明「真的解析了日期」，
# 而不是解析失败后退回梯度值。
_HTTP_DATE_OFFSET_S = 2700


def _http_date_in(seconds_from_now: float) -> str:
    """构造一个 RFC 9110 §10.2.3 的 HTTP-date（IMF-fixdate）字符串。"""
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime

    return format_datetime(datetime.now(timezone.utc) + timedelta(seconds=seconds_from_now))


def test_429_retry_after_http_date_is_parsed_to_seconds(clock, token):
    """§5.1：HTTP-date 形式要与当前时间求差，当成秒数用。"""
    from datetime import datetime, timezone
    from email.utils import parsedate_to_datetime

    bucket_id = _put_bucket("bkt::w1b-http-date", token)
    header_value = _http_date_in(_HTTP_DATE_OFFSET_S)
    # 与实现同样做「日期 − 现在」：format_datetime 截断到秒，误差在 1s 内
    expected_s = (parsedate_to_datetime(header_value) - datetime.now(timezone.utc)).total_seconds()

    _report_error(token, bucket_id, 429, {"detail": "rate_limited"},
                  headers={"Retry-After": header_value})

    _assert_backoff(
        _remaining(token, clock), expected_s,
        f"§5.1：Retry-After 是 HTTP-date（{header_value}）时，退避应取「日期 − 当前时间」"
        f"≈{expected_s:.0f}s；只认秒数形式的实现会退回梯度值 {COOLDOWN_429_S}s",
    )


@pytest.mark.parametrize("header_value", [
    _http_date_in(-3600),
    "Fri, 32 Foo 2026 99:99:99 GMT",
    "not-a-date",
], ids=["expired-http-date", "impossible-date", "malformed"])
def test_429_retry_after_unusable_value_falls_back_to_the_gradient(header_value, clock, token):
    """§5.1：过期的 HTTP-date 与非法格式都按 0 处理，退回梯度值。

    「过期」这条不是形式问题：时钟偏差或上游给的过去时间会算出**负数**。
    负数既不能变成负退避（`extend_cooldown` 对 `seconds <= 0` 直接返回，等于这次
    限流不设防），也不能变成「不设退避」——两种都会把 §8 不变量 1 的下界抹掉。
    """
    bucket_id = _put_bucket("bkt::w1b-http-date-fallback", token)

    try:
        _report_error(token, bucket_id, 429, {"detail": "rate_limited"},
                      headers={"Retry-After": header_value})
    except Exception as exc:
        pytest.fail(
            f"§5.1：Retry-After 解析失败不是错误，不阻断响应处理；"
            f"headers['Retry-After']={header_value!r} 却抛出了 {type(exc).__name__}: {exc}",
            pytrace=False,
        )

    got = _remaining(token, clock)
    assert got > 0, (
        f"解析结果不得产生负退避（headers['Retry-After']={header_value!r}）："
        "负值会让 extend_cooldown 直接跳过，这一次 429 等于没有任何下界"
    )
    _assert_backoff(
        got, COOLDOWN_429_S,
        f"§5.1：解析失败或日期已过 → 按 0 处理 → retry_after = max(0, 梯度) = {COOLDOWN_429_S}s",
    )


# ---------------------------------------------------------------------------
# 现象 4 / 5：403 + 挑战 → extend_cooldown(CHALLENGE_COOLDOWN_S) 且 circuit → OPEN
#              （§0 决策 4 / §4.4 challenge 分支）
# ---------------------------------------------------------------------------

def test_403_turnstile_challenge_cools_account_and_opens_circuit(clock, token):
    """Turnstile 挑战：按挑战冷却时长退避，账号立刻转 OPEN。"""
    _assert_challenge_is_a_stop_signal(circuit.REASON_TURNSTILE, clock, token)


def test_403_arkose_challenge_cools_account_and_opens_circuit(clock, token):
    """Arkose 挑战：同上。挑战族必须各自归类，但降载动作一致。"""
    _assert_challenge_is_a_stop_signal(circuit.REASON_ARKOSE, clock, token)


def _assert_challenge_is_a_stop_signal(challenge_reason, clock, token):
    bucket_id = _put_bucket(f"bkt::w1b-{challenge_reason}", token)

    _report_error(token, bucket_id, 403, challenge_reason)

    _assert_backoff(
        _remaining(token, clock), CHALLENGE_COOLDOWN_S,
        f"§4.4：403 + {challenge_reason} → extend_cooldown(token, CHALLENGE_COOLDOWN_S)；"
        f"人工验证是更强的退服信号，冷却不能沿用 403 的 {COOLDOWN_403_S}s",
    )
    reasons = cooldown.get_cooldown_stats()["extend_reasons"]
    assert reasons.get(challenge_reason, 0) >= 1, (
        f"延长原因必须是挑战类型的枚举值（{challenge_reason}），不是 rate_limit："
        "§6 要求按 reason 区分挑战与限流的频率"
    )
    assert _state(token) == "OPEN", (
        "§4.4 challenge 分支：account.circuit_state = OPEN。"
        "重试挑战只会加速处置（§0 决策 4），所以这里不是「记一次错误等累计」。"
    )


# ---------------------------------------------------------------------------
# 现象 6：backoff_level 梯度 0→900 / 1→1800 / 2→3600（封顶），成功后归零
# ---------------------------------------------------------------------------

def test_429_backoff_gradient_steps_by_level_and_caps(clock, token):
    """连续账号级 429：退避按等级翻倍，到最高级封顶，不再增长。

    §5.2 强调过：§1 的 `1800→3600→7200` 是社区实测区间（B 级证据），§2 的同一串是对
    **旧实现**的描述——两处都不是目标值。目标值是 `CIRCUIT_429_COOLDOWN × 2^level`，
    封顶于 `MAX_LEVEL = 2`，即 900 / 1800 / 3600。
    """
    bucket_id = _put_bucket("bkt::w1b-gradient", token)
    # base × 2^level，MAX_LEVEL=2 封顶
    expected = [COOLDOWN_429_S, 2 * COOLDOWN_429_S, 4 * COOLDOWN_429_S, 4 * COOLDOWN_429_S]

    for level, want in enumerate(expected):
        _report_error(token, bucket_id, 429, {"detail": "rate_limited"})
        _assert_backoff(
            _remaining(token, clock), want,
            f"第 {level + 1} 次账号级 429（level {level}）的退避应为 {want}s："
            f"梯度的目标值见 ALGORITHM_ANTIBAN.md §5.2（current_backoff_seconds(level) = "
            f"CIRCUIT_429_COOLDOWN×2^level，路线图 §1.1 的 base={COOLDOWN_429_S}，MAX_LEVEL=2 封顶），"
            "不是 §1 那行社区区间（1800→3600→7200），也不是 §2 对旧实现的描述",
        )
        assert _backoff_level(token) == min(level + 1, 2), (
            f"§4.4：backoff_level = min(level + 1, MAX_LEVEL)，MAX_LEVEL=2 —— "
            f"第 {level + 1} 次命中后等级应为 {min(level + 1, 2)}"
        )


async def test_backoff_level_resets_after_a_successful_response(clock, token):
    """200 之后等级归零，但不得把已有退避抹短（§0 决策 8 / 路线图 W1-B 现象 6）。"""
    bucket_id = _put_bucket("bkt::w1b-reset", token)

    _report_error(token, bucket_id, 429, {"detail": "rate_limited"})
    assert _backoff_level(token) == 1, "前提：一次账号级 429 后等级为 1"

    before = cooldown.get_next_available(token)
    await guard.report_success(guard.AntibanContext(token=token, bucket_id=bucket_id, enabled=True))

    assert cooldown.get_next_available(token) >= before, (
        "§0 决策 8 / §8 不变量 8：成功只前移节奏间隔，不缩短已设下的退避。"
        "把「等级归零」实现成清空 next_available 就违反这条"
    )
    assert _backoff_level(token) == 0, "一次成功 → backoff_level 归零，下一次 429 从第一级重新开始"

    _forget_cooldown(token)
    _report_error(token, bucket_id, 429, {"detail": "rate_limited"})
    _assert_backoff(
        _remaining(token, clock), COOLDOWN_429_S,
        "等级归零的行为后果：下一次 429 回到第一级，而不是从第二级继续",
    )


# ---------------------------------------------------------------------------
# §5 判定表：分类优先级与保守默认
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("detail,expected_scope", [
    ("rate_limited", "account"),
    ("chat_limit", "account"),
    ("message_cap", "account"),
    ("too_many_requests", "account"),
    # 优先级：先看账号信号，再看节点聚合信号。两个都在时归 account。
    ("too_many_requests rate_limited", "account"),
    # 分类不确定时的默认行为：归 account（保守：宁可多等一个号，也不误判成节点问题）
    ("some_unrecognised_upstream_wording", "account"),
], ids=["rate_limited", "chat_limit", "message_cap", "too_many", "priority", "default"])
def test_429_scope_classifier_follows_section5(detail, expected_scope):
    """§4.4 的 `scope = classify_429(headers, detail)`；判定表与优先级来自 §5。"""
    classify = getattr(circuit, "classify_429", None)
    if classify is None:
        pytest.fail(
            "circuit.classify_429(headers, detail) 不存在：§4.4 的归因流程要它给出 "
            "account / node 作用域，§5 规定了判定表与优先级。",
            pytrace=False,
        )

    assert classify({}, {"detail": detail}) == expected_scope
