"""账号迁移（W2-D）：节点不好用 → 账号迁到健康节点。

规格来源（断言全部由设计文档派生，不从现有实现反推）：

  * ``docs/ALGORITHM_PROXY.md``
      §0 决策 2  节点不好用 → 账号**迁到健康节点**；节点恢复后迁回也合理
      §0 决策 3  风险是切换的**频率**，不是「换节点」本身
      §0 决策 6  只保留两条约束：地理/指纹一致、最短停留时间
      §2         账号有 preferred / current / since；preferred 是首选，不是唯一
      §3         节点三态；账号状态机（正常态 ↔ 迁出 ↔ 迁回）
      §4         当前账号数 = 分配记账；低于摘除阈值的节点不接新账号
      §5         迁移触发条件（degraded 持续 > T / unusable / preferred 恢复）与
                 「测一轮所有候选 → 选最优」
      §6.1       地理/指纹一致：设备时区、语言与 IP 国家同源，跨区迁移 = 账号自相矛盾
      §6.2       最短停留时间（滞回）；硬判定 unusable 是例外
      §7.2/§7.3  日志能定位到节点（redact_proxy 摘要）、降级/迁出必须留日志
      §8         不变量 1（一个账号一个节点）、2（健康时不迁移）、4（最短停留内不二次迁移）、
                 7（迁回需 preferred 健康 ∧ 已过最短停留）；3（地理相容）与 5（账号数上限）
                 按本项目约定只做接口预留
  * ``docs/IMPLEMENTATION_ROADMAP.md`` W2-D（``migrate_account(token, reason)`` 与
    ``[proxy][migrate] anon_id reason= from= to=`` 日志格式）。
    **注意**：W2-D 那行写的输入 ``test_rotation_account_migration.py`` 是错的，同文档 §0.1
    已更正——那个文件讲的是凭据轮换时 accounts 行的迁移，与本文件无关。

地形（实测，不作为断言依据）：``utils/antiban/bucket.py`` 今天把「账号-桶终身粘性、永不漂移」
写成核心不变量（模块 docstring 第 1 条 + ``assign_account`` 命中即 early return），没有任何
迁出路径：节点坏了账号只能留在原地等冷却（设计 §1 差距表第 1 行）。节点三态与共享选点函数在
``utils/proxy_probe.py``（W2-C）：``node_state`` / ``select_assignable`` /
``probe_all(..., evacuate=...)``。

隔离：不发任何网络请求（探测器全是替身）、不写真实 data/（``_persist`` 与 routing 写入打桩）。
节点用 RFC 5737 TEST-NET-3 地址与合成凭据——凭据只用来断言「它不出现在日志里」。
每个用例用不同的 host octet：节点登记处按 URL 键控，用例之间天然隔离。
"""

import asyncio
import logging

import pytest

import utils.configs as configs
import utils.globals as globals
from utils import proxy_probe
from utils.antiban import bucket
from utils.antiban.concurrency import anon_id
from utils.antiban.guard import redact_proxy

# 期望值是**枚举字面量**：它们会被写进日志，契约是值而不是属性名。
REASON_UNUSABLE = "node_unusable"
REASON_DEGRADED = "node_degraded"
REASON_PREFERRED = "preferred_recovered"

_CREDENTIALS = "miguser:migsecret"
_HOST_PREFIX = "203.0.113"

# routing 写入的桩：记录迁移有没有把绑定改到新出口（重启后不回退的前提）
ROUTING_WRITES = []


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    globals.antiban_bucket = {
        "buckets": {},
        "account_index": {},
        "account_preferred": {},
        "account_since": {},
    }
    globals.antiban_geo_cache.clear()
    globals.fp_map.clear()
    ROUTING_WRITES.clear()
    monkeypatch.setattr(bucket, "_persist", lambda: None)
    monkeypatch.setattr(
        bucket,
        "update_single_binding",
        lambda token, proxy_name="", proxy_url="", group_name=None: (
            ROUTING_WRITES.append({"token": token, "proxy_url": proxy_url,
                                   "proxy_name": proxy_name, "group": group_name})
            or {"proxy_url": proxy_url}
        ),
    )
    monkeypatch.setattr(configs, "enable_antiban", True)
    monkeypatch.setattr(configs, "strict_ip_binding", True)
    yield


# ---------------------------------------------------------------------------
# 合成节点、桶与替身
# ---------------------------------------------------------------------------


def _proxy_url(octet: int, port: int = 1080) -> str:
    return f"socks5h://{_CREDENTIALS}@{_HOST_PREFIX}.{octet}:{port}"


def _bucket_id(octet: int) -> str:
    return f"bkt::{_proxy_url(octet)}"


def _put_bucket(octet, *, status="healthy", accounts=(), degraded_at=None,
                degraded_until=0, plan_type=None):
    bucket_id = _bucket_id(octet)
    globals.antiban_bucket["buckets"][bucket_id] = {
        "proxy_url": _proxy_url(octet),
        "proxy_name": f"node-{octet}",
        "group": "",
        "accounts": list(accounts),
        "last_request_at": {},
        "status": status,
        "degraded_until": degraded_until,
        "degraded_at": degraded_at,
        "created_at": 0,
        "plan_type": plan_type,
    }
    return bucket_id


