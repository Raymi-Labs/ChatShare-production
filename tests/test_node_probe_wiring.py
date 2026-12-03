"""节点探测的生产实现与启动接线（W3-D）。

规格来源：
  * ``docs/ALGORITHM_PROXY.md`` §3 裁定 4（未探测节点 fail-open + 「W3 集成时必须让启动
    路径尽快跑首轮探测」的补偿条款）、§4（健康度是测出来的）、§5（迁出钩子）、
    §7.1/§7.2（节点级指标 + 节点只以摘要出现）
  * ``docs/INTERFACE_DESIGN.md`` §4.3.4（两级测速目标：最小可达性 → 目标站点轻量端点，
    同时拿到出口 IP 与地区）
  * ``docs/IMPLEMENTATION_ROADMAP.md`` W3-D（两个调度器必须接进生产，否则是死代码）
  * ``utils/configs.py`` ``UpstreamNotConfigured`` 的约束：显式留空的上游不得回落到
    chatgpt.com 之类的公开主机

隔离：不发任何网络请求（``node_probe.Client`` 全替身），不写真实 data/（geo 落盘打桩、
routing 只读内存）。节点用 RFC 5737 TEST-NET-3 地址与合成凭据——凭据只用来断言
「它不出现在日志里」。
"""

import asyncio

import pytest

import app  # noqa: F401  -- app.py 先注册路由，api.chat2api 才能独立导入
import utils.configs as configs
import utils.globals as globals
from utils import node_probe, proxy_probe
from utils.antiban import bucket, geo

_CREDENTIALS = "probeuser:probesecret"
_HOST_PREFIX = "203.0.113"


def _node(octet: int, port: int = 1080) -> str:
    return f"socks5h://{_CREDENTIALS}@{_HOST_PREFIX}.{octet}:{port}"


class _Resp:
    def __init__(self, status_code=200, text=""):
        self.status_code = status_code
        self.text = text
        self.headers = {}


_TRACE_BODY = (
    "fl=abc123\n"
    "h=chatgpt.com\n"
    "ip=198.51.100.77\n"
    "ts=1750000000.123\n"
    "loc=JP\n"
    "colo=NRT\n"
    "warp=off\n"
)


class _SpyClient:
    """``Client`` 替身：记录请求，按 URL 决定响应或异常（绝不建真连接）。"""

    instances = []

    responses = {}        # url 子串 -> _Resp
    errors = {}           # url 子串 -> Exception
    default_error = None  # 无匹配时的行为

    def __init__(self, proxy=None, timeout=15, verify=True, impersonate="safari15_3"):
        self.proxy = proxy
        self.timeout = timeout
        self.requests = []
        self.discarded = 0
        type(self).instances.append(self)

    async def get(self, url, headers=None, timeout=None, **kwargs):
        self.requests.append({"url": url, "timeout": timeout})
        for needle, error in type(self).errors.items():
            if needle in url:
                raise error
        for needle, response in type(self).responses.items():
            if needle in url:
                return response
        if type(self).default_error is not None:
            raise type(self).default_error
        return _Resp(404)

    async def discard(self):
        self.discarded += 1

    async def close(self):  # pragma: no cover - 探测只用 discard
        pass


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    _SpyClient.instances = []
    _SpyClient.responses = {}
    _SpyClient.errors = {}
    _SpyClient.default_error = None
    monkeypatch.setattr(node_probe, "Client", _SpyClient)
    monkeypatch.setattr(configs, "chatgpt_base_url_list", ["https://chatgpt.test"])
    monkeypatch.setattr(configs, "proxy_url_list", [], raising=False)
    monkeypatch.setattr(configs, "enable_antiban", True)
    monkeypatch.setattr(node_probe, "_probe_scheduler", None)
    monkeypatch.setattr(node_probe, "_probe_task", None)
    monkeypatch.setattr(node_probe, "_measurements", {})
    monkeypatch.setattr(geo, "_persist", lambda: None)
    globals.antiban_geo_cache.clear()
    proxy_probe._nodes.clear()
    yield
    proxy_probe._nodes.clear()
    globals.antiban_geo_cache.clear()


def _only_client() -> _SpyClient:
    assert len(_SpyClient.instances) == 1, "一次探测只应建一个客户端"
    return _SpyClient.instances[0]


