from utils.antiban import state as protection_state
"""W4-B · 用户侧健康接口 ``GET /api/user/health``（规格先于实现）。

规格来源（断言全部由设计文档派生，不复述现有实现细节）：
  * ``docs/INTERFACE_DESIGN.md`` §6.1——响应契约：``seats[]`` 六字段、
    ``state`` 六态 + ``detail_code`` 有界枚举；响应不含账号标识 / 节点标识 /
    token / 代理信息 / 上游错误原文
  * ``docs/INTERFACE_DESIGN.md`` §1.2——12 个算法状态到可见状态的映射表
    （本文件逐条钉住 state / detail_code 的对应关系）
  * ``docs/INTERFACE_DESIGN.md`` §3.2——12 态收敛成 6 种卡片渲染
  * ``docs/IMPLEMENTATION_ROADMAP.md`` W4-B——沿用现有 seed 解析方式；
    波次 4 完成判据：「对 12 个算法状态返回正确的 state + detail_code」

三条判据：
  1. **映射正确**：12 个算法状态各自映射到文档规定的 ``(state, detail_code)``；
  2. **有界且匿名**：所有取值来自有界枚举；响应里不出现 token、账号标识、
     节点标识/URL、代理凭据、上游原文、邮箱、seed；
  3. **只读**：连续 GET 不改变任何算法状态（熔断态、冷却、桶、计数）。

隔离：不发网络请求，不写真实 ``data/``；账号与节点都用合成值，断言「它们不出现
在响应里」。席位状态用真实订单/用户行构造（DB 落临时目录）。
"""

import asyncio
import json
import time

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import utils.configs as configs
import utils.globals as globals
from gateway import health, user
from utils import store
from utils.antiban import bucket, circuit, concurrency, cooldown, guard

# §6.1 的 state 枚举（六态，卡片渲染态）与 detail_code 枚举（11 个非正常态）。
STATES = {"normal", "waiting", "maintenance", "needs_help", "holding", "ended"}
DETAIL_CODES = {
    "account_open", "half_open", "node_degraded", "migrating", "node_unavailable",
    "challenge", "account_dead", "busy", "holding", "released", "pending",
}

EMAIL = "w4b@example.test"
SEED = "seed-w4b-0001"
TOKEN = "eyJhbGciOiJIUzI1NitestonlyW4B000111"
BUCKET_ID = "bkt::w4b"
FAKE_PASSWORD = "w4b-secret-pass"
PROXY_URL = f"socks5h://w4b-user:{FAKE_PASSWORD}@203.0.113.44:1080"
LEAKY_DETAIL = f"sess-abc123 {EMAIL} {PROXY_URL} upstream-warning-text"
DAY = 86400


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, db):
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
    globals.antiban_bucket.clear()
    globals.antiban_bucket.setdefault("buckets", {})
    globals.antiban_bucket.setdefault("account_index", {})
    globals.antiban_bucket.setdefault("account_preferred", {})
    globals.antiban_bucket.setdefault("account_since", {})
    globals.antiban_dead_tokens.clear()
    import utils.proxy_probe as probe
    probe._nodes.clear()
    monkeypatch.setattr(configs, "enable_antiban", True, raising=False)
    yield


# ---------------------------------------------------------------------------
# 夹具：一个已登录的付费用户 + 一个绑定到桶里的账号
# ---------------------------------------------------------------------------

def _mount():
    api = FastAPI()
    api.add_api_route("/api/user/health", health.user_health, methods=["GET"])
    return api


def _client(*, signed_in=True, seed_cookie=True):
    client = TestClient(_mount())
    if signed_in:
        client.cookies.set(configs.user_session_cookie, user._issue_session(EMAIL))
    if seed_cookie:
        client.cookies.set("token", SEED)
    return client