def test_repeated_degradation_preserves_longer_deadline_and_redacts_logs(monkeypatch, caplog):
    node_id = _put_bucket(240)
    monkeypatch.setattr(bucket, "_now", lambda: 1000.0)
    with caplog.at_level(logging.WARNING):
        bucket.degrade_bucket(node_id, 7200)
        bucket.degrade_bucket(node_id, 300)
    assert bucket.get_bucket_meta(node_id)["degraded_until"] >= 8200
    assert _CREDENTIALS not in caplog.text
    assert redact_proxy(_proxy_url(240)) in caplog.text


def _bind(token, bucket_id, *, since=0, preferred=None):
    """直接写绑定登记（等价于一次历史分配）：current / preferred / since。"""
    record = globals.antiban_bucket["buckets"][bucket_id]
    globals.antiban_bucket["account_index"][token] = bucket_id
    globals.antiban_bucket["account_preferred"][token] = preferred or bucket_id
    globals.antiban_bucket["account_since"][token] = since
    if token not in record["accounts"]:
        record["accounts"].append(token)
    return bucket_id


def _param(name: str, fallback: float) -> float:
    """读参数，口径与实现一致：configs 声明过就用它（W3-A 之后），否则用本模块常量。"""
    for attr in (name, name.lower()):
        value = getattr(configs, attr, None)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
            return float(value)
    return float(getattr(bucket, name, fallback))


def _set_param(monkeypatch, name: str, value: float) -> None:
    """把参数钉成给定值：两处都写，避免「谁来提供这个参数」决定用例是否有效。"""
    monkeypatch.setattr(bucket, name, float(value), raising=False)
    monkeypatch.setattr(configs, name.lower(), float(value), raising=False)


def _dwell_s() -> float:
    """最短停留时间（§6.2 的 M）。实现必须显式声明成可读常量，测试按声明值判边界。"""
    return _param("NODE_MIGRATE_DWELL_S", 300.0)


def _grace_s() -> float:
    """degraded 持续多久才允许迁出（§5 的 T）。同上，按声明值判边界。"""
    return _param("NODE_MIGRATE_DEGRADED_GRACE_S", 300.0)


def _stuck(octet, *, now, accounts=(), beyond_grace=1):
    """一个「已持续 degraded 到 grace 之外」的节点（§5：degraded 持续 > T 才迁）。"""
    at = now - _grace_s() - beyond_grace
    return _put_bucket(octet, status="degraded", degraded_at=at,
                       degraded_until=now + 10_000, accounts=accounts)


def _ok_probe(latency_s=0.0):
    async def probe(proxy_url):
        if latency_s:
            await asyncio.sleep(latency_s)
        return True
    return probe


async def _fail_probe(proxy_url):
    return False


async def _drive(octet, ok, tick):
    """把节点驱动到某个探测结果（W2-C 的公开入口，不发网络请求）。"""
    await proxy_probe.probe_all([_proxy_url(octet)], _ok_probe() if ok else _fail_probe, now=tick)


def _blob(caplog) -> str:
    return "\n".join(record.getMessage() for record in caplog.records)


# ---------------------------------------------------------------------------
# 现象 1（§2）：首次分配同时记下 preferred 与 current
# ---------------------------------------------------------------------------

async def test_first_assignment_records_current_and_preferred():
    bid = _put_bucket(11)

    assert bucket.assign_account("tok-first") == bid

    assert globals.antiban_bucket["account_index"]["tok-first"] == bid, "current 没有登记"
    assert bucket.account_location("tok-first")["preferred"] == bid, (
        "§2：账号要记下「首选节点」。没有 preferred 就没有迁回的落点"
    )


def test_a_legacy_binding_without_preferred_reads_as_preferred():
    """旧状态（本轮之前落的盘）没有 preferred：首选即当前，且不凭空发明最短停留时间。"""
    bid = _put_bucket(12)
    globals.antiban_bucket["account_index"]["tok-legacy"] = bid
    globals.antiban_bucket["buckets"][bid]["accounts"].append("tok-legacy")

    location = bucket.account_location("tok-legacy")

    assert location["preferred"] == bid
    assert location["since"] in (0, None), "存量绑定不得被发明出一个停留时间"


# ---------------------------------------------------------------------------
# 现象 2（§8 不变量 2）：节点健康时不得迁移
# ---------------------------------------------------------------------------

def test_a_healthy_node_is_never_migrated_away():
    now = 1_000_000
    current = _put_bucket(21)
    _put_bucket(22)  # 更空、更快，也不是迁移的理由
    _bind("tok-keep", current, since=0)

    assert bucket.migration_reason("tok-keep", now=now) is None, (
        "§8 不变量 2：current 健康时不得迁移——「有更好的节点」不是迁移理由"
    )


