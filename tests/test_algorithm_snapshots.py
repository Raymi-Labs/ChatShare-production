"""W4-A · 算法状态只读快照（规格先于实现）。

规格来源（断言全部由设计文档派生，不复述现有实现细节）：
  * ``docs/INTERFACE_DESIGN.md`` §7「算法层需要暴露的接口」——五个快照函数的清单与字段
  * ``docs/INTERFACE_DESIGN.md`` §6.1 响应约束 / §5.8「读操作的匿名化」/ §4.4 三块看板
  * ``docs/IMPLEMENTATION_ROADMAP.md`` W4-A——只读：不改变算法状态、不引入新依赖
  * ``docs/ALGORITHM_ANTIBAN.md`` §6——指标键必须是有界枚举；Retry-After 来源
    ``winner ∈ {upstream, gradient}``

三条判据贯穿全文件，每条都对应一个可失败的断言：
  1. **形状**：每个快照都给出文档列出的字段，且键集合不随输入增长；
  2. **匿名**：token / 代理 URL / 代理凭据 / 上游原文一律不出现在快照里，
     账号与节点只以不可逆摘要出现（§5.8 / §7 的匿名化约束）；
  3. **只读**：连续调用不改变任何算法状态——冷却、熔断态、桶状态、指标计数、
     绑定关系都必须逐字节不变。一个会改变状态的「快照」会在无人察觉时扰动号池。

隔离：不发任何网络请求（探测器全是替身），不写真实 ``data/``（持久化落临时目录）。
"""

import asyncio
import json
import time

import pytest
from test_memory_fixture_support import prepared_memory_off

import utils.configs as configs
import utils.globals as globals
from utils import proxy_health as ph
from utils import seed_lifecycle, store
from utils.antiban import bucket, circuit, concurrency, cooldown, guard

# 合成凭据：断言「它不出现在快照里」，而不是断言真值。
FAKE_TOKEN = "eyJhbGciOiJIUzI1NitestonlyW4A135790"
FAKE_PASSWORD = "w4a-secret-pass"
PROXY_URL = f"socks5h://w4a-user:{FAKE_PASSWORD}@203.0.113.9:1080"
PROXY_HOST = "203.0.113.9"
LEAKY_DETAIL = f"sess-abc123 user@example.com {PROXY_URL} upstream-warning-text"

DAY = 86400


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, db):
    """进程内算法状态与全局登记的清空（每个测试一份干净起点）。"""
    cooldown._account_next_available.clear()
    cooldown._account_locks.clear()
    cooldown._cooldown_events.clear()
    cooldown._extend_reasons.clear()
    concurrency._account_semaphores.clear()
    concurrency._account_limits.clear()
    circuit._account_circuits.clear()
    circuit._account_backoff_level.clear()
    circuit._bucket_network_errors.clear()
    circuit.reset_circuit_stats()
    guard.reset_admission_stats()
    guard.reset_seat_denial_stats()
    globals.antiban_bucket.clear()
    globals.antiban_bucket.setdefault("buckets", {})
    globals.antiban_bucket.setdefault("account_index", {})
    globals.antiban_bucket.setdefault("account_preferred", {})
    globals.antiban_bucket.setdefault("account_since", {})
    globals.antiban_dead_tokens.clear()
    import utils.proxy_probe as probe
    probe._nodes.clear()
    # 号池是进程级全局：按测试隔离，否则「一个账号一条」会被别的测试留下的号串味。
    monkeypatch.setattr(globals, "token_list", [], raising=False)
    monkeypatch.setattr(configs, "enable_antiban", True, raising=False)
    yield


def _api(module, name):
    fn = getattr(module, name, None)
    if fn is None:
        pytest.fail(
            f"{module.__name__}.{name} 不存在。本文件是 W4-A 的目标规格——"
            f"实现落地前这条失败就是预期结果，失败信息即实现清单。"
        )
    return fn


def _dump(payload) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def _drive_open(token=FAKE_TOKEN, times=3, detail="rate_limited", status=429):
    for _ in range(times):
        circuit.handle_response_error(token, None, status, detail)
    return token


def _make_bucket(bucket_id="bkt::w4a", proxy_url=PROXY_URL, status="healthy"):
    entry = {
        "proxy_url": proxy_url,
        "proxy_name": "w4a-node",
        "group": "",
        "accounts": [],
        "last_request_at": {},
        "status": status,
        "degraded_until": 0,
        "degraded_at": None,
        "created_at": 0,
        "plan_type": None,
    }
    globals.antiban_bucket["buckets"][bucket_id] = entry
    return bucket_id