def _make_bucket(bucket_id=BUCKET_ID, status="healthy"):
    globals.antiban_bucket["buckets"][bucket_id] = {
        "proxy_url": PROXY_URL, "proxy_name": "w4b-node", "group": "",
        "accounts": [TOKEN], "last_request_at": {}, "status": status,
        "degraded_until": 0, "degraded_at": None, "created_at": 0, "plan_type": "plus",
    }
    globals.antiban_bucket["account_index"][TOKEN] = bucket_id
    globals.antiban_bucket["account_preferred"][TOKEN] = bucket_id
    globals.antiban_bucket["account_since"][TOKEN] = 0


def _paid_user(plan="plus-shared-1m", *, starts=None, expires_at=None, bound=True):
    """已注册 + 已付款的用户；``bound`` 决定席位是否已经落到账号上。"""
    now = int(time.time())
    store.create_user_with_trial(
        EMAIL, password_hash="synthetic", seed=SEED, status="active",
        trial_tier="plus", trial_total=3,
    )
    store.create_order("ord_w4b", EMAIL, plan, "99", status="paid",
                       payment_provider="epay", payment_method="alipay", currency="CNY")
    start = now - 30 * DAY if starts is None else starts
    expiry = now + 30 * DAY if expires_at is None else expires_at
    with store._connect() as conn:
        conn.execute(
            "UPDATE orders SET created_at=?, expires_at=? WHERE order_id='ord_w4b'",
            (start, expiry),
        )
    store.upsert_user(SEED, plan_type="plus", current_account=TOKEN if bound else "",
                      status="active")
    store.upsert_account(TOKEN, plan_type="plus", status="healthy")
    return store.get_order("ord_w4b", strict=True)


def _add_paid_order(order_id, plan, *, starts, expires):
    """再落一张已支付订单（同一用户的历史窗口 / 叠加窗口）。"""
    store.create_order(order_id, EMAIL, plan, "99", status="paid",
                       payment_provider="epay", payment_method="alipay", currency="CNY")
    with store._connect() as conn:
        conn.execute(
            "UPDATE orders SET created_at=?, expires_at=? WHERE order_id=?",
            (starts, expires, order_id),
        )


def _seats(client):
    response = client.get("/api/user/health")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert isinstance(payload.get("seats"), list)
    return payload["seats"]


def _one(client):
    seats = _seats(client)
    assert len(seats) == 1, f"这份夹具只有一个席位，实得 {len(seats)}"
    return seats[0]


def _drive_open(token=TOKEN, times=3, detail="rate_limited", status=429):
    for _ in range(times):
        circuit.handle_response_error(token, None, status, detail)


def _expire_cooldown(token=TOKEN):
    cooldown._account_next_available[protection_state.key(token)] = time.time() - 1


# ---------------------------------------------------------------------------
# 契约与身份
# ---------------------------------------------------------------------------

def test_the_endpoint_requires_an_identity():
    response = _client(signed_in=False, seed_cookie=False).get("/api/user/health")
    assert response.status_code == 401


def test_the_seat_carries_the_six_documented_fields():
    _paid_user()
    _make_bucket()

    seat = _one(_client())
    for key in ("seat_id", "plan_name", "state", "detail_code",
                "retry_after_s", "hold_until", "expires_at"):
        assert key in seat, f"§6.1 要求席位含 {key}"
    assert isinstance(seat["seat_id"], str) and seat["seat_id"]
    assert seat["state"] in STATES
    assert seat["detail_code"] in DETAIL_CODES or seat["detail_code"] == ""
    assert isinstance(seat["retry_after_s"], int) and seat["retry_after_s"] >= 0
    assert isinstance(seat["hold_until"], int) and seat["hold_until"] >= 0
    assert isinstance(seat["expires_at"], int) and seat["expires_at"] > 0


def test_the_seed_cookie_is_not_the_only_way_in():
    """Dashboard 要在浏览器进过聊天之前就能轮询（那时还没有 seed cookie）。"""
    _paid_user()
    _make_bucket()

    seats = _seats(_client(seed_cookie=False))
    assert len(seats) == 1, "登录态足以解析出这个用户的席位"