async def test_a_caller_cannot_move_an_account_off_a_healthy_node():
    now = 1_000_000
    current = _put_bucket(23)
    _put_bucket(24)
    _bind("tok-keep2", current, since=0)

    moved = await bucket.migrate_account("tok-keep2", REASON_DEGRADED, now=now)

    assert moved is None, "§8 不变量 2 是执行路径上的闸门，不只是判定函数的返回值"
    assert globals.antiban_bucket["account_index"]["tok-keep2"] == current
    assert ROUTING_WRITES == [], "不该发生任何出口改写"


async def test_the_sweep_leaves_healthy_pool_alone():
    now = 1_000_000
    current = _put_bucket(25)
    _put_bucket(26)
    _bind("tok-a", current, since=0)

    summary = await bucket.migrate_unhealthy_accounts(now=now)

    assert summary["migrated"] == 0
    assert globals.antiban_bucket["account_index"]["tok-a"] == current


# ---------------------------------------------------------------------------
# 现象 3（§5 + §3 裁定 2）：degraded 持续 > T 才迁，起算点是转入 degraded 那一刻
# ---------------------------------------------------------------------------

def test_degraded_node_is_left_alone_inside_the_grace_window():
    now = 2_000_000
    current = _stuck(31, now=now, beyond_grace=1)
    _put_bucket(32)
    _bind("tok-grace", current, since=0)
    degraded_at = globals.antiban_bucket["buckets"][current]["degraded_at"]

    reason = bucket.migration_reason("tok-grace", now=degraded_at + _grace_s() - 1)

    assert reason is None, (
        "degraded 还没持续到 T 就把账号搬走（§5）：这个窗口是留给节点自己抖回来的"
    )


async def test_degraded_node_migrates_after_the_grace_window():
    now = 2_000_000
    current = _stuck(33, now=now, beyond_grace=0)
    target = _put_bucket(34)
    _bind("tok-late", current, since=0)
    degraded_at = globals.antiban_bucket["buckets"][current]["degraded_at"]

    assert bucket.migration_reason("tok-late", now=degraded_at + _grace_s() - 1) is None
    assert bucket.migration_reason("tok-late", now=degraded_at + _grace_s() + 1) == REASON_DEGRADED

    moved = await bucket.migrate_account("tok-late", REASON_DEGRADED,
                                         now=degraded_at + _grace_s() + 1)

    assert moved == target, "§5：current 被判定 degraded 且持续 > T → 迁到健康节点"


async def test_the_sweep_migrates_accounts_off_a_degraded_node():
    now = 2_100_000
    current = _stuck(36, now=now)
    target = _put_bucket(37)
    _bind("tok-sweep", current, since=0)

    summary = await bucket.migrate_unhealthy_accounts(now=now)

    assert summary["migrated"] == 1
    assert summary["reasons"] == {REASON_DEGRADED: 1}
    assert globals.antiban_bucket["account_index"]["tok-sweep"] == target


def test_the_grace_clock_starts_when_the_node_enters_degraded(monkeypatch):
    """§3 裁定 2：起算点是**转入 degraded 的那一刻**，不是「首次失败的时刻」。

    实现若把起算点放在桶创建（远早于降级）上，第一个断言就会失败——
    它会在还没满 T 的时候就开始迁。
    """
    monkeypatch.setattr(configs, "enable_antiban", True)
    current = _put_bucket(35, accounts=("tok-clock",))
    _bind("tok-clock", current, since=0)

    bucket.degrade_bucket(current, seconds=3600)

    stored = globals.antiban_bucket["buckets"][current].get("degraded_at")
    assert stored is not None, "桶转入 degraded 时必须记下降级起点，否则「持续多久」无从判定"
    assert bucket.migration_reason("tok-clock", now=float(stored) + 1) is None
    assert bucket.migration_reason("tok-clock", now=float(stored) + _grace_s() + 1) == REASON_DEGRADED


def test_a_second_degradation_episode_restarts_the_grace_clock(monkeypatch):
    """自愈之后再次降级，是**新的一段**：起算点重新开始，不是接着上一段算。

    两段之间的恢复有两种入口：冷却窗自然过期（`heal_buckets` 还没跑到）与显式自愈。
    实现若只按「状态从非 degraded 变成 degraded」重置起点，第二种入口就会带着上一段
    的起点进新一段：第二段降级的第 1 秒被读成「已经坏了很久」，账号瞬间被搬走。
    """
    current = _put_bucket(38, accounts=("tok-episode",))
    _bind("tok-episode", current, since=0)
    clock = {"t": 3_100_000.0}
    monkeypatch.setattr(bucket, "_now", lambda: int(clock["t"]))

    bucket.degrade_bucket(current, seconds=3600)
    assert bucket.migration_reason("tok-episode", now=clock["t"] + _grace_s() + 1) == REASON_DEGRADED

    # 恢复入口一：冷却窗过期（heal_buckets 尚未运行，状态字段还是 degraded）
    clock["t"] += 4000
    assert bucket.migration_reason("tok-episode", now=clock["t"]) is None
    bucket.degrade_bucket(current, seconds=3600)
    assert bucket.migration_reason("tok-episode", now=clock["t"] + _grace_s() - 1) is None, (
        "第二段降级的第一秒就被当成「持续超过 T」：冷却窗过期后没有重置降级起点"
    )

    # 恢复入口二：显式自愈（heal_buckets）
    clock["t"] += 4000
    assert bucket.heal_buckets() == 1
    clock["t"] += 1000
    bucket.degrade_bucket(current, seconds=3600)
    assert bucket.migration_reason("tok-episode", now=clock["t"] + _grace_s() - 1) is None, (
        "自愈后再次降级仍是新的一段"
    )
    assert bucket.migration_reason("tok-episode", now=clock["t"] + _grace_s() + 1) == REASON_DEGRADED