def _urls(client: _SpyClient):
    return [request["url"] for request in client.requests]


# ---------------------------------------------------------------------------
# 两级目标（INTERFACE_DESIGN §4.3.4）
# ---------------------------------------------------------------------------


async def test_first_tier_failure_stops_before_the_target_site_request():
    """第一级就不可达的节点不值得再付一次 TLS 握手。"""
    _SpyClient.responses = {"cp.cloudflare.com": _Resp(502)}

    assert await node_probe.probe_node(_node(11)) is False

    client = _only_client()
    assert len(client.requests) == 1, (
        f"第一级失败后仍打了第二级：{_urls(client)}"
    )
    assert client.discarded == 1, "探测连接没有归还（会一直占着池子）"


async def test_a_rejection_at_the_target_site_is_a_failed_probe():
    """探测请求不带账号凭据，目标站点的 403/429 只可能是出口 IP 的事。"""
    _SpyClient.responses = {
        "cp.cloudflare.com": _Resp(204),
        "chatgpt.test": _Resp(403),
    }

    assert await node_probe.probe_node(_node(12)) is False

    record = node_probe.last_measurement(_node(12))
    assert record["ok"] is False and record["tier"] == 2 and record["status"] == 403


async def test_a_reachable_target_marks_the_node_healthy_and_harvests_the_exit_identity():
    """第二级一次请求同时给出：站点可达 + 出口 IP + 出口地区。"""
    _SpyClient.responses = {
        "cp.cloudflare.com": _Resp(204),
        "chatgpt.test": _Resp(200, _TRACE_BODY),
    }

    assert await node_probe.probe_node(_node(13)) is True

    client = _only_client()
    assert _urls(client) == [node_probe.TIER1_URL, "https://chatgpt.test/cdn-cgi/trace"]
    record = node_probe.last_measurement(_node(13))
    assert record["ok"] is True and record["tier"] == 2
    assert record["exit_ip"] == "198.51.100.77"
    assert record["exit_country"] == "JP"
    assert record["colo"] == "NRT"


async def test_reachability_does_not_depend_on_parsing_the_trace():
    """能拿到响应就是可达；正文不是 trace（被挑战、被换成了别的页面）不改变这个判定。"""
    _SpyClient.responses = {
        "cp.cloudflare.com": _Resp(204),
        "chatgpt.test": _Resp(200, "<html><body>Just a moment...</body></html>"),
    }

    assert await node_probe.probe_node(_node(14)) is True

    record = node_probe.last_measurement(_node(14))
    assert "exit_ip" not in record and "exit_country" not in record


async def test_a_missing_trace_path_on_a_mirror_is_still_reachability():
    """镜像站点没有 /cdn-cgi/trace：404 是路径的事，不是节点的事（§9 不归因站点语义）。"""
    _SpyClient.responses = {
        "cp.cloudflare.com": _Resp(204),
        "chatgpt.test": _Resp(404),
    }

    assert await node_probe.probe_node(_node(15)) is True


async def test_transport_errors_are_failures_never_exceptions():
    """连不通、建不出客户端，都只该是「这个节点不可用」，不是往上抛的异常。"""
    _SpyClient.default_error = ConnectionError("proxy refused")
    assert await node_probe.probe_node(_node(16)) is False

    _SpyClient.default_error = None
    _SpyClient.responses = {"cp.cloudflare.com": _Resp(204)}
    _SpyClient.errors = {"chatgpt.test": TimeoutError("timed out")}
    assert await node_probe.probe_node(_node(17)) is False
    assert node_probe.last_measurement(_node(17))["error"] == "TimeoutError"

    # 建客户端这一步就炸：同样只允许返回 False（启动路径会调用它）
    def _boom(**kwargs):
        raise ValueError("bad proxy syntax")

    _SpyClient.instances = []
    original = node_probe.Client
    node_probe.Client = _boom  # type: ignore[assignment]
    try:
        assert await node_probe.probe_node(_node(18)) is False
    finally:
        node_probe.Client = original


