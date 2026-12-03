"""订阅详情页（W5-B）：同档叠加 / 跨档并行的窗口结构。

规格来源只有设计文档，用例不从模板反推：

  * ``INTERFACE_DESIGN.md`` §3.3：订阅详情页 = 每个订阅的**窗口起止** + **叠加来源
    标注** + **续费 / 申请退款**入口；「同档续费是叠加（有效期顺延），跨档是并行
    （两个独立窗口）」——这正是本页存在的理由（wallet 的平铺列表讲不清）；
  * §1.2 状态 9 / 10：保留中 →「已到期，数据保留至 {YYYY-MM-DD}」，出口是续费
    （拿回原账号）；已释放 →「已结束」，出口是重新购买；
  * ``ALGORITHM_POOL.md`` 决策 8 / §5.1：续费从**原到期日**顺延、保留期
    ``min(floor(订阅天数 / 7), 15)``（30 天 → 3 天、7 天 → 1 天、1 天 → 0 天），
    保留期为 0 时**不存在保留态**（不变量 4）；
  * §3.11 空状态：从未购买 → 引导去超市；查询失败 → 明确告知是故障；
  * §2.2 设计系统：零外链依赖、无渐变、锐利直角、无字符图标；
  * §3.8：客服入口只用站内 ``/help``（mailto 与外链都是被否决的形态）；
  * ``BROWSER_ACCEPTANCE.md`` A6（窗口起止 / 两种标注 / 两个按钮 / 续费带出档位）
    与 D4（保留中态可见：窗口历史 + 保留期）。

窗口与保留期的判据来自订单服务窗口及每档正式 Seat 的保留来源；另一档仍有效不
抹去已到期档位的保留期。未曾交付席位的订单历史不能宣称席位仍占容量。
用例断言的是页面文本，不是模板结构。
"""
from datetime import datetime, timedelta, timezone
import re
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from gateway import saas
from gateway import subscriptions
from utils import plans, store

TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"

NOW = int(time.time())
DAY = 86400
_EMAIL = "buyer@example.com"
_SEED = "seed-subscriptions"
_PW = "pbkdf2_sha256$1$00$00"


# --------------------------------------------------------------------------- 夹具

def _build_client(monkeypatch, email=_EMAIL):
    """只挂被测路由的最小应用（与 test_payment_result_pages 同一套路）。

    用 ``app.templates`` 这个对象本身，所以线上那套 CSRF 注入 / 模板全局函数在
    这里同样成立 —— 断言的是线上会跑的那条渲染路径。登录态在 ``page_auth`` 这一
    层给：它是页面侧唯一的会话出口。
    """
    monkeypatch.setattr(subscriptions, "page_auth", lambda request: (email, None))
    monkeypatch.setattr(saas, "page_auth", lambda request: (email, None))
    api = FastAPI()
    api.add_api_route("/subscriptions", subscriptions.subscriptions_page, methods=["GET"],
                      response_class=HTMLResponse)
    # 入口与落点：钱包页上的「订阅明细」链接、续费要落到的结算页。
    api.add_api_route("/wallet", saas.wallet_page, methods=["GET"], response_class=HTMLResponse)
    return api


@pytest.fixture(autouse=True)
def _templates_resolve_to_the_repo(monkeypatch):
    """conftest 把 cwd 挪进临时目录，而 loader 用的是相对路径 ``templates``。"""
    from app import templates
    monkeypatch.setattr(templates.env.loader, "searchpath", [str(TEMPLATES_DIR)])
    templates.env.cache.clear()


@pytest.fixture
def client(db, monkeypatch):
    with TestClient(_build_client(monkeypatch)) as c:
        yield c


def _user(db, email=_EMAIL, seed=_SEED):
    db.upsert_user_auth(email, password_hash=_PW, seed=seed, status="active")


def _paid(db, order_id, plan, *, start, expires, email=_EMAIL):
    """一行已支付订单，窗口已物化 —— 与 ``store.settle_order`` 落库的形状一致。

    ``start`` / ``expires`` 是**服务期**的两个端点，不是下单时刻：提前续费的单在
    这里同样表现为「起算点 = 前一单到期日」。
    """
    detail = plans.plan_detail(plan)
    amount = str(detail["price"]) if detail else "0"
    db.create_order(order_id, email, plan, amount, status="pending")
    with db._WRITE_LOCK, db._connect() as conn:
        conn.execute(
            "UPDATE orders SET status='paid', expires_at=?, created_at=?, updated_at=? "
            "WHERE order_id=?",
            (int(expires), int(start), NOW, order_id),
        )
    return order_id