# ---------------------------------------------------------------------------
# 现象 4（§6.2 例外 + §8 不变量 4 但书）：unusable 立刻迁，不等 T、不等最短停留
# ---------------------------------------------------------------------------

async def test_unusable_node_is_evacuated_immediately_even_inside_the_dwell_window():
    now = 4_000_000
    current = _put_bucket(41)
    target = _put_bucket(42)
    token = "tok-unusable"
    _bind(token, current, since=now - 1)  # 1 秒前刚迁入：仍在最短停留窗口内

    for index in range(3):
        await _drive(41, False, now + index * 60)
    degraded_at = now + 2 * 60
    await _drive(41, False, degraded_at + 600 + 1)
    assert proxy_probe.node_state(_proxy_url(41)) == "unusable"

    reason = bucket.migration_reason(token, now=degraded_at + 601)
    assert reason == REASON_UNUSABLE, (
        "§5：current 被判定 unusable → 立刻迁，不等 T；§6.2 的例外同样适用于最短停留"
    )

    moved = await bucket.migrate_account(token, REASON_UNUSABLE, now=degraded_at + 601)

    assert moved == target


async def test_a_dead_bucket_sheds_its_accounts():
    """设计 §1 差距表第 1 行要修的就是这条：死节点上的账号今天只能原地等冷却。"""
    now = 4_100_000
    current = _put_bucket(43, status="dead")
    target = _put_bucket(44)
    token = "tok-dead"
    _bind(token, current, since=now - 1)

    assert bucket.migration_reason(token, now=now) == REASON_UNUSABLE
    assert await bucket.migrate_account(token, REASON_UNUSABLE, now=now) == target
    assert token not in globals.antiban_bucket["buckets"][current]["accounts"]


# ---------------------------------------------------------------------------
# 现象 5（§6.2 / §8 不变量 4）：最短停留时间内不得二次迁移
# ---------------------------------------------------------------------------

def test_min_dwell_blocks_a_second_migration(monkeypatch):
    _set_param(monkeypatch, "NODE_MIGRATE_DEGRADED_GRACE_S", 10.0)
    moved_in_at = 5_000_000
    current = _put_bucket(51, status="degraded", degraded_at=moved_in_at - 10,
                          degraded_until=moved_in_at + 100_000)
    _put_bucket(52)
    _bind("tok-dwell", current, since=moved_in_at)

    assert bucket.migration_reason("tok-dwell", now=moved_in_at + 20) is None, (
        "迁入 20 秒就再次迁出：最短停留时间没有生效（§6.2 的滞回就是防这种抖动）"
    )
    assert bucket.migration_reason("tok-dwell", now=moved_in_at + _dwell_s() + 1) == REASON_DEGRADED


# ---------------------------------------------------------------------------
# 现象 6（§5）：落位点的排序键 —— 账号数升序 → 延迟升序 → 最近变更时间升序
# ---------------------------------------------------------------------------

async def test_migration_lands_on_the_node_with_the_fewest_accounts():
    """§5 排序**主键**是账号数：它必须压过延迟——否则热门快节点的负载会滚雪球。"""
    now = 6_000_000
    current = _stuck(61, now=now)
    crowded = _put_bucket(62, accounts=("tok-c1", "tok-c2"))
    empty = _put_bucket(63)
    _bind("tok-fewest", current, since=0)

    async def probe(proxy_url):
        await asyncio.sleep(0.005 if proxy_url == _proxy_url(62) else 0.09)
        return True

    moved = await bucket.migrate_account("tok-fewest", REASON_DEGRADED, now=now, probe=probe)

    assert moved == empty, (
        f"§5 排序主键是账号数升序：{crowded} 有 2 个账号（但测速更快）、{empty} 空"
        "（但更慢），应落到空的那个——按延迟优先的实现在这里会选错"
    )


async def test_migration_prefers_the_faster_node_at_equal_load():
    now = 6_100_000
    current = _stuck(64, now=now)
    slow = _put_bucket(65)
    fast = _put_bucket(66)
    _bind("tok-latency", current, since=0)

    async def probe(proxy_url):
        await asyncio.sleep(0.09 if proxy_url == _proxy_url(65) else 0.005)
        return True

    moved = await bucket.migrate_account("tok-latency", REASON_DEGRADED, now=now, probe=probe)

    assert moved == fast, (
        f"§5 次键是延迟升序：{slow} 与 {fast} 账号数相同，应落到测速更快的那个"
    )


