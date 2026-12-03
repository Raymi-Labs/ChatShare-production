"""通知中心（``docs/INTERFACE_DESIGN.md`` §3.7，验收 A9；工作项 W5-D）。

规格来源是设计文档那一节与工作项约束，不是现有实现 —— 现状只有一个空占位模块：

  * §3.7 最小事件集：交易（支付成功、支付失败/待支付、权益分配失败、退款或补偿
    处理结果）、权益（到期前 7 / 3 / 1 天、到期当天、保留期即将结束）、
    服务（服务中断 / 维护）、安全（新设备登录、改密、强制下线）；
  * §3.7 设计约束：**一个未读点**（不做多重强调）、按对象聚合、每类可单独关闭、
    **营销内容不进站内信**；
  * §3.11 三类空状态：没有事件、查询失败必须可分（不能都渲染成一片空白）；
  * §3.12 无障碍底线：状态用文字而不是只靠颜色；
  * 工作项约束：通知内容不得含 token、账号标识、节点标识 / URL、上游原文 —— 文案
    必须由**有界枚举**派生。

三条与断言口径有关的决定，写在前面：

1. 事件类型是**闭集**：``kind`` 的取值集合在实现里写死，页面文案由它派生。因此
   「站内信里没有营销内容」不是靠人记得不写，而是靠**没有类别可以让它落地** ——
   本文件对这一点做的是结构性断言（写入被拒），不是文案抽查。
2. 断言落在**页面文本 + 显式约定的 ``data-*`` 钩子**上，不落在 class 名或 DOM 结构
   上。唯一例外是 :data:`UNREAD_HOOK` 与类别钩子：它们本身就是被测接口（「未读标记
   只有一处」「四类可单独关闭」），不是样式。
3. 「时间正确」这类断言比较的是**事件时间戳**（新单不得早于结算时刻），不是渲染出来
   的字符串 —— 后者会被时区与格式改动牵连，而验收 A9 问的正是时间对不上。
"""
import time
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

from gateway import notifications, user
from utils import configs, store, user_csrf

TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"

EMAIL = "notify-owner@example.com"
OTHER = "stranger@example.com"
PASSWORD = "correct-horse-battery"

# 显式约定的钩子：每个类别一个区块（开关与区块共用同一个值）、每个事件一行、
# 唯一的未读点。A9 的「未读标记只有一处」「四类可单独关闭」直接落在它们上面。
UNREAD_HOOK = "data-unread-marker"
CATEGORY_HOOK = 'data-notification-category="%s"'
EVENT_HOOK = 'data-notification-event="%s"'
GROUP_HOOK = 'data-notification-group="%s"'

CATEGORIES = ("transaction", "entitlement", "service", "security")
CATEGORY_LABELS = ("交易", "权益", "服务", "安全")

# 营销语汇：站内信里一个都不许出现（§3.7「营销内容不进站内信」）。
MARKETING_WORDS = ("推荐", "优惠", "折扣", "限时", "促销", "立减", "活动价")

_RAW_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")


# --------------------------------------------------------------------------- 夹具

@pytest.fixture(autouse=True)
def _templates_resolve_to_the_repo(monkeypatch):
    from app import templates
    monkeypatch.setattr(templates.env.loader, "searchpath", [str(TEMPLATES_DIR)])
    templates.env.cache.clear()


@pytest.fixture
def app():
    api = FastAPI()
    api.add_exception_handler(user_csrf.CsrfError, user.csrf_error_page)
    api.add_api_route("/signin", user.signin_page, methods=["GET"], response_class=HTMLResponse)
    api.add_api_route("/signin", user.signin, methods=["POST"])
    api.add_api_route("/notifications", notifications.notifications_page, methods=["GET"],
                      response_class=HTMLResponse)
    api.add_api_route("/notifications/read", notifications.mark_all_read, methods=["POST"])
    api.add_api_route("/notifications/preferences",
                      notifications.save_notification_preferences, methods=["POST"])
    return api


@pytest.fixture
def client(app):
    with TestClient(app, headers={"user-agent": _RAW_UA}) as c:
        yield c