def _bind(token, bucket_id):
    globals.antiban_bucket["buckets"][bucket_id]["accounts"].append(token)
    globals.antiban_bucket["account_index"][token] = bucket_id
    globals.antiban_bucket["account_preferred"][token] = bucket_id
    globals.antiban_bucket["account_since"][token] = 0


# ---------------------------------------------------------------------------
# 账号熔断快照：state / backoff_level / next_available / last_error_kind
# ---------------------------------------------------------------------------

def test_circuit_snapshot_lists_every_account_with_the_documented_fields():
    token = _drive_open()

    rows = _api(circuit, "snapshot_all_circuit_states")()
    assert isinstance(rows, list) and len(rows) == 1, "每个已知账号一条"
    row = rows[0]
    for key in ("state", "backoff_level", "next_available", "last_error_kind"):
        assert key in row, f"§7 要求账号快照含 {key}"
    assert row["state"] == "OPEN"
    assert row["backoff_level"] >= 1, "429 命中一次推一级（§5.2）"
    assert row["next_available"] > time.time(), "OPEN 期间有未到期的退避下界"
    assert row["last_error_kind"] == "rate_limit"


def test_circuit_snapshot_is_anonymous():
    token = _drive_open()

    blob = _dump(_api(circuit, "snapshot_all_circuit_states")())
    assert token not in blob, "token 不得出现在快照里（§5.8）"
    assert token[:12] not in blob, "token 前缀同样不算脱敏（可关联）"
    assert concurrency.anon_id(token) in blob, "账号只以不可逆摘要出现"


def test_circuit_snapshot_is_read_only():
    token = _drive_open()
    # 第二个账号停在「可结算」的那一刻（OPEN 且退避已过）：一个会在读的时候顺手
    # 结算的实现会把它推进 HALF_OPEN——读接口替状态机做转移，等于在无人请求时
    # 凭空推进恢复流程。这正是本断言要钉住的那种实现。
    settling = _drive_open(token="eyJhbGciOiJNitestonlyW4Asettling")
    cooldown._account_next_available[settling] = time.time() - 1
    before = (
        circuit.snapshot_circuit_state(token),
        cooldown.get_next_available(token),
        circuit.circuit_state(settling).value,
        dict(circuit.get_circuit_stats()),
        len(circuit._account_circuits),
    )

    for _ in range(3):
        _api(circuit, "snapshot_all_circuit_states")()

    after = (
        circuit.snapshot_circuit_state(token),
        cooldown.get_next_available(token),
        circuit.circuit_state(settling).value,
        dict(circuit.get_circuit_stats()),
        len(circuit._account_circuits),
    )
    assert before == after, "快照不得改变熔断态 / 冷却 / 计数，也不得凭空建记录"
    assert after[2] == "OPEN", "退避已过也不得被快照推进：那条边属于准入路径（§4.1）"


def test_circuit_snapshot_of_a_healthy_account_reads_closed(monkeypatch):
    """从未熔断的账号也是 CLOSED，而不是「不在快照里」——面板要能数出分母。"""
    token = "eyJhbGciOiJNitestonlyW4Ahealthy"
    monkeypatch.setattr(globals, "token_list", [token], raising=False)
    _api(circuit, "snapshot_all_circuit_states")()  # 不因空登记处报错
    circuit.handle_response_success(token)

    rows = _api(circuit, "snapshot_all_circuit_states")()
    mine = [r for r in rows if r.get("anon_id") == concurrency.anon_id(token)]
    assert mine and mine[0]["state"] == "CLOSED"
    assert mine[0]["backoff_level"] == 0


# ---------------------------------------------------------------------------
# 桶快照
# ---------------------------------------------------------------------------

def test_bucket_snapshot_reports_state_and_occupancy_without_the_proxy_url():
    token = "eyJhbGciOiJNitestonlyW4Abucket"
    bucket_id = _make_bucket()
    _bind(token, bucket_id)
    bucket.degrade_bucket(bucket_id, 300)

    rows = _api(bucket, "snapshot_all_buckets")()
    assert isinstance(rows, list) and len(rows) == 1
    row = rows[0]
    for key in ("state", "account_count", "capacity"):
        assert key in row, f"桶快照缺字段 {key}"
    assert row["account_count"] == 1
    assert row["state"] == "degraded"

    blob = _dump(rows)
    assert FAKE_PASSWORD not in blob, "代理凭据不得进快照（§5.8）"
    assert PROXY_HOST not in blob, "代理入口不得进快照"
    assert "socks5h://" not in blob, "代理 URL 不得进快照"