async def test_migration_prefers_the_longest_stable_node_as_the_last_tiebreak():
    """§5 第三键：最近变更时间升序 —— 同样空、同样快时，选「最近没变过状态」的那个。"""
    now = 6_200_000
    current = _stuck(67, now=now)
    stable = _put_bucket(68)
    flappy = _put_bucket(69)
    _bind("tok-stable", current, since=0)

    # stable：早期抖过一次（1000 起连败 → 降级，2000/2400 成功 → 恢复，state_since=2400）
    for index in range(3):
        await _drive(68, False, 1000 + index * 60)
    await _drive(68, True, 2000)
    await _drive(68, True, 2400)
    # flappy：刚刚才抖回来（9000 起连败，10000/10400 成功 → state_since=10400）
    for index in range(3):
        await _drive(69, False, 9000 + index * 60)
    await _drive(69, True, 10000)
    await _drive(69, True, 10400)
    assert proxy_probe.node_state(_proxy_url(68)) == "healthy"
    assert proxy_probe.node_state(_proxy_url(69)) == "healthy"
    # 前两键必须相等，第三键才可见：把延迟钉成同一个值（测试装置写入 W2-C 的登记处）
    proxy_probe._nodes[_proxy_url(68)].latency_ms = 5.0
    proxy_probe._nodes[_proxy_url(69)].latency_ms = 5.0

    moved = await bucket.migrate_account("tok-stable", REASON_DEGRADED, now=now)

    assert moved == stable, (
        "§5 第三键是「最近变更时间升序」：刚抖过的节点排在长期稳定的节点之后"
    )


# ---------------------------------------------------------------------------
# 现象 7（§8 不变量 6 + §5：「同一个函数」）：合格落位点的过滤
# ---------------------------------------------------------------------------

async def test_migration_never_lands_on_a_degraded_node():
    now = 7_000_000
    current = _stuck(71, now=now)
    bad = _put_bucket(72, status="degraded", degraded_at=now - 10,
                      degraded_until=now + 100_000)   # 0 个账号，按「最空」本该赢
    good = _put_bucket(73, accounts=("tok-g1", "tok-g2"))
    _bind("tok-node6", current, since=0)

    moved = await bucket.migrate_account("tok-node6", REASON_DEGRADED, now=now)

    assert moved == good, (
        "§8 不变量 6：低于摘除阈值的节点不得接收任何新账号——degraded 节点不能因为「最空」而胜出"
    )


async def test_migration_never_exceeds_the_account_cap(monkeypatch):
    monkeypatch.setattr(configs, "bucket_max_accounts_per_ip", 1)
    now = 7_100_000
    current = _stuck(74, now=now)
    full = _put_bucket(75, accounts=("tok-f1",))
    roomy = _put_bucket(76)
    _bind("tok-cap", current, since=0)

    assert await bucket.migrate_account("tok-cap", REASON_DEGRADED, now=now) == roomy

    # 所有候选都到硬上限 → 不迁（迁过去就是超上限）
    globals.antiban_bucket["buckets"][roomy]["accounts"].append("tok-f2")
    _bind("tok-cap2", current, since=0)

    assert await bucket.migrate_account("tok-cap2", REASON_DEGRADED, now=now) is None
    assert globals.antiban_bucket["account_index"]["tok-cap2"] == current


async def test_the_account_cap_holds_without_the_node_registry_mirror(monkeypatch):
    """§8 不变量 5 由桶登记处自己保证，不依赖节点登记处跟上了。

    两个理由让这一点必须是硬要求：镜像会失败（节点登记处不可用时整支是空操作），
    而「保留期内的账号同样计入」这类账号只在桶登记处可见——上限数的就是它们。
    """
    monkeypatch.setattr(configs, "bucket_max_accounts_per_ip", 1)
    monkeypatch.setattr(bucket, "_mirror_accounts_to_node_registry", lambda: None)
    now = 7_150_000
    current = _stuck(7_150_010, now=now)
    full = _put_bucket(7_150_020, accounts=("tok-retained",))   # 保留期内的账号也算数
    roomy = _put_bucket(7_150_030)
    _bind("tok-cap3", current, since=0)

    moved = await bucket.migrate_account("tok-cap3", REASON_DEGRADED, now=now)

    assert moved == roomy, (
        "节点登记处没有镜像时账号被迁进了一个已达硬上限的桶：上限判定没有落在桶登记处"
    )


