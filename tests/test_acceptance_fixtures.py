"""验收夹具注入的规格与安全边界（``docs/BROWSER_ACCEPTANCE.md`` §1.5）。

两件必须成立的事，各自都能独立出错：

  1. **能注入**：D1/D2/D3 要测「算法状态变了，界面能不能看见」，而熔断态与节点三态
     只存在于服务进程内 —— 注入路径不存在，这三个场景就只能 BLOCKED。
  2. **不能误注入**：这是一条能凭空伪造熔断态的入口。生产环境必须永远够不到它，
     而且不能只靠一个可能写错的环境变量来保证。
"""

import json

import pytest

import utils.configs as configs
from utils import acceptance_fixtures as af
from utils.antiban import circuit, cooldown


def test_persistent_pool_fixture_can_sell_every_sku(db, monkeypatch):
    from scripts.acceptance_seed import seed_pool_accounts, seed_seats
    from utils import plans, seed_lifecycle

    monkeypatch.setattr(configs, "app_env", "development")
    monkeypatch.setattr(configs, "max_shared_seeds_per_account", 5)
    monkeypatch.setenv("ACCEPTANCE_USER_PASSWORD", "synthetic-test-password")
    seed_pool_accounts()
    seed_seats()
    from gateway.user import verify_password
    from utils import store
    assert verify_password("synthetic-test-password", store.get_user_auth("acc-holding@example.test")["password_hash"])
    seed_pool_accounts()
    seed_seats()
    for tier in plans.TIERS:
        for density in plans.DENSITIES:
            assert seed_lifecycle.capacity_check(tier, density)["ok"], (tier, density)


def test_direct_pool_seed_refuses_production_without_writing_accounts(db, monkeypatch):
    from scripts.acceptance_seed import seed_pool_accounts
    from utils import store

    monkeypatch.setattr(configs, "app_env", "production")
    assert store.list_accounts() == []
    with pytest.raises(SystemExit) as error:
        seed_pool_accounts()
    assert error.value.code == 2
    assert store.list_accounts() == []


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    cooldown._account_next_available.clear()
    cooldown._account_locks.clear()
    circuit._account_circuits.clear()
    circuit._account_backoff_level.clear()
    getattr(circuit, "reset_circuit_stats", lambda: None)()
    monkeypatch.setattr(configs, "enable_antiban", True)
    monkeypatch.delenv(af.ENV_SPEC, raising=False)
    yield


def _spec(tmp_path, entries):
    path = tmp_path / "fixtures.json"
    path.write_text(json.dumps({"fixtures": entries}), encoding="utf-8")
    return str(path)


# ------------------------------------------------------------------ 两道闸门

def test_production_can_never_inject_even_with_the_spec_configured(monkeypatch, tmp_path):
    """闸门 1：生产环境永远关着。

    只靠环境变量是不够的 —— 一次写错的变量名不该能在生产机上伪造出熔断态。
    """
    monkeypatch.setattr(configs, "app_env", "production")
    monkeypatch.setenv(af.ENV_SPEC, _spec(tmp_path, [{"kind": "circuit_open", "token": "t"}]))
    assert af.enabled() is False
    assert "production" in af.blocked_reason()


def test_a_non_production_environment_injects_nothing_unless_asked(monkeypatch):
    """闸门 2：非生产环境也不主动注入 —— 必须有人明确要求。"""
    monkeypatch.setattr(configs, "app_env", "development")
    assert af.spec_path() is None
    assert af.enabled() is False


def test_both_gates_open_together(monkeypatch, tmp_path):
    monkeypatch.setattr(configs, "app_env", "development")
    monkeypatch.setenv(af.ENV_SPEC, _spec(tmp_path, []))
    assert af.enabled() is True


# ------------------------------------------------------------------ 注入效果

async def test_circuit_open_fixture_actually_opens_the_account(monkeypatch, tmp_path):
    """F4：注入之后，算法自己读出来必须是 OPEN —— 不是夹具自己的结论。"""
    monkeypatch.setattr(configs, "app_env", "development")
    monkeypatch.setenv(af.ENV_SPEC, _spec(tmp_path, [
        {"kind": "circuit_open", "token": "fixture-tok", "times": configs.circuit_open_threshold},
    ]))

    applied = await af.apply_from_env()

    assert applied and applied[0]["state"] == "OPEN"
    assert circuit.circuit_state("fixture-tok") is circuit.CircuitState.OPEN


async def test_half_open_fixture_claims_the_single_probe(monkeypatch, tmp_path):
    """F5：OPEN 到期后进入 HALF_OPEN，并且那唯一一个探针已被占住。"""
    monkeypatch.setattr(configs, "app_env", "development")
    monkeypatch.setenv(af.ENV_SPEC, _spec(tmp_path, [
        {"kind": "circuit_halfopen", "token": "half-tok"},
    ]))

    applied = await af.apply_from_env()

    assert applied[0]["state"] == "HALF_OPEN"
    assert applied[0]["probe_claimed"] is True
    assert circuit.circuit_state("half-tok") is circuit.CircuitState.HALF_OPEN
    # 探针在飞：第二个请求必须被拒（§8 不变量 4）
    reason, _retry, claimed = circuit.admission_gate("half-tok")
    assert reason == "bucket_degraded" and claimed is None


async def test_node_degraded_fixture_moves_the_node_state_machine(monkeypatch, tmp_path):
    """F6：节点三态是探测器的结论，夹具要走真实的探测轮次把它推出来。"""
    from utils import proxy_probe

    proxy_probe._nodes.clear()
    monkeypatch.setattr(configs, "app_env", "development")
    url = "socks5h://fixture:fixture@203.0.113.240:1080"
    monkeypatch.setenv(af.ENV_SPEC, _spec(tmp_path, [
        {"kind": "node_degraded", "proxy_url": url, "times": configs.node_degrade_threshold},
    ]))

    applied = await af.apply_from_env()

    assert applied[0]["state"] == "degraded"
    assert proxy_probe.node_state(url) == "degraded"
    proxy_probe._nodes.clear()