def test_bucket_snapshot_is_read_only():
    bucket_id = _make_bucket()
    before = json.dumps(globals.antiban_bucket, sort_keys=True, default=str)

    for _ in range(3):
        _api(bucket, "snapshot_all_buckets")()

    after = json.dumps(globals.antiban_bucket, sort_keys=True, default=str)
    assert before == after, "快照不得改桶状态、不得落盘、不得建索引"


def test_bucket_snapshot_capacity_is_the_configured_bound(monkeypatch):
    monkeypatch.setattr(configs, "bucket_max_accounts_per_ip", 7, raising=False)
    _make_bucket()

    rows = _api(bucket, "snapshot_all_buckets")()
    assert rows[0]["capacity"] == 7


# ---------------------------------------------------------------------------
# 节点快照：node 摘要 / state / success_rate / latency_ema / account_count
# ---------------------------------------------------------------------------

async def _drive_probes(outcomes):
    """每种结果各走一轮探测（一轮 = 所有节点各探一次）。"""
    results = list(outcomes)

    async def _probe(_url):
        return results.pop(0)

    for _ in outcomes:
        await ph.probe_all([PROXY_URL], _probe)


def test_node_snapshot_exposes_success_rate_latency_and_account_count():
    ph.bind_account(PROXY_URL, concurrency.anon_id(FAKE_TOKEN))
    asyncio.run(_drive_probes([True, False]))

    row = _api(ph, "snapshot_all_nodes")()[0]
    for key in ("node_id", "state", "success_rate", "latency_ema", "account_count"):
        assert key in row, f"§7 要求节点快照含 {key}"
    assert row["account_count"] == 1
    assert row["state"] in ("healthy", "degraded", "unusable")
    assert row["success_rate"] == pytest.approx(0.5), "1 成功 / 1 失败 = 0.5"
    assert isinstance(row["latency_ema"], (int, float))


def test_node_snapshot_is_anonymous():
    asyncio.run(_drive_probes([True]))

    blob = _dump(_api(ph, "snapshot_all_nodes")())
    assert FAKE_PASSWORD not in blob and PROXY_HOST not in blob
    assert FAKE_TOKEN not in blob


def test_node_snapshot_without_any_probe_reports_no_success_rate():
    """没探过的节点不该被算成 100% 或 0%：那是两个都错的读数。"""
    ph.bind_account(PROXY_URL, concurrency.anon_id(FAKE_TOKEN))

    row = _api(ph, "snapshot_all_nodes")()[0]
    assert row["success_rate"] is None


def test_node_snapshot_is_read_only():
    asyncio.run(_drive_probes([True, False]))
    before = _dump(_api(ph, "snapshot_all_nodes")())

    for _ in range(3):
        _api(ph, "snapshot_all_nodes")()

    assert before == _dump(_api(ph, "snapshot_all_nodes")())


# ---------------------------------------------------------------------------
# 指标计数快照：拒绝原因 / 429 归因 / 探针结果 / Retry-After 来源
# ---------------------------------------------------------------------------

def _counters():
    import utils.antiban.metrics as metrics
    fn = getattr(metrics, "get_counters_snapshot", None)
    if fn is None:
        pytest.fail(
            "utils/antiban/metrics.py 的 get_counters_snapshot() 不存在。"
            "本文件是 W4-A 的目标规格——实现落地前这条失败即预期结果。"
        )
    return fn()


def test_counters_snapshot_has_the_four_documented_families():
    snap = _counters()
    for key in ("denials", "attribution_429", "probe_results", "retry_after_source"):
        assert key in snap, f"§7 要求指标快照含 {key}"


def test_denials_are_zero_filled_over_a_bounded_vocabulary():
    snap = _counters()["denials"]
    assert snap["attempts"] == 0 and snap["denied"] == 0
    assert set(snap["by_reason"]) == set(guard.BOUNDED_DENIAL_REASONS), (
        "键集合必须是常量：序列从 0 变 N 与从「不存在」变 N 是两种不同的东西"
    )
    assert set(snap["by_category"]) == set(guard.DENIAL_CATEGORIES)


