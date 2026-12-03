"""主动探测的结果必须作用在**请求路径**上（ALGORITHM_PROXY §4 / §8 不变量 6）。

规格来源：``docs/ALGORITHM_PROXY.md``
  §4  健康度是「测出来的」——主动探测的用途是「在用户受伤**之前**发现坏节点」
  §3  节点三态；unusable 要迁出全部账号
  §8  不变量 6：低于摘除阈值的节点不得接收任何新账号

为什么单独立一个文件：本文件断言的是**两个子系统之间**的那条缝 —— 探测器（W2-C，
``utils/proxy_probe``）测出的事实，有没有真的传到准入门（W3-B，``guard`` →
``circuit.bucket_ineligible_reason``）。各自模块内部全绿可以同时成立，而这条缝是断的。

地形（实测，不作为断言依据）：``circuit.bucket_ineligible_reason`` 原先只读
``bucket.get_bucket_meta()["status"]``，也就是**本地**登记处；而探测器的结论存在
``utils/proxy_probe`` 的另一个登记处里，两边由 ``bucket.node_health()`` 合并。少了
这一步合并，探测就只影响「以后的新分配」，真实流量会继续被打到一个已被判定不可用的
节点上，直到迁移扫描把账号搬走（degraded 最长等 ``NODE_MIGRATE_DEGRADED_GRACE_S``）。

隔离：不发任何网络请求（探测器是替身）、不写盘、不碰真实 DB。节点用 RFC 5737
TEST-NET-3 地址与合成凭据。
"""

import pytest

import utils.configs as configs
import utils.globals as globals
from utils import proxy_probe
from utils.antiban import bucket as antiban_bucket, circuit

# roadmap §1.2 的定值：只为构造「连续失败到降级/不可用」的轮次，不改变被判定的行为。
_DEGRADE_THRESHOLD = 3
_UNUSABLE_AFTER_S = 600

_CREDENTIALS = "gateuser:gatesecret"
_HOST_PREFIX = "203.0.113"


def _node(octet: int) -> str:
    return f"socks5h://{_CREDENTIALS}@{_HOST_PREFIX}.{octet}:1080"


def _put_bucket(proxy_url: str, *, status: str = "healthy") -> str:
    """一条**本地登记处读作健康**的桶记录 —— 这是本文件的关键前提。

    本地状态只有在真实请求失败并累计到阈值之后才会变坏，而这正是探测要抢先的那段。
    """
    bucket_id = f"bkt::{proxy_url}"
    globals.antiban_bucket["buckets"][bucket_id] = {
        "proxy_url": proxy_url,
        "proxy_name": "gate-node",
        "group": "",
        "accounts": [],
        "last_request_at": {},
        "status": status,
        "degraded_until": 0,
        "degraded_at": None,
        "created_at": 0,
        "plan_type": None,
    }
    return bucket_id


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    globals.antiban_bucket = {"buckets": {}, "account_index": {},
                              "account_preferred": {}, "account_since": {}}
    # 探测器登记处是模块级字典，测试之间必须清干净，否则上一轮的失败计数会串场
    proxy_probe._nodes.clear()
    monkeypatch.setattr(configs, "enable_antiban", True)
    yield
    proxy_probe._nodes.clear()


def _failing():
    async def probe(proxy_url):
        return False
    return probe


async def test_local_healthy_but_probe_proven_degraded_is_refused():
    """本地读作健康、探测器已判 degraded → 准入必须拒绝。

    这是「在用户受伤之前发现坏节点」的全部意义所在：如果准入只看本地状态，
    探测就只是一个统计口径，挡不住任何一次真实请求。
    """
    url = _node(210)
    bucket_id = _put_bucket(url)
    assert circuit.bucket_ineligible_reason(bucket_id) is None, \
        "前提：本地健康的节点在探测之前是放行的"

    for _ in range(_DEGRADE_THRESHOLD):
        await proxy_probe.probe_all([url], _failing(), now=1000.0)

    assert proxy_probe.node_state(url) == "degraded", "前提：连续失败达到降级阈值"
    reason = circuit.bucket_ineligible_reason(bucket_id)
    assert reason is not None, (
        "探测器已判定 degraded，准入却仍然放行 —— 探测结果没有作用在请求路径上"
    )
    assert reason == "bucket_degraded", f"degraded 的拒绝原因是可重试语义，实际 {reason!r}"


async def test_probe_proven_unusable_is_refused_as_dead_exit():
    """探测器判定 unusable → 准入按「出口不可用」拒绝（换号可解，重试同一个号无益）。"""
    url = _node(211)
    bucket_id = _put_bucket(url)

    for _ in range(_DEGRADE_THRESHOLD):
        await proxy_probe.probe_all([url], _failing(), now=1000.0)
    # 持续不可用超过阈值时长 → unusable
    await proxy_probe.probe_all([url], _failing(), now=1000.0 + _UNUSABLE_AFTER_S + 1)

    assert proxy_probe.node_state(url) == "unusable", "前提：持续不可用超过阈值"
    assert circuit.bucket_ineligible_reason(bucket_id) == "bucket_dead"


async def test_a_recovered_node_is_admitted_again():
    """恢复边要能回到放行：否则一次抖动会把节点永久摘掉。"""
    url = _node(212)
    bucket_id = _put_bucket(url)

    for _ in range(_DEGRADE_THRESHOLD):
        await proxy_probe.probe_all([url], _failing(), now=1000.0)
    assert circuit.bucket_ineligible_reason(bucket_id) is not None

    async def healthy(proxy_url):
        return True

    # 持续成功满恢复冷却窗（§3 裁定 3：不是「成功 N 次」）
    later = 1000.0 + _DEGRADE_THRESHOLD * configs.node_probe_interval_s
    for step in range(1, 40):
        await proxy_probe.probe_all([url], healthy, now=later + step * configs.node_probe_interval_s)

    assert proxy_probe.node_state(url) == "healthy"
    assert circuit.bucket_ineligible_reason(bucket_id) is None, \
        "恢复之后必须重新放行，否则探测把节点变成了单向门"


def test_a_never_probed_node_is_not_blocked():
    """未探测过 ≠ 坏（fail-open，与 bucket._node_probe_view 同一口径）。

    重启后整个节点池在首轮探测完成前若被拦下，代价是整池不可用 —— 比「还没测」
    被当成「测出来是坏的」更严重。
    """
    url = _node(213)
    bucket_id = _put_bucket(url)
    assert circuit.bucket_ineligible_reason(bucket_id) is None


def test_a_missing_bucket_record_is_not_escalated_by_the_merged_view():
    """桶记录整条缺失是簿记故障，不能被合并口径升级成整个号池 503。

    这条是回归护栏：合并口径读不到桶时返回 unusable，直接采信会让「状态文件部分写入」
    变成全局拒绝 —— 原有实现刻意选了「放行 + 异常计数」这个方向。
    """
    assert circuit.bucket_ineligible_reason("bkt::does-not-exist") is None