def test_a_user_without_any_subscription_gets_an_empty_seat_list():
    store.create_user_with_trial(
        "nosub@example.test", password_hash="synthetic", seed="seed-w4b-nosub",
        status="active", trial_tier="plus", trial_total=3,
    )
    client = TestClient(_mount())
    client.cookies.set(configs.user_session_cookie, user._issue_session("nosub@example.test"))

    response = client.get("/api/user/health")
    assert response.status_code == 200
    assert response.json()["seats"] == []


def test_seats_follow_the_dashboard_card_order_one_to_one():
    """同档续费叠加：生效窗口 + 已结束窗口 + 更早的历史窗口各成一条。

    顺序必须与 Dashboard 卡片一致（生效在前、历史按订单倒序）——卡片与席位是靠
    ``plan_id`` 一对一配对的（Dashboard 的脚本按顺序取第一条未配对的），顺序错了
    会把「保留中」贴到另一个窗口的卡片上。

    席位活着时历史窗口没有保留期：保留期是**席位**在到期后的一段相位，一个已经
    被续费覆盖的窗口不再占用任何东西（`POOL §5.1`）。
    """
    now = int(time.time())
    _paid_user(expires_at=now + 30 * DAY, starts=now - 1 * DAY)          # 生效窗口
    _add_paid_order("ord_lapsed", "plus-shared-1m", starts=now - 33 * DAY, expires=now - 3 * DAY)
    _add_paid_order("ord_ancient", "plus-shared-1m", starts=now - 60 * DAY, expires=now - 30 * DAY)
    _make_bucket()

    seats = _seats(_client())
    assert [s["detail_code"] for s in seats] == ["", "released", "released"], (
        "生效窗口 / 刚结束的窗口 / 更早的窗口"
    )
    assert [s["hold_until"] for s in seats] == [0, 0, 0]
    assert len({s["seat_id"] for s in seats}) == 3, "每个窗口一个不可逆摘要，互不相同"


def test_only_the_most_recent_lapsed_window_is_in_retention():
    """席位真的到期了：刚结束的那一期进保留期，更早的那一期已经释放。"""
    now = int(time.time())
    _paid_user(expires_at=now - 2 * DAY, starts=now - 32 * DAY)          # 刚结束（30 天期）
    _add_paid_order("ord_ancient", "plus-shared-1m", starts=now - 60 * DAY, expires=now - 30 * DAY)
    _make_bucket()

    seats = _seats(_client())
    by_code = {s["detail_code"]: s for s in seats}
    assert set(by_code) == {"holding", "released"}, "历史窗口按订单倒序，两条各一种相位"
    assert by_code["holding"]["hold_until"] == now - 2 * DAY + 3 * DAY, "保留期只落在刚结束的那一期"
    assert by_code["released"]["hold_until"] == 0


# ---------------------------------------------------------------------------
# §1.2 的 12 个算法状态 → (state, detail_code)
# ---------------------------------------------------------------------------

def test_normal_seat():
    _paid_user()
    _make_bucket()

    seat = _one(_client())
    assert seat["state"] == "normal"
    assert seat["detail_code"] == "", "§6.1 的枚举只列了 11 个非正常态"


def test_account_open():
    _paid_user()
    _make_bucket()
    _drive_open()

    seat = _one(_client())
    assert (seat["state"], seat["detail_code"]) == ("waiting", "account_open")
    assert 0 < seat["retry_after_s"] <= circuit.current_backoff_seconds(2), (
        "OPEN 期间显示的是最早可重试时间（Retry-After 下界），不是保证恢复的时刻"
    )