async def test_an_unusable_node_fixture_reaches_the_third_state(monkeypatch, tmp_path):
    from utils import proxy_probe

    proxy_probe._nodes.clear()
    monkeypatch.setattr(configs, "app_env", "development")
    url = "socks5h://fixture:fixture@203.0.113.241:1080"
    monkeypatch.setenv(af.ENV_SPEC, _spec(tmp_path, [
        {"kind": "node_degraded", "proxy_url": url,
         "times": configs.node_degrade_threshold, "unusable": True},
    ]))

    applied = await af.apply_from_env()

    assert applied[0]["state"] == "unusable"
    proxy_probe._nodes.clear()


# ------------------------------------------------------------------ 故障纪律

async def test_a_broken_spec_does_not_stop_startup(monkeypatch, tmp_path):
    """规格文件坏了不能把服务拽起来 —— 与其它启动钩子同一纪律。"""
    monkeypatch.setattr(configs, "app_env", "development")
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    monkeypatch.setenv(af.ENV_SPEC, str(broken))

    assert await af.apply_from_env() == []


async def test_one_bad_entry_does_not_discard_the_others(monkeypatch, tmp_path):
    """一条夹具写错不该让同一批里其余夹具也失效。"""
    monkeypatch.setattr(configs, "app_env", "development")
    monkeypatch.setenv(af.ENV_SPEC, _spec(tmp_path, [
        {"kind": "no_such_kind", "token": "x"},
        {"kind": "circuit_open", "token": "survivor", "times": configs.circuit_open_threshold},
    ]))

    applied = await af.apply_from_env()

    assert len(applied) == 2
    assert applied[0].get("error")
    assert applied[1]["state"] == "OPEN"
    assert circuit.circuit_state("survivor") is circuit.CircuitState.OPEN


async def test_admission_attempt_fixture_uses_real_guard_denial(monkeypatch, tmp_path):
    from utils import globals
    from utils.antiban import guard
    monkeypatch.setattr(configs, "app_env", "development")
    monkeypatch.setattr(globals, "antiban_bucket", {})
    monkeypatch.setattr(globals, "routing_config", {"bindings": {}, "proxies": []})
    guard.reset_admission_stats()
    monkeypatch.setenv(af.ENV_SPEC, _spec(tmp_path, [
        {"kind": "circuit_open", "token": "fixture-guard"},
        {"kind": "admission_attempt", "token": "fixture-guard"},
    ]))
    applied = await af.apply_from_env()
    assert applied[-1]["state"] == "cooldown"
    assert guard.get_admission_stats()["cooldown"] == 1


async def test_probe_latency_fixture_delays_only_selected_tokens(monkeypatch):
    from gateway import admin_pool
    calls = []
    async def original(token, bypass_admission=True):
        calls.append(token)
        return "failed", "invalid"
    async def delay(seconds):
        calls.append(seconds)
    monkeypatch.setattr(admin_pool, "_probe_account", original)
    monkeypatch.setattr(af, "_latency_sleep", delay, raising=False)
    await af._apply_entry({"kind": "pool_probe_latency", "tokens": ["acc-slow"], "seconds": 2})
    assert await admin_pool._probe_account("acc-slow") == ("failed", "invalid")
    assert await admin_pool._probe_account("acc-other") == ("failed", "invalid")
    assert calls == [2, "acc-slow", "acc-other"]


def test_pending_fixture_can_create_a_new_order_without_resetting_paid_order(db, monkeypatch):
    from scripts import acceptance_seed
    from utils import store
    monkeypatch.setattr(configs, "app_env", "development")
    email = "acc-repeat@example.test"
    store.create_user_with_trial(email, password_hash="synthetic", seed="acc-repeat", status="active", trial_tier="plus", trial_total=3)
    monkeypatch.setenv("ACCEPTANCE_PENDING_EMAIL", email)
    monkeypatch.setenv("ACCEPTANCE_PENDING_ORDER_ID", "acc-repeat-one")
    assert acceptance_seed.main() == 0
    store.settle_order("acc-repeat-one")
    monkeypatch.setenv("ACCEPTANCE_PENDING_ORDER_ID", "acc-repeat-two")
    assert acceptance_seed.main() == 0
    assert store.get_order("acc-repeat-one")["status"] == "paid"
    assert store.get_order("acc-repeat-two")["status"] == "pending"


def test_failed_fixture_is_idempotent_and_does_not_reset_existing_order(db, monkeypatch):
    from scripts import acceptance_seed
    from utils import store
    monkeypatch.setattr(configs, "app_env", "development")
    email = "acc-failed@example.test"
    store.create_user_with_trial(email, password_hash="synthetic", seed="acc-failed", status="active", trial_tier="plus", trial_total=3)
    monkeypatch.setenv("ACCEPTANCE_PENDING_EMAIL", email)
    monkeypatch.setenv("ACCEPTANCE_FAILED_ORDER_ID", "acc-failed-one")
    assert acceptance_seed.main() == 0
    assert acceptance_seed.main() == 0
    assert store.get_order("acc-failed-one")["status"] == "failed"
    store.create_order("acc-already-paid", email, "plus-shared-1d", "2", status="paid")
    monkeypatch.setenv("ACCEPTANCE_FAILED_ORDER_ID", "acc-already-paid")
    assert acceptance_seed.main() == 0
    assert store.get_order("acc-already-paid")["status"] == "paid"
