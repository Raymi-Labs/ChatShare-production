"""节点主动探测与三态状态机 —— W1-C 的目标规格（W2-C 实现落地前，本文件必然失败）。

规格来源（断言全部由设计文档派生，不复述现有实现细节）：
  * ``docs/ALGORITHM_PROXY.md``
      §3  节点状态机 healthy / degraded / unusable 与两条恢复边
      §4  健康度是「测出来的」：定时主动探测，摘除阈值必须真的会摘
      §5  选节点：健康 ∧ 账号数升序（首次分配与迁移落位用的是同一个函数）
      §7  观测：节点级指标 + 沿用 ``redact_proxy`` 的摘要（可关联、不可反推）
      §8  不变量 6：低于摘除阈值的节点不得接收任何新账号
  * ``docs/IMPLEMENTATION_ROADMAP.md`` §1.2（参数）、W1-C（本文件的现象清单）、W2-C（实现范围）

地形（实测，不作为断言依据）：``utils/proxy_health.py`` 今天只有被动 EWMA
（``record`` / ``weighted_choice``），没有探测调度、没有状态机；``utils/fleet_health.py``
是**账号**级三维探针，不是节点探测。节点三态是完全新增的能力。

W2-C 需要补出的接口（行为由设计文档固定，形态由本文件固定）::

    async probe_all(nodes, probe, now=None, evacuate=None) -> dict
        nodes:    节点（代理 URL）序列
        probe:    async callable(proxy_url) -> bool，最小探测请求的替身/真身
        now:      本轮时间戳（秒）；None = 实现自己的时钟。状态转移在探测轮次上求值
        evacuate: 可选 callable(proxy_url, account_ids)，节点转 unusable 时调用一次
    node_state(proxy_url) -> "healthy" | "degraded" | "unusable"
    bind_account(proxy_url, account_id) / node_accounts(proxy_url)   # §4「当前账号数 = 分配记账」
    select_assignable(candidates) -> Optional[str]                   # §5 选节点；只返回 healthy
    snapshot_all_nodes() -> list[dict]
        每条含：node_id（redact_proxy 摘要）/ state / account_count /
                probe_success_count / probe_failure_count
    NODE_RECOVERY_COOLDOWN_S: float
        §3 只在 unusable -> healthy 的边上写了「探测恢复 ∧ 过冷却」，冷却时长没有数值：
        实现必须显式声明一个可读的常量，本文件按声明值判边界，不把数字写死在测试里

两处设计文档没写死、本文件按 roadmap 措辞取值的地方（实现可以反驳，但要同步改测试）：
  1. ``NODE_UNUSABLE_THRESHOLD_S`` 的起算点 = **转入 degraded 的时刻**
     （roadmap §1.2：「degraded 持续多久后视为 unusable」）。若从首次失败起算，
     阈值会提前一个降级窗口生效；本文件在 599s / 601s 两点上区分这两种读法。
  2. 降级判据是「**连续**失败」（§3 图上的边写着「探测/实测连续失败」）：中间夹一次
     成功即断连击。roadmap 的「失败计数用滑动窗口，不是累计」指的是重启后不继承历史。

隔离：不发任何网络请求（探测器全是替身），不写真实 DB、不碰真实代理。节点用
RFC 5737 TEST-NET-3 地址与合成凭据——凭据的存在只用来断言「它不出现在快照里」。
"""

import json

import pytest

import utils.configs as configs
from utils import proxy_health as ph
from utils.antiban.guard import redact_proxy

# ---------------------------------------------------------------------------
# 合成节点与替身
# ---------------------------------------------------------------------------

_CREDENTIALS = "probeuser:probesecret"
_HOST_PREFIX = "203.0.113"

# roadmap §1.2 的定值。实现未声明参数时用它兜底：只影响时间与次数的取值，
# 不改变被判定的行为（行为断言在两种取值下含义相同）。
_DOC_DEFAULTS = {
    "NODE_PROBE_INTERVAL_S": 60,
    "NODE_DEGRADE_THRESHOLD": 3,
    "NODE_MIGRATE_DWELL_S": 300,
    "NODE_UNUSABLE_THRESHOLD_S": 600,
}


def _node(octet, port=1080):
    """一个合成节点（代理 URL）。同一测试内用不同 octet；注册表按 URL 键控，测试间天然隔离。"""
    return f"socks5h://{_CREDENTIALS}@{_HOST_PREFIX}.{octet}:{port}"