def test_account_half_open_after_the_backoff_expires():
    """§1.2 #3：OPEN 到期 → 检测中。读数不得改动状态（结算仍由准入路径做）。"""
    _paid_user()
    _make_bucket()
    _drive_open()
    _expire_cooldown()

    seat = _one(_client())
    assert (seat["state"], seat["detail_code"]) == ("waiting", "half_open")


def test_seat_waiting_for_allocation():
    _paid_user(bound=False)
    _make_bucket()

    seat = _one(_client())
    assert (seat["state"], seat["detail_code"]) == ("waiting", "pending")


def test_inflight_requests_do_not_mark_account_busy(monkeypatch):
    _paid_user()
    _make_bucket()
    monkeypatch.setattr(configs, "account_max_concurrency", 1, raising=False)

    async def _fill():
        await concurrency._get_semaphore(TOKEN).acquire()

    asyncio.run(_fill())

    seat = _one(_client())
    assert (seat["state"], seat["detail_code"]) == ("normal", "")
    assert seat["retry_after_s"] == 0


def test_node_degraded():
    _paid_user()
    _make_bucket()
    bucket.degrade_bucket(BUCKET_ID, 600)

    seat = _one(_client())
    assert (seat["state"], seat["detail_code"]) == ("maintenance", "node_degraded")


def test_account_migrating_after_the_grace_window():
    """§1.2 #5：node degraded 持续超过宽限期 → 账号在迁移路径上。"""
    _paid_user()
    _make_bucket()
    bucket.degrade_bucket(BUCKET_ID, 600)
    globals.antiban_bucket["buckets"][BUCKET_ID]["degraded_at"] = int(time.time()) - 400

    seat = _one(_client())
    assert (seat["state"], seat["detail_code"]) == ("maintenance", "migrating")


def test_no_healthy_node_left():
    """§1.2 #6：当前节点被判 unusable（代理已从 routing 移除）。"""
    _paid_user()
    _make_bucket(status="dead")

    seat = _one(_client())
    assert (seat["state"], seat["detail_code"]) == ("maintenance", "node_unavailable")


def test_account_dead():
    _paid_user()
    _make_bucket()
    circuit.mark_dead(TOKEN, "account_deactivated")

    seat = _one(_client())
    assert (seat["state"], seat["detail_code"]) == ("maintenance", "account_dead")


def test_challenge_asks_for_a_human():
    _paid_user()
    _make_bucket()
    circuit.handle_response_error(TOKEN, None, 403, "turnstile required")

    seat = _one(_client())
    assert (seat["state"], seat["detail_code"]) == ("needs_help", "challenge")


def test_seat_holding_reports_the_retention_deadline_but_no_recovery_time():
    """§1.2 #9：保留中显示「数据保留至 X」——它不是恢复时刻，倒计时为零。"""
    now = int(time.time())
    _paid_user(expires_at=now - DAY, starts=now - 31 * DAY)

    seat = _one(_client())
    assert (seat["state"], seat["detail_code"]) == ("holding", "holding")
    assert seat["hold_until"] == now - DAY + 3 * DAY, "30 天套餐保留 3 天（§5.1）"
    assert seat["retry_after_s"] == 0


def test_seat_released_after_the_retention_window():
    now = int(time.time())
    _paid_user(expires_at=now - 30 * DAY, starts=now - 60 * DAY)

    seat = _one(_client())
    assert (seat["state"], seat["detail_code"]) == ("ended", "released")
    assert seat["hold_until"] == 0


# ---------------------------------------------------------------------------
# 匿名化与只读
# ---------------------------------------------------------------------------

def test_an_open_account_response_leaks_nothing():
    _paid_user()
    _make_bucket()
    _drive_open(detail=LEAKY_DETAIL)

    blob = json.dumps(_seats(_client()), ensure_ascii=False)
    for secret in (TOKEN, TOKEN[:12], EMAIL, SEED, FAKE_PASSWORD, PROXY_URL,
                   "203.0.113.44", "sess-abc123", "upstream-warning-text"):
        assert secret not in blob, f"响应里出现了 {secret!r}（§6.1 约束）"
    assert concurrency.anon_id(TOKEN) not in blob, "连账号摘要都不必出现在用户侧响应里"