async def test_tier2_is_skipped_when_no_upstream_is_configured(monkeypatch):
    """显式留空的上游：不得回落到 chatgpt.com，第二级直接跳过（configs 的硬约束）。"""
    monkeypatch.setattr(configs, "chatgpt_base_url_list", [])

    assert node_probe.trace_url() is None
    _SpyClient.responses = {"cp.cloudflare.com": _Resp(204)}

    assert await node_probe.probe_node(_node(19)) is True

    client = _only_client()
    assert all("chatgpt" not in url for url in _urls(client)), (
        f"上游未配置却打了公开主机：{_urls(client)}"
    )
    assert node_probe.last_measurement(_node(19))["tier2"] == "skipped"


# ---------------------------------------------------------------------------
# 出口地区落进 geo 缓存：只在运维打开地区查询时（不越过配置开关）
# ---------------------------------------------------------------------------


def _prime_trace_response(octet: int):
    _SpyClient.responses = {
        "cp.cloudflare.com": _Resp(204),
        "chatgpt.test": _Resp(200, _TRACE_BODY),
    }
    return _node(octet)


async def test_measured_country_reaches_the_geo_cache_where_geo_lookups_are_on(monkeypatch):
    monkeypatch.setattr(configs, "ip_geo_provider", "ip-api")
    node = _prime_trace_response(21)

    assert await node_probe.probe_node(node) is True

    cached = geo.cached_geo(node)
    assert cached and cached["country"] == "JP"
    assert cached["timezone"] == "Asia/Tokyo"


async def test_measured_country_does_not_bypass_the_geo_switch(monkeypatch):
    """地区查询关着的时候，探测不许顺手改写请求路径要用的那本缓存。"""
    monkeypatch.setattr(configs, "ip_geo_provider", "none")
    node = _prime_trace_response(22)

    assert await node_probe.probe_node(node) is True

    assert geo.cached_geo(node) is None
    assert node_probe.last_measurement(node)["exit_country"] == "JP", (
        "开关关掉的是「落进缓存」，不是「拿到地区」"
    )


def test_record_measured_country_does_not_overwrite_a_fresh_reading():
    """TTL 内缓存是别的路径正在用的读数，一个探测结果不该在半途改写它。"""
    node = _node(23)
    fresh = {"country": "US", "timezone": "America/Los_Angeles", "_ts": 9_999_999_999}
    globals.antiban_geo_cache[geo.proxy_host(node)] = dict(fresh)

    assert geo.record_measured_country(node, "JP") is False
    assert geo.cached_geo(node)["country"] == "US"


def test_record_measured_country_ignores_countries_the_table_cannot_translate():
    """表外的国家拼不出 accept_language / timezone，写进去等于把「查不到」冒充成「查到了」。"""
    node = _node(24)

    assert geo.record_measured_country(node, "ZZ") is False
    assert geo.cached_geo(node) is None


# ---------------------------------------------------------------------------
# 节点池
# ---------------------------------------------------------------------------


def test_node_pool_unions_the_routing_pool_and_the_deployment_exits(monkeypatch):
    routing = {
        "proxies": [{"proxy_url": _node(31)}, {"proxy_url": _node(32)}, {"name": "no url"}],
        "bindings": {},
    }
    monkeypatch.setattr(globals, "routing_config", routing)
    monkeypatch.setattr(configs, "proxy_url_list", [_node(32), f"{_node(33)}{{}}"])

    pool = node_probe.node_pool()

    assert pool == [_node(31), _node(32)], (
        f"节点池没有覆盖 routing 池 ∪ 部署级出口（含去重、去模板）：{pool}"
    )


def test_node_pool_survives_an_unreadable_routing_config(monkeypatch):
    from utils import routing

    def _boom():
        raise RuntimeError("routing unreadable")

    monkeypatch.setattr(routing, "get_routing_config", _boom)
    monkeypatch.setattr(configs, "proxy_url_list", [_node(34)])

    assert node_probe.node_pool() == [_node(34)]


# ---------------------------------------------------------------------------
# 节流
# ---------------------------------------------------------------------------