def _api(name):
    fn = getattr(ph, name, None)
    if fn is None:
        pytest.fail(
            f"utils.proxy_health.{name} 不存在。本文件是 W2-C 的目标规格——"
            f"实现落地前这条失败就是预期结果，失败信息即实现清单。"
        )
    return fn


def _declared(name):
    """参数在 configs.py（W2-C 要求新增）或 proxy_health 里声明；两处都没有返回 None。"""
    for module in (configs, ph):
        for attr in (name, name.lower()):
            value = getattr(module, attr, None)
            if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
                return value
    return None


def _param(name):
    return _declared(name) or _DOC_DEFAULTS[name]


_COOLDOWN_NAMES = ("NODE_RECOVERY_COOLDOWN_S", "NODE_PROBE_RECOVERY_COOLDOWN_S",
                   "NODE_RECOVER_COOLDOWN_S")


def _recovery_cooldown_s():
    """§3「过冷却」的时长。设计文档与 roadmap 都没给数值，所以要求实现显式声明一个常量。"""
    for name in _COOLDOWN_NAMES:
        value = _declared(name)
        if value:
            return float(value)
    pytest.fail(
        "未找到节点恢复冷却常量（找过：%s）。ALGORITHM_PROXY.md §3 只在 "
        "unusable -> healthy 的边上写了「探测恢复 ∧ 过冷却」，冷却时长本身没有数值。"
        "实现必须把它显式声明成可读常量（proxy_health 或 configs），让测试与运维引用"
        "同一个真源，而不是埋进代码里的字面量。" % " / ".join(_COOLDOWN_NAMES)
    )


def _probe(results):
    """探测器替身：results 是 bool，或 {节点: bool}。不发任何网络请求。"""
    async def probe(proxy_url):
        if isinstance(results, dict):
            return bool(results.get(proxy_url, False))
        return bool(results)
    return probe


async def _sweep(nodes, results, now, evacuate=None):
    """跑一轮探测。签名不符时给可读的失败信息，而不是裸 TypeError。"""
    kwargs = {"now": now}
    if evacuate is not None:
        kwargs["evacuate"] = evacuate
    try:
        return await _api("probe_all")(list(nodes), _probe(results), **kwargs)
    except TypeError as exc:
        pytest.fail(
            "probe_all 的签名不符合规格：要求 "
            "async probe_all(nodes, probe, now=None, evacuate=None)；"
            f"实际报错：{exc}"
        )


def _snapshot_for(proxy_url):
    """在 snapshot_all_nodes() 里按摘要找回该节点的条目。"""
    redacted = redact_proxy(proxy_url)
    digest = redacted.rsplit(":", 1)[-1]
    entries = _api("snapshot_all_nodes")()
    for entry in entries:
        if entry.get("node_id") in (redacted, digest):
            return entry
    pytest.fail(
        f"snapshot_all_nodes() 里没有 {redacted} 的条目（要求字段 node_id / state / "
        f"account_count / probe_success_count / probe_failure_count）；实际拿到：{entries!r}"
    )


# ---------------------------------------------------------------------------
# 现象 1：探测成功不降级（且单次失败不构成降级）
# ---------------------------------------------------------------------------

async def test_successful_probes_never_degrade_a_node():
    node = _node(11)
    for tick in (1000.0, 1060.0, 1120.0, 1180.0):
        await _sweep([node], True, now=tick)
    assert _api("node_state")(node) == "healthy", "全成功的探测轮次不得改变节点状态"

    # §3 的边是「连续失败」：失败一次、成功一次、再失败两次，仍未达阈值 —— 不降级。
    for index, outcome in enumerate((False, True, False, False)):
        await _sweep([node], outcome, now=2000.0 + index * 60)
    assert _api("node_state")(node) == "healthy", (
        "中间夹了一次成功就断了连击，此时不得降级；降级判据是『连续』失败"
    )


# ---------------------------------------------------------------------------
# 现象 2：连续失败达 NODE_DEGRADE_THRESHOLD 次 → degraded
# ---------------------------------------------------------------------------

async def test_consecutive_failures_reach_the_degrade_threshold():
    node = _node(21)
    threshold = int(_param("NODE_DEGRADE_THRESHOLD"))
    base = 3000.0

    for index in range(threshold - 1):
        await _sweep([node], False, now=base + index * 60)
        assert _api("node_state")(node) == "healthy", (
            f"才失败 {index + 1} 次（阈值 {threshold}）就降级：摘除过于敏感"
        )

    await _sweep([node], False, now=base + (threshold - 1) * 60)
    assert _api("node_state")(node) == "degraded", (
        f"连续失败 {threshold} 次仍未转 degraded：摘除阈值没有真的会摘（§4）"
    )