def test_429_attribution_and_retry_after_source_are_counted():
    token = "eyJhbGciOiJNitestonlyW4Aattr"

    # 上游给了 Retry-After：来源记 upstream
    circuit.handle_response_error(token, None, 429, "rate_limited",
                                  headers={"Retry-After": "3600"})
    snap = _counters()
    assert snap["attribution_429"]["account"] == 1, "无节点信号时保守归 account（§5）"
    assert snap["retry_after_source"]["upstream"] == 1
    assert snap["retry_after_source"]["gradient"] == 0

    # 上游没给：退回梯度值，来源记 gradient
    circuit.handle_response_error(token, None, 429, "rate_limited")
    snap = _counters()
    assert snap["retry_after_source"]["gradient"] == 1
    assert snap["attribution_429"]["account"] == 2


def test_probe_results_are_counted_on_both_edges():
    token = "eyJhbGciOiJNitestonlyW4Aprobe"
    _drive_open(token)
    cooldown._account_next_available[token] = time.time() - 1
    assert circuit.maybe_open_halfopen(token).value == "HALF_OPEN"

    circuit.handle_response_success(token)          # 探针成功（dwell 未满，仍 HALF_OPEN）
    assert _counters()["probe_results"]["success"] == 1

    cooldown._account_next_available[token] = time.time() - 1
    circuit.handle_response_error(token, None, 429, "rate_limited")   # 探针失败 → 回 OPEN
    assert _counters()["probe_results"]["fail"] == 1


def test_counters_never_echo_upstream_text_or_credentials():
    token = "eyJhbGciOiJNitestonlyW4Aleak"
    circuit.handle_response_error(token, None, 401, LEAKY_DETAIL)

    blob = _dump(_counters())
    for secret in (FAKE_PASSWORD, PROXY_HOST, "user@example.com", "sess-abc123",
                   "upstream-warning-text", token):
        assert secret not in blob, f"快照回显了 {secret!r}"


def test_counters_are_read_only():
    token = _drive_open()
    before_raw = dict(circuit.get_circuit_stats())

    # generated_at 是这次读取的时刻，本来就会变；只比它之外的每一个字节。
    first = {k: v for k, v in _counters().items() if k != "generated_at"}
    second = {k: v for k, v in _counters().items() if k != "generated_at"}

    assert json.dumps(first, sort_keys=True, default=str) == json.dumps(
        second, sort_keys=True, default=str
    )
    assert dict(circuit.get_circuit_stats()) == before_raw


# ---------------------------------------------------------------------------
# 席位占用快照：active / holding / 容量
# ---------------------------------------------------------------------------

def _seed_user(seed, status, plan_type="plus", account=""):
    store.upsert_user(seed, plan_type=plan_type, current_account=account, status=status)


def test_seat_occupancy_counts_every_phase_and_the_capacity_bound(monkeypatch):
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 5, raising=False)
    _seed_user("seed-a", "active")
    _seed_user("seed-b", "trial")
    _seed_user("seed-c", "holding")
    _seed_user("seed-d", "frozen")
    store.upsert_account("acct-1", plan_type="plus", status="healthy")
    prepared_memory_off("acct-1")
    store.upsert_account("acct-2", plan_type="plus", status="unhealthy")

    snap = _api(seed_lifecycle, "snapshot_seat_occupancy")()
    seats = snap["seats"]
    assert seats["active"] == 1
    assert seats["trial"] == 1
    assert seats["holding"] == 1
    assert seats["frozen"] == 1
    assert seats["total"] == 4
    assert snap["occupied"] == 2, (
        "正式占用只含 active / holding；trial 仍在相位统计中但不消耗正式席位"
    )
    assert snap["accounts"]["healthy"] == 1
    assert snap["capacity"] == 5, "可售席位 = 健康账号数 × 每号共享上限"


def test_seat_occupancy_is_anonymous():
    _seed_user("seed-anon", "active", account="acct-secret")

    snap = _api(seed_lifecycle, "snapshot_seat_occupancy")()
    blob = _dump(snap)
    assert "seed-anon" not in blob and "acct-secret" not in blob


def test_seat_occupancy_is_read_only():
    _seed_user("seed-ro", "active")
    store.upsert_account("acct-ro", plan_type="plus", status="healthy")
    prepared_memory_off("acct-ro")
    before_users = store.list_users()
    before_accounts = [a for a in store.list_accounts()]

    fn = _api(seed_lifecycle, "snapshot_seat_occupancy")
    first, second = fn(), fn()

    assert json.dumps(first, sort_keys=True, default=str) == json.dumps(
        second, sort_keys=True, default=str
    )
    assert store.list_users() == before_users
    assert store.list_accounts() == before_accounts


def test_seat_occupancy_is_zero_on_an_empty_pool():
    snap = _api(seed_lifecycle, "snapshot_seat_occupancy")()
    assert snap["seats"]["total"] == 0
    assert snap["occupied"] == 0