async def test_migration_does_not_pool_across_tiers(monkeypatch):
    """半专属分池是既有不变量：迁移也不跨档混池（free 号不迁进 plus 池）。"""
    monkeypatch.setattr(bucket, "_account_plan_type", lambda token: "free")
    now = 7_250_000
    current = _stuck(7_250_010, now=now)
    plus_pool = _put_bucket(7_250_020, plan_type="plus")          # 更空，但档位不符
    untyped = _put_bucket(7_250_030, accounts=("tok-other",))      # 未定型，任意档可用
    _bind("tok-tier", current, since=0)

    moved = await bucket.migrate_account("tok-tier", REASON_DEGRADED, now=now)

    assert moved == untyped, "free 号被迁进了 plus 池：迁移绕过了半专属分池"


def test_new_free_accounts_reuse_empty_previously_paid_exit(monkeypatch):
    monkeypatch.setattr(bucket, '_account_plan_type', lambda token: 'free')
    empty = _put_bucket(241, plan_type='plus')
    occupied = _put_bucket(242, plan_type='pro', accounts=('paid-user',))
    assert bucket.assign_account('new-free') == empty
    assert globals.antiban_bucket['buckets'][empty]['plan_type'] == 'free'
    assert bucket.assign_account('second-free') == empty
    assert globals.antiban_bucket['buckets'][occupied]['accounts'] == ['paid-user']


async def test_migration_never_lands_on_a_blacklisted_ip(monkeypatch):
    """既有行为：已知黑 IP 不进候选（`_pick_least_loaded_healthy` 的前置过滤）。"""
    now = 7_200_000
    current = _stuck(77, now=now)
    blacklisted = _put_bucket(78)
    clean = _put_bucket(79, accounts=("tok-c1",))
    _bind("tok-black", current, since=0)
    monkeypatch.setattr(bucket, "_ip_blocked", lambda url: url == _proxy_url(78))

    assert await bucket.migrate_account("tok-black", REASON_DEGRADED, now=now) == clean


# ---------------------------------------------------------------------------
# 现象 8（§6.1 / §8 不变量 3，接口预留）：地理/指纹一致
# ---------------------------------------------------------------------------

async def test_geo_incompatible_target_is_not_a_landing_candidate():
    now = 8_000_000
    current = _stuck(81, now=now)
    elsewhere = _put_bucket(82)                      # 最空，但国家与指纹矛盾
    same_region = _put_bucket(83, accounts=("tok-s1",))
    _bind("tok-geo", current, since=0)
    globals.fp_map["tok-geo"] = {"timezone": "Asia/Tokyo"}
    globals.antiban_geo_cache[f"{_HOST_PREFIX}.82"] = {"country": "US", "timezone": "America/Los_Angeles"}
    globals.antiban_geo_cache[f"{_HOST_PREFIX}.83"] = {"country": "JP", "timezone": "Asia/Tokyo"}

    assert bucket.geo_compatible("tok-geo", _proxy_url(83)) is True
    assert bucket.geo_compatible("tok-geo", _proxy_url(82)) is False

    moved = await bucket.migrate_account("tok-geo", REASON_DEGRADED, now=now)

    assert moved == same_region, (
        "§6.1：迁移不得把账号搬到与指纹矛盾的国家——指纹时区与目标国不符的节点不是合格落位点"
    )


async def test_unknown_geo_does_not_block_a_migration():
    """「判定不了」不得被读成「不相容」：否则存量账号（指纹时区是部署缺省值）再也迁不出去。"""
    now = 8_100_000
    current = _stuck(84, now=now)
    unknown_country = _put_bucket(85)
    _bind("tok-unknown", current, since=0)
    globals.fp_map["tok-unknown"] = {"timezone": "Asia/Tokyo"}   # geo 缓存里没有 85

    assert bucket.geo_compatible("tok-unknown", _proxy_url(85)) is True
    assert await bucket.migrate_account("tok-unknown", REASON_DEGRADED, now=now) == unknown_country


# ---------------------------------------------------------------------------
# 现象 9（§2 / §8 不变量 1）：一次迁移只动一个账号、只改一次出口
# ---------------------------------------------------------------------------

async def test_migration_moves_exactly_one_account_and_rewrites_the_binding():
    now = 9_000_000
    current = _stuck(91, now=now, accounts=("tok-stays",))
    target = _put_bucket(92)
    _bind("tok-stays", current, since=0)
    _bind("tok-moves", current, since=0)

    moved = await bucket.migrate_account("tok-moves", REASON_DEGRADED, now=now)

    assert moved == target
    assert token_in_any_bucket("tok-moves") == [target], "§8 不变量 1：一个账号同一时刻只在一个节点上"
    assert token_in_any_bucket("tok-stays") == [current], "迁移不得带走同桶的其它账号"
    assert bucket.get_bucket_proxy("tok-moves") == _proxy_url(92), "出网出口没有跟着变"
    assert bucket.get_bucket_proxy("tok-stays") == _proxy_url(91)
    assert ROUTING_WRITES == [{"token": "tok-moves", "proxy_url": _proxy_url(92),
                               "proxy_name": "node-92", "group": None}], (
        "迁移必须改写 routing 绑定，否则重启后账号又回到坏节点（§1 差距表第 1 行的实际后果）"
    )