def _fmt(ts):
    return datetime.fromtimestamp(int(ts), timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")


def _delivered_paid(db, monkeypatch, order_id, plan, *, start):
    """Settle and deliver while the paid window is live, then inspect it later."""
    from utils import configs, entitlement_store
    from test_memory_fixture_support import prepared_memory_off

    with monkeypatch.context() as clock:
        clock.setattr(time, "time", lambda: start)
        clock.setattr(configs, "max_shared_seeds_per_account", 3)
        token = "synthetic-subscriptions-seat"
        db.upsert_account(token, plan_type="plus", status="healthy")
        prepared_memory_off(token, now=start)
        db.create_order(order_id, _EMAIL, plan, str(plans.plan_detail(plan)["price"]))
        assert db.settle_order(order_id, now=start)
        entitlement = entitlement_store.sync_user_entitlements(_EMAIL, now=start)["entitlements"][0]
        delivered = entitlement_store.activate_entitlement(_EMAIL, entitlement["entitlement_id"], now=start)
        assert delivered["status"] == "active" and delivered["account_id"]


def _body(client, url="/subscriptions"):
    return client.get(url, headers={"accept": "text/html"})


# ------------------------------------------------- A6 · 页面骨架与窗口起止

def test_the_page_renders_the_plan_and_orders_title(client, db):
    _user(db)
    _paid(db, "ord_plus", "plus-shared-1m", start=NOW - 10 * DAY, expires=NOW + 20 * DAY)

    page = _body(client)

    assert page.status_code == 200
    assert "套餐与订单" in page.text


def test_a_window_shows_plan_name_bounds_and_state(client, db):
    """A6-2：每条含套餐名、窗口起止（两个日期）、状态。"""
    _user(db)
    start = NOW - 10 * DAY
    expires = NOW + 20 * DAY
    _paid(db, "ord_plus", "plus-shared-1m", start=start, expires=expires)

    page = _body(client)

    assert "Plus" in page.text and "拼车" in page.text, "窗口必须带套餐名"
    assert _fmt(start) in page.text and _fmt(expires) in page.text, "窗口起止两个日期都要在"
    assert "生效中" in page.text, "窗口必须带状态"


def test_a_paid_window_is_named_after_its_own_sku(client, db):
    """窗口名取最后一期的套餐：续费换了时长/密度，认的是现在这一期。"""
    _user(db)
    base_expiry = NOW + 10 * DAY
    _paid(db, "ord_base", "plus-shared-1w", start=base_expiry - 7 * DAY, expires=base_expiry)
    _paid(db, "ord_renew", "pro-solo-1m", start=base_expiry, expires=base_expiry + 30 * DAY)

    page = _body(client)

    assert "Pro" in page.text and "独享" in page.text


# --------------------------------------------- A6-3 · 同档续费：叠加 + 来源标注

def test_a_stacked_renewal_names_its_days_and_the_original_expiry(client, db):
    """§3.3：叠加条目要写出「其中含续费叠加 N 天（原到期 YYYY-MM-DD）」。"""
    _user(db)
    base_expiry = NOW + 10 * DAY
    window_start = base_expiry - 30 * DAY          # 首期 30 天
    window_end = base_expiry + 30 * DAY            # 同档续费从原到期日顺延
    _paid(db, "ord_base", "plus-shared-1m", start=window_start, expires=base_expiry)
    _paid(db, "ord_renew", "plus-shared-1m", start=base_expiry, expires=window_end)

    page = _body(client)

    assert f"其中含续费叠加 30 天（原到期 {_fmt(base_expiry)}）" in page.text
    assert _fmt(window_start) in page.text and _fmt(window_end) in page.text, \
        "叠加后的窗口是**一个**连起来的窗口（起点是首期起点，终点是叠加后的到期日）"
    assert page.text.count('href="/checkout?plan=plus-shared-1m"') == 1, \
        "同档两期是一个窗口，不能裂成两个各自带续费入口的条目"


def test_a_stacked_window_names_the_order_that_added_the_days(client, db):
    """叠加来源标注：多出来的天数从哪张单来，要在页面上指得出来（售后要用）。"""
    _user(db)
    base_expiry = NOW + 10 * DAY
    _paid(db, "ord_base", "plus-shared-1m", start=base_expiry - 30 * DAY, expires=base_expiry)
    _paid(db, "ord_renew", "plus-shared-1m", start=base_expiry, expires=base_expiry + 30 * DAY)

    page = _body(client)

    assert "ord_renew" in page.text, "叠加来源要落到具体订单号"
    assert "叠加来源" in page.text


def test_three_stacked_periods_add_up_in_one_window(client, db):
    """三段同档连买：叠加天数按窗口总长算，不是只看最后一单。"""
    _user(db)
    first_expiry = NOW + 5 * DAY
    second_expiry = first_expiry + 30 * DAY
    third_expiry = second_expiry + 7 * DAY
    _paid(db, "ord_1", "plus-shared-1m", start=first_expiry - 30 * DAY, expires=first_expiry)
    _paid(db, "ord_2", "plus-shared-1m", start=first_expiry, expires=second_expiry)
    _paid(db, "ord_3", "plus-shared-1w", start=second_expiry, expires=third_expiry)

    page = _body(client)

    assert f"其中含续费叠加 37 天（原到期 {_fmt(first_expiry)}）" in page.text
    assert page.text.count('href="/checkout?plan=') == 1


# ------------------------------------------------ A6-4 · 跨档并行：独立窗口

def test_a_lone_window_is_labelled_independent(client, db):
    _user(db)
    _paid(db, "ord_plus", "plus-shared-1m", start=NOW - 10 * DAY, expires=NOW + 20 * DAY)

    page = _body(client)

    assert "独立窗口" in page.text
    assert "其中含续费叠加" not in page.text


def test_two_tiers_are_two_parallel_windows(client, db):
    """跨档并行：两个档位各自一个窗口，互不叠加（§3.3 页面规格的第二张卡）。"""
    _user(db)
    plus_start, plus_end = NOW - 10 * DAY, NOW + 20 * DAY
    pro_start, pro_end = NOW - 5 * DAY, NOW + 25 * DAY
    _paid(db, "ord_plus", "plus-shared-1m", start=plus_start, expires=plus_end)
    _paid(db, "ord_pro", "pro-solo-1m", start=pro_start, expires=pro_end)

    page = _body(client)

    for ts in (plus_start, plus_end, pro_start, pro_end):
        assert _fmt(ts) in page.text, "两个档位各自的窗口起止都要在页面上"
    assert page.text.count("独立窗口") >= 2, "两个档位是两个独立的窗口"
    assert "其中含续费叠加" not in page.text, "跨档不是叠加，不能写成叠加"
    assert 'href="/checkout?plan=plus-shared-1m"' in page.text
    assert 'href="/checkout?plan=pro-solo-1m"' in page.text


def test_the_same_tier_after_a_gap_opens_a_new_window(client, db):
    """断档后重新购买不是续费：旧窗口结束，新窗口从下单时刻起算（决策 8 的边界）。"""
    _user(db)
    old_start, old_end = NOW - 100 * DAY, NOW - 70 * DAY
    new_start, new_end = NOW - 10 * DAY, NOW + 20 * DAY
    _paid(db, "ord_old", "plus-shared-1m", start=old_start, expires=old_end)
    _paid(db, "ord_new", "plus-shared-1m", start=new_start, expires=new_end)

    page = _body(client)

    assert _fmt(old_start) in page.text and _fmt(old_end) in page.text
    assert _fmt(new_start) in page.text and _fmt(new_end) in page.text
    assert "已结束" in page.text and "生效中" in page.text, "旧窗口与当前窗口是两个状态"
    assert "其中含续费叠加" not in page.text, \
        "中间断开的同档订单不是续费叠加，不能把两段缝成一个窗口"


# ----------------------------------------------- A6-5/6 · 续费与退款政策

def test_every_window_carries_renewal_but_not_an_ordinary_refund_action(client, db):
    """普通购买不提供退款动作；续费仍要带出各自档位。"""
    _user(db)
    _paid(db, "ord_plus", "plus-shared-1m", start=NOW - 10 * DAY, expires=NOW + 20 * DAY)
    _paid(db, "ord_pro", "pro-solo-1w", start=NOW - 5 * DAY, expires=NOW + 2 * DAY)

    page = _body(client)

    assert "申请退款" not in page.text
    assert 'href="/checkout?plan=plus-shared-1m"' in page.text
    assert 'href="/checkout?plan=pro-solo-1w"' in page.text
    assert "续费" in page.text


def test_the_subscription_page_states_the_no_refund_policy_without_an_action(client, db):
    """异常订单由客服核实；普通购买不把退款伪装成自助动作。"""
    _user(db)
    _paid(db, "ord_plus", "plus-shared-1m", start=NOW - 10 * DAY, expires=NOW + 20 * DAY)

    page = _body(client)

    assert "普通购买不退款" in page.text
    assert "申请退款" not in page.text


def test_an_expired_window_offers_renewal_that_starts_a_new_window(client, db):
    """用户可称其为续费；已结束窗口仍从成功付款时重新起算。"""
    _user(db)
    expires = NOW - DAY
    _paid(db, "ord_plus", "plus-shared-1m", start=expires - 30 * DAY, expires=expires)

    page = _body(client)

    assert 'href="/checkout?plan=plus-shared-1m"' in page.text
    assert "续费" in page.text and "成功付款" in page.text and "起算" in page.text
    assert "申请退款" not in page.text


def test_a_legacy_order_keeps_its_window_and_a_way_to_renew(client, db):
    """老格式裸档位订单（landing 早期路径）不能从这张页面上消失。

    权益层按月卡口径认它（``entitlements._LEGACY_TIER_DAYS``），展示层若跳过它，
    用户会「有权益但页面上没有订阅」，连续费入口都没有。
    """
    _user(db)
    start = NOW - 10 * DAY
    expires = NOW + 20 * DAY
    _paid(db, "ord_legacy", "plus", start=start, expires=expires)

    page = _body(client)

    assert _fmt(start) in page.text and _fmt(expires) in page.text
    assert "旧版套餐" in page.text
    assert 'href="/checkout?plan=plus-shared-1m"' in page.text, "旧档位续费要落到该档的在售套餐"


# ---------------------- D4 / §1.2-9 / §5.1 · 保留中态与「数据保留至」

def test_an_expired_window_inside_retention_says_where_the_data_is_kept(client, db, monkeypatch):
    """D4：到期但仍在保留期 → 窗口历史可见 + 「数据保留至 {日期}」+ 续费入口。

    §5.1 的对照表：30 天订阅 → 保留 3 天。日期必须等于到期日 + 保留天数，
    保留天数与公式明显不符是 D4 的失败判据。
    """
    _user(db)
    expires = NOW - DAY
    start = expires - 30 * DAY
    _delivered_paid(db, monkeypatch, "ord_plus", "plus-shared-1m", start=start)

    page = _body(client)

    assert f"数据保留至 {_fmt(expires + 3 * DAY)}" in page.text
    assert "已到期" in page.text and "保留中" in page.text
    assert _fmt(start) in page.text and _fmt(expires) in page.text, "保留期内窗口历史仍要看得到"
    assert 'href="/checkout?plan=plus-shared-1m"' in page.text, "保留中的出口是续费"


def test_a_weekly_plan_retains_one_day(client, db, monkeypatch):
    """§5.1：7 天 → 1 天。保留期是订阅期的函数，不是常数。"""
    _user(db)
    expires = NOW - 3600
    _delivered_paid(db, monkeypatch, "ord_week", "plus-shared-1w", start=expires - 7 * DAY)

    page = _body(client)

    assert f"数据保留至 {_fmt(expires + DAY)}" in page.text


def test_a_one_day_plan_has_no_holding_state(client, db):
    """§5.1 表第一行 + 不变量 4：保留期 0 → 生效与已释放直接相连，没有保留态。"""
    _user(db)
    expires = NOW - 3600
    _paid(db, "ord_day", "plus-shared-1d", start=expires - DAY, expires=expires)

    page = _body(client)

    assert "已结束" in page.text
    assert "数据保留至" not in page.text


def test_an_expired_window_past_retention_is_ended(client, db):
    """30 天套餐保留 3 天；已经过去 5 天 → 席位已释放（§1.2 状态 10）。"""
    _user(db)
    expires = NOW - 5 * DAY
    _paid(db, "ord_plus", "plus-shared-1m", start=expires - 30 * DAY, expires=expires)

    page = _body(client)

    assert "已结束" in page.text
    assert "数据保留至" not in page.text


def test_the_retention_dates_come_from_the_seat_not_from_the_order(client, db):
    """只有订单历史、没有正式交付的 Plus Seat 时不能宣称保留占位。

    Pro 是否有效不决定 Plus 保留；这里的 Plus 从未交付，因此显示已结束。
    双档已交付席位的独立保留另由 TC007 的真实生命周期回归覆盖。
    """
    _user(db)
    expired = NOW - DAY
    _paid(db, "ord_plus", "plus-shared-1m", start=expired - 30 * DAY, expires=expired)
    _paid(db, "ord_pro", "pro-solo-1m", start=NOW - DAY, expires=NOW + 29 * DAY)

    page = _body(client)

    assert "生效中" in page.text and "已结束" in page.text
    assert "数据保留至" not in page.text


# ------------------------------------------------ §3.11 · 空状态与故障态

def test_a_user_without_orders_is_guided_to_the_store(client, db):
    _user(db)

    page = _body(client)

    assert page.status_code == 200
    assert "/store" in page.text, "从未购买 → 引导去超市"
    assert "套餐与订单" in page.text


def test_a_store_failure_is_reported_as_a_fault_not_as_an_empty_list(client, db, monkeypatch):
    """§3.11：查询失败要明确告知是故障，而不是渲染成「没有订阅」。"""
    _user(db)
    _paid(db, "ord_plus", "plus-shared-1m", start=NOW - 10 * DAY, expires=NOW + 20 * DAY)

    def _boom(*args, **kwargs):
        raise store.StoreError("orders unavailable")

    monkeypatch.setattr(store, "list_orders", _boom)

    page = _body(client)

    assert page.status_code == 503
    assert "暂时无法读取" in page.text
    assert "还没有订阅记录" not in page.text, "故障不能伪装成空态"
    assert "去超市选购" not in page.text, "故障态不该把人送去超市当没事发生"


# ------------------------------------------------ §2.2 · 设计系统硬约束

def test_the_page_keeps_the_design_system_constraints(client, db):
    """零外链 / 无渐变 / 无字符图标 / 锐利直角（每页必守）。"""
    _user(db)
    _paid(db, "ord_plus", "plus-shared-1m", start=NOW - 10 * DAY, expires=NOW + 20 * DAY)

    page = _body(client)
    body = page.text

    assert 'src="http' not in body and 'href="http' not in body, "关键路径零外链依赖"
    assert "gradient(" not in body, "渐变是禁用项"
    assert "mailto:" not in body
    assert "border-radius" in body, "主题已加载（这条断言防止样式被整体替换掉）"
    radii = re.findall(r"border-radius:\s*([^;!\n]+)", body)
    px_radii = [float(value.strip().removesuffix("px")) for value in radii
                if value.strip().endswith("px")]
    assert all(0 <= value <= 10 for value in px_radii), f"紧凑圆角：{set(radii)}"


def test_the_page_does_not_leak_the_seed(client, db):
    """页面不带任何凭据：这张页面上没有聊天入口，Seed 不该出现在 HTML 里。"""
    _user(db, seed="seed-should-not-leak")
    _paid(db, "ord_plus", "plus-shared-1m", start=NOW - 10 * DAY, expires=NOW + 20 * DAY)

    page = _body(client)

    assert "seed-should-not-leak" not in page.text


# ------------------------------------------------ 入口：钱包页可达

def test_the_wallet_links_into_the_subscription_detail_page(client, db):
    """wallet 的平铺列表讲不清窗口语义 —— 它至少要把人送到讲得清的那一页。"""
    _user(db)
    _paid(db, "ord_plus", "plus-shared-1m", start=NOW - 10 * DAY, expires=NOW + 20 * DAY)

    page = _body(client, "/wallet")

    assert page.status_code == 200
    assert 'href="/subscriptions"' in page.text


def test_the_empty_wallet_also_points_at_the_subscription_page(client, db):
    _user(db)

    page = _body(client, "/wallet")

    assert 'href="/subscriptions"' in page.text