def test_every_reported_value_is_a_bounded_enum():
    _paid_user()
    _make_bucket()
    _drive_open(detail=LEAKY_DETAIL)

    for seat in _seats(_client()):
        assert seat["state"] in STATES
        assert seat["detail_code"] in DETAIL_CODES or seat["detail_code"] == ""


def test_polling_does_not_perturb_the_algorithm():
    """读接口不得扰动号池：熔断态、冷却、桶、指标都必须逐字节不变。

    起点刻意选在「可结算」的那一刻（OPEN 且退避已过）：一个会顺手结算的实现会把它
    推成 HALF_OPEN，而那条边属于准入路径——每 30 秒一次的轮询替状态机做转移，
    等于在无人请求时凭空推进恢复流程。读数可以说「检测中」，状态机不许动。
    """
    _paid_user()
    _make_bucket()
    _drive_open()
    _expire_cooldown()
    client = _client()

    def _snapshot():
        return (
            circuit.snapshot_circuit_state(TOKEN),
            cooldown.get_next_available(TOKEN),
            json.dumps(globals.antiban_bucket, sort_keys=True, default=str),
            dict(circuit.get_circuit_stats()),
        )

    before = _snapshot()
    for _ in range(3):
        assert client.get("/api/user/health").status_code == 200
    assert _snapshot() == before
    assert circuit.circuit_state(TOKEN).value == "OPEN", "结算仍由准入路径做（§4.1）"


def test_the_endpoint_survives_with_antiban_disabled(monkeypatch):
    """D5：风控层关闭时接口退化为基本状态，不报错、不造假。"""
    monkeypatch.setattr(configs, "enable_antiban", False, raising=False)
    _paid_user()
    _make_bucket()

    seat = _one(_client())
    assert seat["state"] in STATES
    assert seat["detail_code"] in DETAIL_CODES or seat["detail_code"] == ""


def test_admin_binding_refreshes_user_health_and_removes_old_bucket_membership(monkeypatch):
    from gateway import admin_nodes
    from utils import proxy_probe, routing
    _paid_user()
    old_url = "http://127.0.0.1:19001"
    globals.routing_config = {
        "proxies": [{"name": "old", "proxy_url": old_url},
                    {"name": "new", "proxy_url": PROXY_URL}],
        "bindings": {}, "groups": [], "account_meta": {},
    }
    monkeypatch.setattr(proxy_probe, "node_state", lambda url: "degraded" if url == PROXY_URL else "healthy")
    admin_nodes._bind_token_to_url(TOKEN, old_url, "old")
    old_bucket = bucket.account_location(TOKEN)["current"]
    admin_nodes._bind_token_to_url(TOKEN, PROXY_URL, "new")
    seat = _one(_client())
    assert (seat["state"], seat["detail_code"]) == ("maintenance", "node_degraded")
    assert TOKEN not in globals.antiban_bucket["buckets"][old_bucket]["accounts"]
    assert routing.get_routing_config()["bindings"][TOKEN]["proxy_url"] == PROXY_URL


def test_authenticated_health_ignores_another_accounts_stale_seed_cookie():
    store.create_user_with_trial('current-health@example.test', password_hash='synthetic',
                                seed='current-health', status='active', trial_tier='plus', trial_total=0)
    client = _client()
    client.cookies.set(configs.user_session_cookie, user._issue_session('current-health@example.test'))
    assert client.get('/api/user/health').json()['seats'] == []
    from starlette.requests import Request
    request = Request({'type': 'http', 'headers': [(b'cookie',
        f'{configs.user_session_cookie}={user._issue_session("current-health@example.test")}; token={SEED}'.encode())]})
    assert health._resolve_seed(request) == 'current-health'