# ---------------------------------------------------------------------------
# 现象 3：degraded 节点不再接受新账号分配（§8 不变量 6）
# ---------------------------------------------------------------------------

async def test_degraded_node_never_takes_new_accounts():
    loaded, idle, doomed = _node(31), _node(32), _node(33)
    threshold = int(_param("NODE_DEGRADE_THRESHOLD"))

    await _sweep([loaded, idle, doomed], True, now=4000.0)
    for index in range(threshold):
        await _sweep([doomed], False, now=5000.0 + index * 60)
    assert _api("node_state")(doomed) == "degraded"

    # 分配记账（§4「当前账号数」）：loaded 已有两个账号，idle 与 doomed 都是 0 个。
    # 只按「账号数升序」排的话，doomed 与 idle 并列最空 —— 这正是要挡住的情形。
    _api("bind_account")(loaded, "acct-1")
    _api("bind_account")(loaded, "acct-2")

    chosen = _api("select_assignable")([doomed, loaded, idle])
    assert chosen == idle, (
        "degraded 节点（账号数最少）抢走了新账号：低于摘除阈值的节点不得接收任何新账号"
    )

    assert _api("select_assignable")([doomed]) is None, (
        "候选里没有健康节点时必须分配失败（用户侧是「服务维护」态），不能退回到坏节点"
    )


# ---------------------------------------------------------------------------
# 现象 4：degraded 持续 NODE_UNUSABLE_THRESHOLD_S → unusable，并迁出全部账号
# ---------------------------------------------------------------------------

async def test_sustained_degradation_becomes_unusable_and_evacuates_accounts():
    node = _node(41)
    threshold = int(_param("NODE_DEGRADE_THRESHOLD"))
    unusable_s = float(_param("NODE_UNUSABLE_THRESHOLD_S"))
    base = 10_000.0

    for index in range(threshold):
        await _sweep([node], False, now=base + index * 60)
    degraded_at = base + (threshold - 1) * 60
    assert _api("node_state")(node) == "degraded"

    _api("bind_account")(node, "acct-a")
    _api("bind_account")(node, "acct-b")
    assert sorted(_api("node_accounts")(node)) == ["acct-a", "acct-b"]

    evicted = []

    def evacuate(proxy_url, account_ids):
        evicted.append((proxy_url, sorted(account_ids)))

    # 阈值内（自转入 degraded 起算 599s）：仍是 degraded，账号留在原地不动
    await _sweep([node], False, now=degraded_at + unusable_s - 1, evacuate=evacuate)
    assert _api("node_state")(node) == "degraded", (
        "未超过 NODE_UNUSABLE_THRESHOLD_S 就转 unusable：阈值起算点应是从转入 degraded 起算"
    )
    assert sorted(_api("node_accounts")(node)) == ["acct-a", "acct-b"]
    assert evicted == [], "还在 degraded 阶段就迁了账号（§5：degraded 需持续超过 T 才迁）"

    # 超过阈值（601s）：unusable，且账号全部迁出
    await _sweep([node], False, now=degraded_at + unusable_s + 1, evacuate=evacuate)
    assert _api("node_state")(node) == "unusable"
    assert _api("node_accounts")(node) == [], "节点转 unusable 后仍留着账号：没有迁出全部账号"
    assert evicted == [(node, ["acct-a", "acct-b"])] or evicted == [
        (redact_proxy(node), ["acct-a", "acct-b"])
    ], f"迁出没有把全部账号交给迁移方（§3：迁出全部账号）；实际拿到 {evicted!r}"


# ---------------------------------------------------------------------------
# 现象 5：探测恢复后经冷却 → 状态回 healthy
# ---------------------------------------------------------------------------