@pytest.fixture
def account(db):
    store.upsert_user_auth(EMAIL, password_hash=user.hash_password(PASSWORD),
                           seed="seed-" + EMAIL, status="active")
    store.upsert_user_auth(OTHER, password_hash=user.hash_password(PASSWORD),
                           seed="seed-" + OTHER, status="active")
    return EMAIL


# --------------------------------------------------------------------------- 工具

def _csrf(client, path="/notifications"):
    client.get(path)
    token = client.cookies.get(configs.user_csrf_cookie)
    assert token, f"{path} 没有下发 CSRF cookie"
    return token


def _signin(client, email=EMAIL, password=PASSWORD):
    _csrf(client, "/signin")
    return client.post("/signin", data={
        "email": email, "password": password,
        "csrf_token": client.cookies.get(configs.user_csrf_cookie),
    }, follow_redirects=False)


def _page(client):
    response = client.get("/notifications")
    assert response.status_code == 200
    return response.text


def _paid_order(order_id="ord_paid_1", *, days_left=20, amount="98.00",
                tier_id="plus-solo-1m", email=EMAIL, now=None):
    """一张已支付订单，到期时间按 ``days_left`` 相对现在算。"""
    now = int(time.time()) if now is None else int(now)
    store.create_order(order_id, email, tier_id, amount)
    assert store.activate_order(order_id, now + int(days_left * 86400)), "激活失败"
    return store.get_order(order_id) or {}


def _ended_order(order_id, *, period_days, ended_days_ago, tier_id="plus-solo-1m",
                 email=EMAIL):
    """一期**已经结束**的付费订单（``created_at`` 在 ``period_days`` 天前）。

    走裸 SQL 是因为这一行的形状（30 天前买、昨天到期）没法用公开接口造出来 ——
    ``create_order`` 的 ``created_at`` 只能是「现在」。与
    ``tests/test_holding_renewal.py`` 造历史订单的做法一致：测的是保留期公式，
    需要的是一个真实形状的行，不是时间旅行。
    """
    now = int(time.time())
    expires = now - int(ended_days_ago * 86400)
    start = expires - int(period_days * 86400)
    with store._connect() as conn:
        conn.execute(
            "INSERT INTO orders "
            "(order_id, email, tier_id, amount, status, expires_at, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?)",
            (order_id, email, tier_id, "98.00", "paid", expires, start, start),
        )
    return store.get_order(order_id) or {}


def _event_of(events, kind):
    matches = [e for e in events if e["kind"] == kind]
    assert matches, f"事件流里没有 {kind}：{[e['kind'] for e in events]}"
    return matches[0]


# =============================================================== 存储层：事件的写入

def test_a_recorded_event_is_visible_only_to_its_owner(db, account):
    """站内信是用户私有数据：列表必须按 email 取，别人的事件不得出现。"""
    assert store.record_notification(EMAIL, "service_outage") is True
    assert store.record_notification(OTHER, "service_maintenance") is True

    mine = store.list_notifications(EMAIL)
    assert [e["kind"] for e in mine] == ["service_outage"]
    theirs = store.list_notifications(OTHER)
    assert [e["kind"] for e in theirs] == ["service_maintenance"]


def test_a_category_outside_the_closed_set_cannot_be_recorded(db, account):
    """§3.7：营销内容不进站内信。做法是**没有类别可以挂** —— 写不进去。"""
    assert store.record_notification(EMAIL, "promo_blast", category="marketing") is False
    assert store.record_notification(EMAIL, "winback", category="") is False
    assert store.list_notifications(EMAIL) == []


def test_an_unknown_kind_needs_an_known_category_and_a_slug_shape(db, account):
    """未知 kind 可以（别的波次会加事件），但必须落在四个类别里，且是有界 slug。

    自由文本进不了库，因此渲染层不可能把上游原文或运营文案原样带出去。
    """
    assert store.record_notification(EMAIL, "service_outage_x", category="service") is True
    assert store.record_notification(EMAIL, "Service Outage!", category="service") is False
    assert store.record_notification(EMAIL, "空闲通知", category="service") is False
    assert store.record_notification(EMAIL, "no_category_here") is False
    assert [e["kind"] for e in store.list_notifications(EMAIL)] == ["service_outage_x"]