async def test_throttling_bounds_how_many_probes_are_in_flight():
    """整池同时打上游是自伤：并发要有上限（50 个节点不该是 50 条连接同一毫秒起步）。"""
    in_flight = 0
    peak = 0
    seen = []

    async def probe(proxy_url):
        nonlocal in_flight, peak
        in_flight += 1
        peak = max(peak, in_flight)
        seen.append(proxy_url)
        await asyncio.sleep(0.01)
        in_flight -= 1
        return True

    limited = node_probe.throttled(probe, max_concurrency=2, stagger_s=0.0)
    await asyncio.gather(*(limited(_node(40 + index)) for index in range(8)))

    assert len(seen) == 8, "节流不该丢节点"
    assert peak <= 2, f"并发上限没生效：同时有 {peak} 个探测在飞"


async def test_throttling_still_runs_every_probe_one_by_one_in_a_real_sweep():
    """走 ``probe_all`` 的真实形状：一个探测替身逐节点返回结果。"""
    calls = []

    async def probe(proxy_url):
        calls.append(proxy_url)
        return proxy_url == _node(51)

    summary = await proxy_probe.probe_all(
        [_node(50), _node(51)], node_probe.throttled(probe, stagger_s=0.0), now=1000.0
    )

    assert set(calls) == {_node(50), _node(51)}
    assert summary["probed"] == 2 and summary["healthy"] == 2


# ---------------------------------------------------------------------------
# 启动接线：探测器 + 迁移定时任务
# ---------------------------------------------------------------------------


async def test_probe_scheduler_starts_the_first_sweep_without_waiting_for_the_interval(monkeypatch):
    """§3 裁定 4 的补偿条款：首轮探测从启动路径立刻开始，不等第一个探测周期。"""
    calls = []

    async def probe(proxy_url):
        calls.append(proxy_url)
        return True

    monkeypatch.setattr(node_probe, "probe_node", probe)
    monkeypatch.setattr(node_probe, "node_pool", lambda: [_node(61)])

    scheduler = await node_probe.start_probe_scheduler(interval_s=3600)
    try:
        assert scheduler is not None
        assert scheduler.evacuate is bucket.evacuate_node, (
            "§3 的迁出钩子没接上：节点转 unusable 时没人去迁账号"
        )
        await asyncio.sleep(0.05)
        for _ in range(40):  # 起步抖动最多 _PROBE_STAGGER_S，远小于 interval_s=3600
            if calls:
                break
            await asyncio.sleep(0.05)
        assert calls == [_node(61)], (
            "首轮探测没有立刻开跑（等了一个探测周期）：未探测节点 fail-open 读作 healthy，"
            "首轮越晚，脏节点被分配到账号的窗口越长"
        )
    finally:
        await node_probe.stop_probe_scheduler()


async def test_probe_scheduler_start_is_idempotent_and_stoppable(monkeypatch):
    async def probe(proxy_url):
        return True

    monkeypatch.setattr(node_probe, "probe_node", probe)
    monkeypatch.setattr(node_probe, "node_pool", lambda: [])

    first = await node_probe.start_probe_scheduler(interval_s=3600)
    second = await node_probe.start_probe_scheduler(interval_s=3600)
    assert first is second, "重复调用叠了第二个探测循环"

    await node_probe.stop_probe_scheduler()
    assert node_probe.probe_scheduler() is None


async def test_probe_scheduler_is_not_started_when_antiban_is_off(monkeypatch):
    monkeypatch.setattr(configs, "enable_antiban", False)

    assert await node_probe.start_probe_scheduler(interval_s=3600) is None
    assert node_probe.probe_scheduler() is None


def test_migration_job_uses_the_sweep_and_swallows_its_failures(monkeypatch):
    """定时任务的异常必须自己吞掉，否则调度器会把它摘掉。"""
    async def ok(*, now=None, probe=None):
        return {"migrated": 2, "candidates": 3, "reasons": {}}

    monkeypatch.setattr(bucket, "migrate_unhealthy_accounts", ok)
    assert asyncio.run(node_probe.migration_job()) == {
        "migrated": 2, "candidates": 3, "reasons": {}}

    async def boom(*, now=None, probe=None):
        raise RuntimeError("sweep failed")

    monkeypatch.setattr(bucket, "migrate_unhealthy_accounts", boom)
    assert asyncio.run(node_probe.migration_job()) == {}