def token_in_any_bucket(token):
    return [bid for bid, record in globals.antiban_bucket["buckets"].items()
            if token in record.get("accounts", [])]


# ---------------------------------------------------------------------------
# 现象 10（§2 / §5 / §8 不变量 7）：迁回 preferred
# ---------------------------------------------------------------------------

async def test_migrated_account_keeps_its_preferred_node_and_moves_back():
    now = 10_000_000
    preferred = _put_bucket(101)
    fallback = _put_bucket(102)
    token = "tok-back"
    _bind(token, preferred, since=0)

    # preferred 坏了 → 迁出
    globals.antiban_bucket["buckets"][preferred]["status"] = "dead"
    assert await bucket.migrate_account(token, REASON_UNUSABLE, now=now) == fallback
    assert bucket.account_location(token)["preferred"] == preferred, (
        "§2：迁出改的是 current；preferred 是「首选」，不被迁移改写"
    )

    # 迁入 fallback 后立刻迁回——最短停留时间未过，不得迁（§8 不变量 7）
    globals.antiban_bucket["buckets"][preferred]["status"] = "healthy"
    assert bucket.migration_reason(token, now=now + 10) is None, (
        "§8 不变量 7：迁回要等最短停留时间，否则两个时好时坏的节点会把账号来回甩"
    )

    later = now + _dwell_s() + 1
    assert bucket.migration_reason(token, now=later) == REASON_PREFERRED
    assert await bucket.migrate_account(token, REASON_PREFERRED, now=later) == preferred
    assert bucket.account_location(token)["current"] == bucket.account_location(token)["preferred"]


def test_a_recovered_preferred_is_not_chased_while_current_is_still_bad():
    """§5 第四条边是「允许但不强制」，但它不是「迁到任意健康节点」的通行证。"""
    now = 10_500_000
    preferred = _put_bucket(103, status="degraded", degraded_at=now - 1000,
                            degraded_until=now + 100_000)
    current = _put_bucket(104)
    _bind("tok-noback", current, since=0, preferred=preferred)

    assert bucket.migration_reason("tok-noback", now=now) is None, (
        "preferred 还在 degraded：此时迁过去等于把账号搬到一个已知坏的节点"
    )


async def test_migrating_back_lands_on_preferred_even_if_another_node_ranks_better():
    """§5 第四条边的目的地是确定的：迁**回**，不是「迁到当下最优的那个」。

    落点若交给排序，preferred 恢复只会把账号送到第三个节点上——多一次切换，
    而切换频率正是决策 3 要压住的东西。
    """
    now = 10_200_000
    preferred = _put_bucket(105)
    current = _put_bucket(106, accounts=("tok-p1",))    # 现在在的节点
    shiny = _put_bucket(107)                            # 空、有实测延迟、排序严格更优
    await _drive(107, True, now - 100)
    _bind("tok-back2", current, since=now - _dwell_s() - 1, preferred=preferred)

    moved = await bucket.migrate_account("tok-back2", REASON_PREFERRED, now=now)

    assert moved == preferred
    assert globals.antiban_bucket["buckets"][shiny]["accounts"] == []


# ---------------------------------------------------------------------------
# 现象 11（§5 + 严格绑定）：找不到落位点时不迁，账号保持绑定
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("strict", [True, False])
async def test_no_candidate_keeps_the_account_bound(monkeypatch, strict):
    monkeypatch.setattr(configs, "strict_ip_binding", strict)
    now = 11_000_000
    current = _stuck(111, now=now)
    _put_bucket(112, status="dead")
    _put_bucket(113, status="degraded", degraded_at=now - 10, degraded_until=now + 100_000)
    _bind("tok-stuck", current, since=0)

    moved = await bucket.migrate_account("tok-stuck", REASON_DEGRADED, now=now)

    assert moved is None
    assert globals.antiban_bucket["account_index"]["tok-stuck"] == current, (
        "STRICT_IP_BINDING 的协调方式：迁移失败时**不解绑**。账号留在原地，"
        "由准入层按桶状态拒绝（严格模式 503 / 宽松模式走默认出口），"
        "而不是让账号变成「未绑定」——那正是严格绑定承诺不做的漂移"
    )
    assert bucket.get_bucket_proxy("tok-stuck") == _proxy_url(111)
    assert ROUTING_WRITES == []


async def test_an_unbound_account_is_not_a_migration_case():
    now = 11_500_000
    _put_bucket(114)

    assert bucket.migration_reason("tok-unknown", now=now) is None, (
        "未绑定的账号是「分配」问题，不是「迁移」问题——迁移不得顺手给它建绑定"
    )
    assert await bucket.migrate_account("tok-unknown", REASON_DEGRADED, now=now) is None
    assert "tok-unknown" not in globals.antiban_bucket["account_index"]


# ---------------------------------------------------------------------------
# 现象 12（§7.2 / §7.3 + roadmap W2-D）：日志能定位节点、不含凭据
# ---------------------------------------------------------------------------