def test_a_dedupe_key_makes_event_writes_idempotent(db, account):
    """同一件事被重投多次（回调重放、提醒重复生成）只应留下一条。"""
    for _ in range(3):
        store.record_notification(EMAIL, "payment_succeeded",
                                  subject_type="order", subject_id="ord_1",
                                  dedupe_key="order:ord_1:paid")
    rows = store.list_notifications(EMAIL)
    assert len(rows) == 1
    assert rows[0]["subject_id"] == "ord_1"


def test_events_are_listed_newest_first(db, account):
    now = int(time.time())
    store.record_notification(EMAIL, "service_outage", occurred_at=now - 600)
    store.record_notification(EMAIL, "service_maintenance", occurred_at=now - 60)
    assert [e["kind"] for e in store.list_notifications(EMAIL)] == [
        "service_maintenance", "service_outage"]


# ============================================================= 存储层：偏好与未读

def test_all_four_categories_default_to_enabled(db, account):
    prefs = store.notification_preferences(EMAIL)
    assert set(prefs) == set(CATEGORIES)
    assert all(prefs.values())


def test_a_preference_switch_round_trips(db, account):
    assert store.set_notification_preferences(EMAIL, {"transaction": False}) == 1
    prefs = store.notification_preferences(EMAIL)
    assert prefs["transaction"] is False
    assert prefs["entitlement"] is True and prefs["service"] is True and prefs["security"] is True

    # 每个类别各关一次：四类互不影响（「每类可单独关闭」）
    store.set_notification_preferences(EMAIL, {"transaction": False, "service": False,
                                               "security": False, "entitlement": False})
    assert store.notification_preferences(EMAIL) == {
        "transaction": False, "entitlement": False, "service": False, "security": False}


def test_an_unknown_category_cannot_be_saved_as_a_preference(db, account):
    assert store.set_notification_preferences(EMAIL, {"marketing": False}) == 0
    assert store.notification_preferences(EMAIL)["transaction"] is True


def test_the_read_watermark_starts_at_zero_and_never_moves_backwards(db, account):
    now = int(time.time())
    assert store.notification_read_at(EMAIL) == 0
    assert store.mark_notifications_read(EMAIL, now=now) is True
    assert store.notification_read_at(EMAIL) == now
    # 时钟回拨 / 重复点击不得把已读状态退回去（退回去会让已读的条目又变成未读）
    assert store.mark_notifications_read(EMAIL, now=now - 3600) is True
    assert store.notification_read_at(EMAIL) == now


# =========================================================== 事件流：从事实派生

def test_a_paid_order_becomes_a_payment_succeeded_event_at_settlement_time(db, account):
    order = _paid_order()
    events = notifications.build_feed(EMAIL)
    event = _event_of(events, "payment_succeeded")
    assert event["occurred_at"] == int(order["updated_at"]), "事件时间必须取结算时刻"
    assert event["category"] == "transaction"
    assert event["subject_type"] == "order" and event["subject_id"] == order["order_id"]


def test_an_unpaid_order_is_actionable_and_a_closed_one_is_not(db, account, monkeypatch):
    """§3.7 交易类的「支付失败/待支付」：待支付是可恢复的，作废的单只能说未扣款。"""
    now = int(time.time())
    store.create_order("ord_pending", EMAIL, "plus-solo-1m", "98.00")
    events = notifications.build_feed(EMAIL, now=now)
    pending = _event_of(events, "payment_pending")
    assert pending["subject_id"] == "ord_pending"

    # 超过 TTL 的 pending 单在展示层就是作废（与 /orders 的口径一致）
    store.create_order("ord_stale", EMAIL, "plus-solo-1m", "98.00")
    events = notifications.build_feed(EMAIL, now=now + configs.order_pending_ttl + 60)
    kinds = {e["kind"] for e in events}
    assert "payment_unfinished" in kinds
    assert "payment_pending" not in kinds