def test_migration_job_is_registered_on_the_shared_scheduler(monkeypatch):
    """与 seed_expiry / antiban_heal 共用同一个 scheduler，不另起线程池。"""
    from api.chat2api import scheduler

    monkeypatch.setattr(configs, "enable_antiban", True)
    try:
        assert node_probe.register_migration_job(scheduler) == "antiban_migrate"
        job = scheduler.get_job("antiban_migrate")
        assert job is not None and job.func is node_probe.migration_job
        assert job.trigger.interval.total_seconds() == float(node_probe.migration_interval_s())
    finally:
        scheduler.remove_job("antiban_migrate")


def test_migration_job_registration_respects_the_antiban_switch(monkeypatch):
    from api.chat2api import scheduler

    monkeypatch.setattr(configs, "enable_antiban", False)
    assert node_probe.register_migration_job(scheduler) is None
    assert scheduler.get_job("antiban_migrate") is None


def test_migration_interval_is_floored_so_a_bad_config_cannot_busy_loop(monkeypatch):
    monkeypatch.setattr(configs, "NODE_MIGRATE_INTERVAL_S", 0, raising=False)
    assert node_probe.migration_interval_s() >= 15


async def test_the_startup_hook_wires_both_schedulers(monkeypatch):
    """启动路径本身：app_start 必须把探测调度器跑起来、把迁移任务挂上去。

    W3-D 的存在理由就是「不接线它们就是死代码」，所以这条断言打在真正被 uvicorn 调用的
    那个函数上，而不是打在两个可单独调用的注册函数上。app_start 会做的其它事情
    （初始化、孤儿回收、种子冻结、antiban 初始化）全部替换成替身：本用例只关心接线。
    """
    import api.chat2api as chat_api
    from apscheduler.schedulers.asyncio import AsyncIOScheduler
    from utils import seed_lifecycle, trials
    from gateway import user

    fresh = AsyncIOScheduler()
    purges = []
    monkeypatch.setattr(user, "purge_deleted_accounts", lambda: purges.append(True))
    async def _noop_async(*args, **kwargs):
        return None

    monkeypatch.setattr(chat_api, "scheduler", fresh)
    monkeypatch.setattr(chat_api, "initialize_from_env", lambda: None)
    monkeypatch.setattr(chat_api, "enable_session_sticky", False)
    monkeypatch.setattr(configs, "enable_antiban", True)
    monkeypatch.setattr(chat_api, "scheduled_refresh", False)
    monkeypatch.setattr(trials, "recover_orphan_reservations", lambda: None)
    monkeypatch.setattr(seed_lifecycle, "freeze_expired_seeds", lambda: None)
    monkeypatch.setattr(chat_api.antiban, "init", _noop_async)
    monkeypatch.setattr(node_probe, "probe_node", _noop_async)
    monkeypatch.setattr(node_probe, "node_pool", lambda: [])

    try:
        await chat_api.app_start()
        assert purges == [True]
        purge_job = fresh.get_job("account_deletion_purge")
        assert purge_job is not None
        purge_job.func()
        assert purges == [True, True]
        assert fresh.get_job("antiban_migrate") is not None, (
            "启动路径没有注册账号迁移定时任务（W2-D 的 migrate_unhealthy_accounts 成了死代码）"
        )
        scheduler = node_probe.probe_scheduler()
        assert scheduler is not None, (
            "启动路径没有启动节点探测调度器（W2-C 的 ProbeScheduler 成了死代码）"
        )
        assert scheduler.evacuate is bucket.evacuate_node
    finally:
        await node_probe.stop_probe_scheduler()
        fresh.shutdown(wait=False)


# ---------------------------------------------------------------------------
# 日志卫生（§7.2）：节点只以不可逆摘要出现
# ---------------------------------------------------------------------------


async def test_probe_logs_never_carry_the_endpoint_or_the_exit_identity(caplog):
    _SpyClient.responses = {"cp.cloudflare.com": _Resp(500)}
    node = _node(71)

    with caplog.at_level("DEBUG"):
        assert await node_probe.probe_node(node) is False

    blob = "\n".join(record.getMessage() for record in caplog.records)
    for secret in (node, _CREDENTIALS, "probeuser", "probesecret", f"{_HOST_PREFIX}.71"):
        assert secret not in blob, f"日志泄漏了节点原文/凭据：{secret!r}"
    assert node_probe.last_measurement(node)["status"] == 500, "探测结果本身没有被记录"