async def test_recovery_waits_out_the_cooldown_before_serving_again():
    cooldown = _recovery_cooldown_s()
    interval = float(_param("NODE_PROBE_INTERVAL_S"))
    assert cooldown >= interval, (
        f"恢复冷却 {cooldown}s 短于探测周期 {interval}s：下一个采样点就判回健康，等于没有冷却"
    )

    node = _node(51)
    threshold = int(_param("NODE_DEGRADE_THRESHOLD"))
    unusable_s = float(_param("NODE_UNUSABLE_THRESHOLD_S"))
    base = 20_000.0

    for index in range(threshold):
        await _sweep([node], False, now=base + index * 60)
    degraded_at = base + (threshold - 1) * 60
    await _sweep([node], False, now=degraded_at + unusable_s + 60)
    assert _api("node_state")(node) == "unusable"

    # 探测恢复：连续成功（INTERFACE_DESIGN §4.3.4 的「连续成功 3 次」与次数的读法都满足）
    recovered_at = degraded_at + unusable_s + 120
    for index in range(3):
        await _sweep([node], True, now=recovered_at + index)
    state = _api("node_state")(node)
    assert state != "healthy", (
        f"冷却未过就恢复健康（state={state}）：§3 的边是「探测恢复 ∧ 过冷却」两个条件"
    )

    # 冷却期满 → 回 healthy
    for offset in (cooldown - 1, cooldown, cooldown + 1):
        await _sweep([node], True, now=recovered_at + offset)
    assert _api("node_state")(node) == "healthy", "探测已恢复且冷却已过，仍不恢复"


async def test_degraded_node_returns_to_healthy_after_probes_recover():
    """§3 的 degraded -> healthy 边只写着「探测恢复」（不区分是否还要冷却，故只断言终点）。"""
    node = _node(52)
    threshold = int(_param("NODE_DEGRADE_THRESHOLD"))
    cooldown = _recovery_cooldown_s()

    for index in range(threshold):
        await _sweep([node], False, now=30_000.0 + index * 60)
    assert _api("node_state")(node) == "degraded"

    # 成功探测横跨一个冷却长度（无论实现要不要冷却，到这里都该恢复了）
    ticks = [40_000.0 + cooldown * step for step in range(3)]
    for tick in ticks:
        await _sweep([node], True, now=tick)
    assert _api("node_state")(node) == "healthy", "探测持续成功仍停留在 degraded：没有恢复路径"


# ---------------------------------------------------------------------------
# 现象 6：探测结果写入指标计数，节点标识用摘要、不含凭据
# ---------------------------------------------------------------------------

async def test_probe_results_are_counted_under_an_opaque_node_identity():
    good, bad = _node(61), _node(62)
    _api("bind_account")(good, "acct-9")

    await _sweep([good, bad], {good: True, bad: False}, now=50_000.0)
    await _sweep([good, bad], {good: True, bad: False}, now=50_060.0)
    await _sweep([good], {good: False}, now=50_120.0)

    good_snap, bad_snap = _snapshot_for(good), _snapshot_for(bad)
    assert (good_snap["probe_success_count"], good_snap["probe_failure_count"]) == (2, 1), (
        "探测结果没有按节点计入指标：成功 2 次 / 失败 1 次"
    )
    assert (bad_snap["probe_success_count"], bad_snap["probe_failure_count"]) == (0, 2), (
        "计数没有跟着节点走（疑似记成了全局计数）"
    )
    assert bad_snap["state"] == "healthy", "2 次失败未达阈值，不该降级"
    assert bad_snap["account_count"] == 0 and good_snap["account_count"] == 1, (
        "快照里的 account_count 与分配记账不一致"
    )

    # 节点标识：可关联（同一节点恒定、不同节点不同），不可反推（不含 URL / 凭据）
    redacted = redact_proxy(good)
    assert good_snap["node_id"] == redacted or redacted.endswith(good_snap["node_id"]), (
        f"节点标识没有沿用 redact_proxy 的摘要（§7.2）：{good_snap['node_id']!r}"
    )
    assert _snapshot_for(good)["node_id"] == good_snap["node_id"], "同一节点的标识不稳定，无法关联"
    assert bad_snap["node_id"] != good_snap["node_id"], "两个节点拿到同一个标识，无法区分"

    blob = json.dumps(_api("snapshot_all_nodes")(), ensure_ascii=False, default=str)
    for secret in (good, bad, _CREDENTIALS, "probeuser", "probesecret", f"{_HOST_PREFIX}.61"):
        assert secret not in blob, f"快照泄漏了节点原文/凭据：{secret!r}"


# ---------------------------------------------------------------------------
# 参数契约：探测行为的三个参数必须可读（roadmap §1.2 / W2-C）
# ---------------------------------------------------------------------------

def test_node_probe_parameters_are_declared():
    missing = [name for name in ("NODE_PROBE_INTERVAL_S", "NODE_DEGRADE_THRESHOLD",
                                 "NODE_UNUSABLE_THRESHOLD_S") if _declared(name) is None]
    assert not missing, (
        f"这些参数未在 utils/configs.py 或 utils/proxy_health.py 声明：{missing}。"
        "W2-C 要求把节点探测参数写进 configs（roadmap §1.2），而不是散在代码里的字面量"
    )