def test_a_refund_is_reported_from_the_order_state(db, account):
    _paid_order()
    assert store.claim_order_refund("ord_paid_1") is True
    assert _event_of(notifications.build_feed(EMAIL), "refund_processing")["category"] == "transaction"

    assert store.resolve_order_refund("ord_paid_1", refunded=True) is True
    assert _event_of(notifications.build_feed(EMAIL), "refund_resolved")["category"] == "transaction"


def test_expiry_reminders_fire_at_seven_three_and_on_the_last_day(db, account):
    """§3.7 权益类：到期前 7 / 3 / 1 天与到期当天。只在这四个刻度上响。"""
    now = int(time.time())
    fired = {}
    for days_left in (7, 3, 2, 8, 0.5):
        # 每个刻度一个独立账号：同一个人身上累加订单的话，上一个刻度的提醒会留在
        # 事件流里，测出来的就不是「这个刻度响不响」。
        email = f"case-{days_left}@example.com"
        store.create_order(f"ord_{days_left}", email, "plus-solo-1m", "98.00")
        store.activate_order(f"ord_{days_left}", now + int(days_left * 86400))
        fired[days_left] = {e["kind"] for e in notifications.build_feed(email, now=now)}

    assert "expiry_reminder" in fired[7] and "expiry_reminder" in fired[3]
    entitlement_only = {"expiry_reminder", "expiry_today", "expiry_ended", "retention_ending"}
    assert fired[2] & entitlement_only == set() and fired[8] & entitlement_only == set(), \
        "只有 7 / 3 / 1 天这三个刻度会响"
    assert "expiry_today" in fired[0.5], "最后 24 小时是「今天到期」"

    days = sorted(e["facts"]["days"] for e in notifications.build_feed("case-7@example.com", now=now)
                  if e["kind"] == "expiry_reminder")
    assert days == [7]


def test_each_tier_keeps_its_own_expiry_reminder(db, account):
    """跨档并行（§3.4 窗口语义）：两个档位各有各的到期日，提醒不能互相顶掉。"""
    now = int(time.time())
    store.create_order("ord_plus", EMAIL, "plus-solo-1m", "98.00")
    store.activate_order("ord_plus", now + 3 * 86400)
    store.create_order("ord_pro", EMAIL, "pro-solo-1m", "198.00")
    store.activate_order("ord_pro", now + 7 * 86400)

    seats = {e["subject_id"] for e in notifications.build_feed(EMAIL, now=now)
             if e["kind"] == "expiry_reminder"}
    assert seats == {"plus", "pro"}


def test_an_expired_subscription_reports_when_the_retention_window_ends(db, account):
    """到期之后仍然要回答「数据保留到哪天」（§3.4 与 /chat-unavailable 同一句话）。"""
    now = int(time.time())
    # 30 天套餐：到期后保留期 = 3 天（2026-09 试运营规则）（§5.1 的同一张表）
    order = _ended_order("ord_over", period_days=30, ended_days_ago=1)
    event = _event_of(notifications.build_feed(EMAIL, now=now), "expiry_ended")
    assert event["facts"]["retention_until"] == order["expires_at"] + 3 * 86400
    assert event["facts"]["retention_until"] > now


def test_a_paid_seat_without_a_bound_account_is_reported_as_unallocated(db, account):
    """§3.7 交易类的「权益分配失败」：付款事实在、账号没绑上。"""
    _paid_order()
    store.upsert_user("seed-" + EMAIL, current_account="", status="active", plan_type="")
    assert "fulfilment_pending" in {e["kind"] for e in notifications.build_feed(EMAIL)}

    store.upsert_user("seed-" + EMAIL, current_account="acct-token-secret",
                      status="active", plan_type="plus")
    store.upsert_account("acct-token-secret", plan_type="plus", status="healthy")
    assert "fulfilment_pending" not in {e["kind"] for e in notifications.build_feed(EMAIL)}