async def test_migration_log_names_reason_and_nodes_without_credentials(caplog):
    caplog.set_level(logging.DEBUG)
    now = 12_000_000
    current = _stuck(121, now=now)
    target = _put_bucket(122)
    token = "tok-logged"
    _bind(token, current, since=0)

    await bucket.migrate_account(token, REASON_DEGRADED, now=now)

    log = _blob(caplog)
    assert "[proxy][migrate]" in log, "§7.3：降级/迁出必须留日志（今天 degrade_bucket 是静默的）"
    assert f"anon_id={anon_id(token)}" in log, "日志要用匿名标识关联账号"
    assert "reason=node_degraded" in log
    assert f"from={redact_proxy(_proxy_url(121))}" in log, "§7.2：节点用 redact_proxy 摘要，可关联不可反推"
    assert f"to={redact_proxy(_proxy_url(122))}" in log
    for secret in (token, token[:6], token[:12], _proxy_url(121), _proxy_url(122), _CREDENTIALS):
        assert secret not in log, f"迁移日志泄漏了账号/出口凭据：{secret!r}"


# ---------------------------------------------------------------------------
# 现象 13（W2-C 集成）：节点转 unusable 时交出的账号要真的被迁走
# ---------------------------------------------------------------------------

async def test_the_evacuation_hook_migrates_the_accounts_a_probe_evicts():
    now = 13_000_000
    doomed = _put_bucket(131)
    target = _put_bucket(132)
    token = "tok-evacuated"

    assert bucket.assign_account(token) == doomed, "空池里两个健康桶，先落最早的那个"
    assert proxy_probe.node_accounts(_proxy_url(131)) == [anon_id(token)], (
        "§4：节点上的「当前账号数」是分配记账，分配时要镜像到节点登记处"
    )

    for index in range(3):
        await _drive(131, False, now + index * 60)
    degraded_at = now + 2 * 60
    await proxy_probe.probe_all(
        [_proxy_url(131)], _fail_probe, now=degraded_at + 601, evacuate=bucket.evacuate_node
    )

    assert globals.antiban_bucket["account_index"][token] == target, (
        "§3：节点转 unusable 时迁出全部账号——evacuate 钩子交出的匿名 id 必须能被迁移层用起来"
    )
    assert proxy_probe.node_accounts(_proxy_url(131)) == []
    assert sorted(proxy_probe.node_accounts(_proxy_url(132))) == [anon_id(token)]


# ---------------------------------------------------------------------------
# 现象 14：关闭开关时保持既有行为
# ---------------------------------------------------------------------------

async def test_migration_is_inert_when_antiban_is_disabled(monkeypatch):
    monkeypatch.setattr(configs, "enable_antiban", False)
    now = 14_000_000
    current = _stuck(141, now=now)
    _put_bucket(142)
    _bind("tok-off", current, since=0)

    assert bucket.migration_reason("tok-off", now=now) is None
    assert await bucket.migrate_account("tok-off", REASON_DEGRADED, now=now) is None
    assert await bucket.migrate_unhealthy_accounts(now=now) == {"migrated": 0, "candidates": 0, "reasons": {}}
    assert globals.antiban_bucket["account_index"]["tok-off"] == current


@pytest.mark.parametrize('state', ['degraded', 'unusable'])
def test_initial_assignment_excludes_active_probe_bad_node(monkeypatch, state):
    bad = _put_bucket(241)
    good = _put_bucket(242, accounts=['existing'])
    monkeypatch.setattr(proxy_probe, 'node_state', lambda url: state if url == _proxy_url(241) else 'healthy')
    assert bucket.assign_account('new-on-healthy-node') == good
    assert 'new-on-healthy-node' not in globals.antiban_bucket['buckets'][bad]['accounts']


async def test_legacy_binding_keeps_original_preferred_after_first_migration():
    original = _put_bucket(243, status='dead', accounts=['legacy'])
    replacement = _put_bucket(244)
    globals.antiban_bucket['account_index']['legacy'] = original
    assert 'legacy' not in globals.antiban_bucket['account_preferred']
    assert await bucket.migrate_account('legacy', REASON_UNUSABLE, now=1000, probe=_ok_probe())
    assert bucket.account_location('legacy')['current'] == replacement
    assert bucket.account_location('legacy')['preferred'] == original
    globals.antiban_bucket['buckets'][original]['status'] = 'healthy'
    assert await bucket.migrate_account('legacy', REASON_PREFERRED, now=1000 + _dwell_s() + 1, probe=_ok_probe())
    assert bucket.account_location('legacy')['current'] == original


def test_free_accounts_share_healthy_paid_exit_without_retyping(monkeypatch):
    monkeypatch.setattr(bucket, '_account_plan_type', lambda token: 'free')
    occupied = _put_bucket(243, plan_type='plus', accounts=('paid-user',))
    assert bucket.assign_account('free-user') == occupied
    assert globals.antiban_bucket['buckets'][occupied]['plan_type'] == 'plus'
    assert globals.antiban_bucket['buckets'][occupied]['accounts'] == ['paid-user', 'free-user']