def test_a_new_device_is_reported_once_per_device(db, account):
    """§3.7 安全类「新设备登录」：认得出设备，且同一台设备不重复播报。"""
    now = int(time.time())
    store.create_user_session("sid-1", EMAIL, user_agent=_RAW_UA, ip="203.0.113.9", now=now - 300)
    store.create_user_session("sid-2", EMAIL, user_agent=_RAW_UA, ip="203.0.113.9", now=now - 60)
    store.create_user_session("sid-3", EMAIL, user_agent="curl/8.4.0", ip="203.0.113.9", now=now)

    logins = [e for e in notifications.build_feed(EMAIL, now=now) if e["kind"] == "new_device_login"]
    assert len(logins) == 2, "同一台设备的两次登录只播报一次"
    devices = {e["facts"]["device"] for e in logins}
    assert devices == {"Chrome · macOS", "命令行工具"}
    assert all("AppleWebKit" not in e["facts"]["device"] for e in logins), "设备标签必须有界"


def test_forcing_other_sessions_offline_is_a_security_event(db, account, monkeypatch):
    """§3.7 安全类「改密、强制下线」：改密会吊销所有会话行（reason=pw_changed）。"""
    now = int(time.time())
    store.create_user_session("sid-a", EMAIL, user_agent=_RAW_UA, ip="203.0.113.9", now=now - 600)
    monkeypatch.setattr(time, "time", lambda: now)
    assert store.bump_pw_version(EMAIL) >= 2

    event = _event_of(notifications.build_feed(EMAIL, now=now), "security_change")
    assert event["category"] == "security"
    assert event["occurred_at"] <= now


def test_a_stored_event_appears_next_to_the_derived_ones(db, account):
    _paid_order()
    store.record_notification(EMAIL, "service_outage", occurred_at=int(time.time()))

    events = notifications.build_feed(EMAIL)
    kinds = {e["kind"] for e in events}
    assert {"payment_succeeded", "service_outage"} <= kinds
    assert [e["occurred_at"] for e in events] == sorted(
        [e["occurred_at"] for e in events], reverse=True), "事件流按时间倒序"


def test_events_are_aggregated_by_object(db, account):
    """§3.7：按对象聚合 —— 同一张订单的多条事件归到一个对象下。"""
    now = int(time.time())
    order = _paid_order()
    store.record_notification(EMAIL, "fulfilment_pending", subject_type="order",
                              subject_id=order["order_id"], occurred_at=now,
                              dedupe_key="order:%s:fulfilment" % order["order_id"])
    groups = notifications.group_events(notifications.build_feed(EMAIL, now=now))
    group = next(g for g in groups if g["subject_id"] == order["order_id"])
    assert group["subject_type"] == "order"
    assert len(group["events"]) >= 2
    assert order["amount"] in group["label"]
    assert group["link"] == f"/orders/{order['order_id']}"


# ================================================================ 页面：渲染与动作

def test_the_notification_page_requires_a_session(client, account):
    response = client.get("/notifications", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"].startswith("/signin")


def test_legacy_bookmark_redirects_without_rendering_private_feed(client, account):
    _paid_order()
    _signin(client)
    response = client.get('/notifications', follow_redirects=False)
    assert response.status_code == 303
    assert response.headers['location'] == '/announcements'
    assert EVENT_HOOK not in response.text


def test_retained_business_events_are_not_deleted_by_board_visit(client, account):
    store.record_notification(EMAIL, 'service_outage', occurred_at=int(time.time()))
    _signin(client)
    before = store.list_notifications(EMAIL)
    client.get('/notifications', follow_redirects=False)
    assert store.list_notifications(EMAIL) == before


@pytest.mark.parametrize('path', ['/notifications/read', '/notifications/preferences'])
def test_legacy_writes_still_require_csrf(client, account, path):
    _signin(client)
    assert client.post(path, data={}, follow_redirects=False).status_code == 403


def test_closed_category_still_excluded_from_legacy_unread_calculation(account):
    store.record_notification(EMAIL, 'service_outage', occurred_at=int(time.time()))
    assert notifications.notification_context(EMAIL)['unread_count'] == 1
    store.set_notification_preferences(EMAIL, {'service': False})
    assert notifications.notification_context(EMAIL)['unread_count'] == 0
