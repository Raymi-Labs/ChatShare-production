"""通知中心：``GET /notifications``（``INTERFACE_DESIGN.md`` §3.7，工作项 W5-D）。

站内信清单，只有登录用户能看到自己的那一份。四个类别（交易 / 权益 / 服务 / 安全）、
一个未读点、按对象聚合、每类可单独关闭、营销内容不进站内信。

**事件有两个来源，这是刻意的**：

  * **已存事件**（``utils.store`` 的 notifications 表）—— 由触发源在事发当时写入。
    写入口 ``store.record_notification()`` 已经就绪；服务中断、维护、强制下线这类
    「别处发生的事」等各自的波次接线（见文件末尾 TODO）。
  * **派生事件** —— 从既有真相源现场算出来：订单（支付成功 / 待支付 / 作废 / 退款 /
    分配未完成）、权益窗口（到期前 7 / 3 天、最后一天、到期后的保留期）、登录设备
    （新设备登录、改密导致的强制下线）。

  为什么派生而不是把订单里的事实抄进通知表：抄一份就是两个真相源，退款回滚、
  改密吊销会话都只改一侧，两边迟早说不一样的话。派生的事件永远不会漂移。
  代价是未读只能做成**水位**（``notification_state.read_at``）而不是逐条已读位 ——
  这恰好也是 §3.7「一个未读点」的语义。

**文案一律由有界枚举派生**：``_COPY`` 是一张封闭的 kind -> 文案表，事件参数只有金额、
天数、日期、设备标签这类页面上已经在显示的值，且每个值都先过一遍有界校验
（:func:`_safe_amount` / :func:`_safe_text` / :func:`_safe_ts`）。这张表里没有
token、账号标识、节点标识与上游原文的位置 —— 不是「记得别写」，是根本没有可插的
位置；未知 kind 退化成通用文案，**不回显任何原始字段**。

聚合的对象就是事件的 ``subject_type`` / ``subject_id``：订单、席位、账号、服务。
"""
from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from typing import Any, Dict, List, Optional, Sequence

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from app import app  # noqa: F401  (routes are attached with @app.get below)
import utils.account_security as account_security
import utils.configs as configs
import utils.entitlements as entitlements
import utils.plans as plans
import utils.seed_lifecycle as seed_lifecycle
import utils.store as store
from gateway.user import _verify_csrf, page_auth

# 一次最多列出多少条。列表是给人看的，不是导出：上限 + 派生事件本身的有限集合
# （订单数、会话数、席位档位数）共同保证渲染代价有界。
FEED_LIMIT = 60

CATEGORY_LABELS = {
    "transaction": "交易",
    "entitlement": "权益",
    "service": "服务",
    "security": "安全",
}
CATEGORY_ORDER = ("transaction", "entitlement", "service", "security")

# 有界文本的字符集：设备标签（「Chrome · macOS」「命令行工具」）、来源（IP 或
# 「本地网络」）用得上的都在这里。不在集内的一律退化成兜底文案。
_SAFE_TEXT_CHARS = set(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
    " .:-_·()/，、（）"
)
_CJK_RANGES = ((0x3400, 0x4DBF), (0x4E00, 0x9FFF), (0xF900, 0xFAFF))
_TEXT_MAX_LEN = 40
_AMOUNT_CHARS = set("0123456789.")
_AMOUNT_MAX_LEN = 12

# 续费导向的事件：席位组的入口指向超市，其余席位类事件指向 Dashboard。
_RENEW_KINDS = {"expiry_reminder", "expiry_today", "expiry_ended", "retention_ending"}


# ------------------------------------------------------------------------ 有界化

def _is_safe_char(ch: str) -> bool:
    if ch in _SAFE_TEXT_CHARS:
        return True
    return any(low <= ord(ch) <= high for low, high in _CJK_RANGES)


def _safe_text(value: Any, fallback: str) -> str:
    """短文本的白名单校验：字符集与长度都不合就退化成兜底文案。

    存在的理由：派生事件里的设备 / 来源由我们自己产生，但**已存事件**的 facts 是
    别的波次写进来的，会不会带脏东西不由本模块决定。过了这一关才允许进正文。

    中文必须在白名单里：设备标签（「命令行工具」）与「本地网络」本身就是中文，
    漏掉它们会把所有中文有界标签一律退化成兜底文案 —— 一个安静地把有用信息抹掉、
    页面上看起来却完全正常的 bug（测试里那句「有界设备标签应当出现」正是逮它的）。
    """
    text = str(value or "").strip()
    if not text or len(text) > _TEXT_MAX_LEN:
        return fallback
    if not all(_is_safe_char(ch) for ch in text):
        return fallback
    return text


def _safe_amount(value: Any) -> str:
    """金额只保留数字与小数点；不合规就不显示金额（而不是显示原文）。"""
    text = str(value or "").strip()
    if not text or len(text) > _AMOUNT_MAX_LEN:
        return ""
    if any(ch not in _AMOUNT_CHARS for ch in text):
        return ""
    return text


def _safe_ts(value: Any) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _safe_days(value: Any) -> int:
    try:
        return min(max(int(value), 0), 3650)
    except (TypeError, ValueError):
        return 0


def _date_text(ts: int) -> str:
    return time.strftime("%Y-%m-%d", time.localtime(ts)) if ts else "—"


# ------------------------------------------------------------------------ 文案表

def _payment_succeeded(facts: Dict[str, Any]) -> str:
    amount = _safe_amount(facts.get("amount"))
    return f"订单 {amount} 已到账，权益已开通。" if amount else "支付已确认，权益已开通。"


def _expiry_reminder(facts: Dict[str, Any]) -> str:
    days = _safe_days(facts.get("days"))
    date = _date_text(_safe_ts(facts.get("date")))
    return f"套餐还有 {days} 天到期（{date}）。到期后停止服务，数据按保留期保留。"


def _expiry_today(facts: Dict[str, Any]) -> str:
    date = _date_text(_safe_ts(facts.get("date")))
    return f"套餐今天到期（{date}）。保留期内续费可回到原来的账号。"


def _expiry_ended(facts: Dict[str, Any]) -> str:
    date = _date_text(_safe_ts(facts.get("date")))
    until = _date_text(_safe_ts(facts.get("retention_until")))
    return f"套餐已于 {date} 到期。数据保留至 {until} 日，续费即可继续使用。"


def _retention_ending(facts: Dict[str, Any]) -> str:
    until = _date_text(_safe_ts(facts.get("retention_until")))
    return f"数据保留期将于 {until} 结束，之后不再保留。"


def _new_device_login(facts: Dict[str, Any]) -> str:
    device = _safe_text(facts.get("device"), account_security.UNKNOWN_DEVICE)
    source = _safe_text(facts.get("source"), "未知")
    return (f"新设备登录：{device}（来源 {source}）。如果不是你本人，请到设置页把该设备"
            "下线并修改密码。")


# kind -> (标题, 正文构造函数)。键集与 ``store.NOTIFICATION_KINDS`` 一致；表里没有
# 的 kind 走通用文案，绝不把原始字段拼进正文。
_COPY: Dict[str, Dict[str, Any]] = {
    "entitlement_adjusted": {"title": "套餐权益已调整",
                             "body": lambda f: "管理员已完成套餐补时或账号调整，请查看当前套餐。"},
    "refund_offline_recorded": {"title": "退款已登记",
                               "body": lambda f: "管理员已核实并登记线下退款，具体到账情况请联系客服。"},
    "refund_failed": {"title": "退款未完成",
                      "body": lambda f: "退款渠道未确认成功，请联系客服核实。"},
    "refund_verification_pending": {"title": "退款待核实",
                                    "body": lambda f: "退款结果正在核实，请勿重复申请。"},
    "payment_succeeded": {"title": "支付成功", "body": _payment_succeeded},
    "payment_pending": {"title": "订单待支付",
                        "body": lambda _f: "订单尚未完成支付，可继续付款。"},
    "payment_unfinished": {"title": "支付未完成",
                           "body": lambda _f: "订单已关闭，未扣款。"},
    "refund_processing": {"title": "退款处理中",
                          "body": lambda _f: "退款申请已受理，渠道确认后完成。"},
    "refund_resolved": {"title": "退款已处理",
                        "body": lambda _f: "退款已按原路退回，到账时间以支付渠道为准。"},
    "fulfilment_pending": {"title": "权益分配未完成",
                           "body": lambda _f: "付款已确认，账号尚未分配好。"
                                              "可在 Dashboard 点「重试分配」。"},
    "expiry_reminder": {"title": "套餐即将到期", "body": _expiry_reminder},
    "expiry_today": {"title": "套餐今天到期", "body": _expiry_today},
    "expiry_ended": {"title": "套餐已到期", "body": _expiry_ended},
    "retention_ending": {"title": "数据保留期即将结束", "body": _retention_ending},
    "service_outage": {"title": "服务中断",
                       "body": lambda _f: "我们检测到一段服务异常，正在处理。"
                                          "受影响时段可能无法进入聊天。"},
    "service_maintenance": {"title": "维护通知",
                            "body": lambda _f: "计划内维护：期间可能短暂无法进入聊天。"},
    "new_device_login": {"title": "新设备登录", "body": _new_device_login},
    "security_change": {"title": "账号安全变更",
                        "body": lambda _f: "账号的登录凭据已变更，其它设备的登录已失效，"
                                           "需要重新登录。如果不是你操作的，请立即改密并"
                                           "联系客服。"},
}

_GENERIC_COPY = {"title": "系统通知", "body": lambda _f: "有一条新的账号通知。"}


def describe_event(event: Dict[str, Any]) -> Dict[str, Any]:
    """事件 -> 页面文案（标题 / 正文 / 时间）。未知 kind 退化成通用文案。"""
    spec = _COPY.get(event.get("kind") or "", _GENERIC_COPY)
    body = spec["body"]
    return {
        **event,
        "title": spec["title"],
        "body": body(event.get("facts") or {}),
        "time_text": account_security.date_text(event.get("occurred_at")),
    }


# ------------------------------------------------------------------------ 事件流

def _event(kind: str, subject_type: str, subject_id: str, occurred_at: int,
           facts: Optional[Dict[str, Any]] = None, key: str = "") -> Dict[str, Any]:
    category = store.NOTIFICATION_KINDS.get(kind)
    return {
        "key": key or f"{kind}:{subject_type}:{subject_id}:{int(occurred_at)}",
        "kind": kind,
        "category": category or "",
        "subject_type": subject_type,
        "subject_id": subject_id,
        "occurred_at": max(0, int(occurred_at)),
        "facts": facts or {},
        "source": "derived",
    }


def _stored_event(row: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "key": row.get("dedupe_key") or f"stored:{row.get('id')}",
        "kind": row.get("kind") or "",
        "category": row.get("category") or "",
        "subject_type": row.get("subject_type") or "",
        "subject_id": row.get("subject_id") or "",
        "occurred_at": _safe_ts(row.get("occurred_at")),
        "facts": row.get("facts") or {},
        "source": "stored",
    }


def _refund_event_keys(email: str, events: List[Dict[str, Any]]) -> None:
    """Give confirmed admin refunds their corresponding derived order key.

    Resolve the exact durable event and operation, never infer an order from
    shared entitlement, text or time. Only events already in this feed suppress
    a derived notice; older or legacy orders keep their existing projection.
    """
    candidates = {event['key']: event for event in events
                  if event['subject_type'] == 'entitlement'
                  and event['kind'] in ('refund_resolved', 'refund_offline_recorded')}
    if not candidates:
        return
    try:
        with closing(store._connect()) as conn:
            # Admin operations are initialized on first use; a legacy-only
            # database has no such events and needs no schema mutation here.
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' "
                                "AND name='admin_entitlement_operations'").fetchone():
                return
            placeholders = ','.join('?' for _ in candidates)
            rows = conn.execute('''SELECT op.order_id, ev.event_id,
                json_extract(op.payload, '$.entitlement_id'), json_extract(op.payload, '$.channel')
                FROM admin_entitlement_operations op
                JOIN admin_entitlement_events ev ON ev.event_id=json_extract(op.result, '$.event_id')
                JOIN orders o ON o.order_id=op.order_id
                WHERE o.email=? AND op.action='refund' AND op.status='confirmed'
                  AND ev.status='confirmed' AND ev.event_id IN (''' + placeholders + ')',
                (email, *candidates)).fetchall()
    except sqlite3.Error as exc:
        raise StoreError('Refund notification association unavailable') from exc
    for order_id, event_id, entitlement_id, channel in rows:
        event = candidates[event_id]
        expected_kind = 'refund_offline_recorded' if channel == 'offline' else 'refund_resolved'
        if event['subject_id'] == entitlement_id and event['kind'] == expected_kind:
            event['key'] = f'order:{order_id}:refund_resolved'


def _order_events(orders: Sequence[Dict[str, Any]], now: int) -> List[Dict[str, Any]]:
    """订单 -> 交易类事件。时间取**状态最后一次变动的时刻**（结算 / 作废 / 退款），
    不是下单时刻 —— 验收 A9 问的就是「支付成功的时间不早于提交支付的时间」。"""
    out: List[Dict[str, Any]] = []
    for order in orders:
        order_id = order.get("order_id") or ""
        if not order_id:
            continue
        status = (order.get("status") or "").lower()
        created = _safe_ts(order.get("created_at"))
        updated = _safe_ts(order.get("updated_at")) or created
        facts = {"amount": order.get("amount") or "", "order_id": order_id}
        if status == "paid":
            kind = "payment_succeeded"
        elif status == "pending":
            # 与 /orders 同一口径：过了 TTL 的待支付单在展示上就是作废。
            stale = now - created > int(configs.order_pending_ttl)
            kind = "payment_unfinished" if stale else "payment_pending"
        elif status in ("expired", "failed"):
            kind = "payment_unfinished"
        elif status == "refunding":
            kind = "refund_processing"
        elif status == "refunded":
            kind = "refund_resolved"
        else:
            continue
        out.append(_event(kind, "order", order_id, updated, facts,
                          key=f"order:{order_id}:{kind}"))
    return out


def _seat_is_unallocated(email: str) -> bool:
    """付款了但席位还没绑上账号（§3.7 交易类的「权益分配失败」）。

    判据是 ``gateway.saas`` 那个 ``serviceable`` 的**保守子集**：只认「压根没有绑定」
    这一种。账号健康与档位一致那部分不在两处各写一遍 —— 两份判据必然漂移，而这里
    漂移的方向只会是**少报**：绑上了但账号不健康的席位，Dashboard 已经显示「待分配」，
    通知中心不重复播报。宁可不报，也不谎报。
    """
    auth = store.get_user_auth(email) or {}
    seed = auth.get("seed") or ""
    if not seed:
        return False
    row = store.get_user(seed) or {}
    return not (row.get("current_account") or "")


def _seat_events(email: str, orders: Sequence[Dict[str, Any]], now: int) -> List[Dict[str, Any]]:
    """权益类事件：每个档位一条到期时间轴（跨档并行时各有各的）。

    ``days_left`` 用「向上取整」——与 Dashboard 上的「剩 N 天」同一口径，否则会出现
    页面上说「剩 1 天」而通知里说「还有 0 天」。只在前 7 天、前 3 天与最后一天响
    （§3.7 的四个刻度），不制造每日提醒。
    """
    out: List[Dict[str, Any]] = []
    by_tier: Dict[str, List[Dict[str, Any]]] = {}
    for order in orders:
        tier = order.get("tier") or ""
        if tier:
            by_tier.setdefault(tier, []).append(order)
    unallocated = _seat_is_unallocated(email)
    for tier, rows in by_tier.items():
        expires = max(_safe_ts(r.get("expires_at")) for r in rows)
        newest = max(_safe_ts(r.get("updated_at")) for r in rows)
        if expires <= now:
            continue
        secs_left = expires - now
        days_left = -(-secs_left // 86400)
        facts = {"days": days_left, "date": expires, "tier": tier}
        if days_left in (7, 3):
            out.append(_event("expiry_reminder", "seat", tier, expires - days_left * 86400,
                              facts, key=f"seat:{tier}:expiry:{days_left}"))
        elif days_left == 1:
            out.append(_event("expiry_today", "seat", tier, expires - 86400, facts,
                              key=f"seat:{tier}:expiry:today"))
        if unallocated:
            out.append(_event("fulfilment_pending", "seat", tier, newest or now, facts,
                              key=f"seat:{tier}:fulfilment"))
    return out


def _retention_events(email: str, orders: Sequence[Dict[str, Any]], now: int) -> List[Dict[str, Any]]:
    """到期之后的保留期（§3.7 权益类的「保留期」一侧）。

    保留期结束时刻**不问 orders 要**：那是席位生命周期的派生值，唯一来源是
    ``utils.seed_lifecycle.holding_until``（与号池占用、/chat-unavailable 的
    「数据保留至 {日期}」同一个判据）。展示与判定同源，才不会出现页面上说保留到 X 日、
    席位却已经放给别人。

    「保留期即将结束」的**触发时机**（提前几天提醒、是否提醒）在设计文档里没有定义，
    因此这里不发明一个阈值：只在保留期内给出「保留到哪天」这一条事实。生成端的
    接线见文件末尾 TODO。
    """
    auth = store.get_user_auth(email) or {}
    seed = auth.get("seed") or ""
    if not seed:
        return []
    until = seed_lifecycle.holding_until(seed, now)
    if until <= now:
        return []
    ended_at, tier = 0, ""
    for order in orders:
        if (order.get("status") or "") != "paid":
            continue
        expires = _safe_ts(order.get("expires_at"))
        if not expires or expires > now or expires < ended_at:
            continue
        parsed = plans.parse_plan_id(order.get("tier_id") or "")
        ended_at, tier = expires, (parsed[0] if parsed else "")
    if not ended_at:
        return []
    return [_event("expiry_ended", "seat", tier, ended_at,
                   {"date": ended_at, "retention_until": until, "tier": tier},
                   key=f"seat:{tier}:expiry:ended")]


def _security_events(email: str, current_sid: str = "") -> List[Dict[str, Any]]:
    """安全类事件：新设备登录（每台设备只播报一次）与强制下线。

    「新设备」的判据是**这台设备第一次被我们看见的时刻**，取该设备最早的那条会话行；
    同一台设备登录二十次仍然只播报一次 —— 每次都播报的话，真正的异常会淹在噪音里。
    会话行只读展示层同一套有界标签（``utils.account_security``），UA 原文与 IP 原文
    不出这一层。

    **当前这台设备不算「新设备」**：用户正拿着它看这一页，答案显然易见，而每条登录
    都播报一次会让未读点永远清不干净（§3.7 的未读点因此失去意义）。有意义的告警是
    「另一台设备进来了」——那正是本条规则留下的部分。

    强制下线的判据是会话行上的 ``revoked_reason='pw_changed'``：那是
    ``store.bump_pw_version`` 批量吊销留下的标记（改密 / 重置 / 封禁共用同一条路径）。
    一次批量吊销共用一个时间戳，因此按时间戳去重，一次动作只播报一次。
    """
    out: List[Dict[str, Any]] = []
    first_seen: Dict[tuple, Dict[str, Any]] = {}
    forced: Dict[int, bool] = {}
    for row in store.list_user_sessions(email, limit=account_security.SESSION_LIST_LIMIT):
        if current_sid and (row.get("sid") or "") == current_sid:
            continue
        device = account_security.describe_device(row.get("user_agent") or "")
        source = account_security.describe_source(row.get("ip") or "")
        created = _safe_ts(row.get("created_at"))
        if created:
            key = (device, source)
            seen = first_seen.get(key)
            if seen is None or created < seen["occurred_at"]:
                first_seen[key] = {"device": device, "source": source, "occurred_at": created}
        revoked_at = _safe_ts(row.get("revoked_at"))
        if revoked_at and (row.get("revoked_reason") or "") == "pw_changed":
            forced[revoked_at] = True
    for (device, source), facts in first_seen.items():
        out.append(_event("new_device_login", "account", "", facts["occurred_at"],
                          {"device": device, "source": source},
                          key=f"device:{device}:{source}:{facts['occurred_at']}"))
    for revoked_at in forced:
        out.append(_event("security_change", "account", "", revoked_at, {},
                          key=f"security:pw_changed:{revoked_at}"))
    return out


def build_feed(email: str, *, now: Optional[int] = None, limit: int = FEED_LIMIT,
               current_sid: str = "") -> List[Dict[str, Any]]:
    """该账号的完整事件流（已存 + 派生），最新的在前。

    ``current_sid`` 是发起这次请求的那张会话 —— 它不参与「新设备登录」（见
    :func:`_security_events`）。

    读失败抛 :class:`StoreError`：「没有通知」与「读不到通知」在页面上是两句话
    （§3.11 的查询失败空状态）。同 key 的事件只留一条，**已存的优先** —— 触发源
    显式写下的那一条比派生出来的更权威。
    """
    if not email:
        return []
    now = int(time.time()) if now is None else int(now)
    events: List[Dict[str, Any]] = []

    events.extend(_stored_event(row)
                  for row in store.list_notifications(email, limit=max(1, int(limit)), strict=True))
    _refund_event_keys(email, events)
    orders = store.list_orders(email=email, strict=True)
    events.extend(_order_events(orders, now))
    events.extend(_seat_events(email, _active_seat_orders(orders, now), now))
    events.extend(_retention_events(email, orders, now))
    events.extend(_security_events(email, current_sid))

    merged: Dict[str, Dict[str, Any]] = {}
    for event in events:
        merged.setdefault(event["key"], event)
    feed = sorted(merged.values(), key=lambda e: (e["occurred_at"], e["key"]), reverse=True)
    return feed[:max(1, int(limit))]


def _active_seat_orders(orders: Sequence[Dict[str, Any]], now: int) -> List[Dict[str, Any]]:
    """未过期的已支付订单，附上解析出来的档位（``_tier`` / ``_expires``）。

    解析走 ``utils.entitlements._order_window``：老路径写过的裸档位（plus / pro）也在
    它的兜底里，与权益层同一口径 —— 展示层自己再写一遍解析，就会重演
    「权益层认、页面不认」那类不一致。
    """
    out = []
    for order in orders:
        if (order.get("status") or "") != "paid":
            continue
        window = entitlements._order_window(order)
        if not window:
            continue
        tier, _start, expires = window
        if expires <= now:
            continue
        out.append({**order, "tier": tier, "expires_at": expires})
    return out


# ------------------------------------------------------------------------ 聚合

def _group_label(group: Dict[str, Any]) -> None:
    """按对象给组一个标题与入口（就地改写）。

    入口全部是站内相对路径：服务组暂时没有可指向的页面（状态页属于别的工作项），
    给一个死链比不给更糟，因此留空。
    """
    subject_type = group["subject_type"]
    newest = group["events"][0] if group["events"] else {}
    if subject_type == "order":
        amount = _safe_amount((newest.get("facts") or {}).get("amount"))
        when = _date_text(_safe_ts(newest.get("occurred_at")))
        group["label"] = f"订单 · {amount} · {when}" if amount else f"订单 · {when}"
        group["link"] = f"/orders/{group['subject_id']}" if group["subject_id"] else ""
        group["link_text"] = "查看订单"
    elif subject_type == "entitlement":
        group["label"] = "套餐权益"
        group["link"] = "/dashboard"
        group["link_text"] = "查看套餐"
    elif subject_type == "seat":
        tier = plans.TIER_LABEL.get(group["subject_id"], group["subject_id"])
        group["label"] = f"席位 · {tier}" if tier else "席位"
        renew = any(e.get("kind") in _RENEW_KINDS for e in group["events"])
        group["link"] = "/store" if renew else "/dashboard"
        group["link_text"] = "去续费" if renew else "查看套餐"
    elif subject_type == "account":
        group["label"] = "账号安全"
        group["link"] = "/settings"
        group["link_text"] = "账号设置"
    elif subject_type == "service":
        group["label"] = "服务"
        group["link"] = ""
        group["link_text"] = ""
    else:
        group["label"] = "其他"
        group["link"] = ""
        group["link_text"] = ""


def group_events(events: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """§3.7「按对象聚合」：同一张订单 / 同一个席位 / 同一类账号事件各成一组。

    组的顺序 = 该对象最近一条事件的时间顺序（输入已经是倒序），因此最新的对象在最前。
    """
    groups: Dict[tuple, Dict[str, Any]] = {}
    for event in events:
        key = (event.get("subject_type") or "", event.get("subject_id") or "")
        group = groups.get(key)
        if group is None:
            group = {
                "key": f"{key[0]}:{key[1]}",
                "subject_type": key[0],
                "subject_id": key[1],
                "label": "",
                "link": "",
                "events": [],
            }
            groups[key] = group
        group["events"].append(describe_event(event))
    out = list(groups.values())
    for group in out:
        _group_label(group)
    return out


def notification_context(email: str, *, now: Optional[int] = None, limit: int = FEED_LIMIT,
                         current_sid: str = "") -> Dict[str, Any]:
    """页面上下文：四个类别区块（含各自的开关）、组、未读计数。

    未读计数**不含已关闭类别**的事件：关掉一类等于「这类我不看了」，它就不该再把
    未读点顶起来。已关闭类别的事件仍然渲染（标注已关闭），历史不因为关开关而消失。
    """
    now = int(time.time()) if now is None else int(now)
    events = build_feed(email, now=now, limit=limit, current_sid=current_sid)
    prefs = store.notification_preferences(email, strict=True)
    read_at = store.notification_read_at(email, strict=True)

    sections = []
    unread = 0
    for category in CATEGORY_ORDER:
        rows = [e for e in events if e.get("category") == category]
        enabled = bool(prefs.get(category, True))
        if enabled:
            unread += sum(1 for e in rows if e["occurred_at"] > read_at)
        sections.append({
            "key": category,
            "label": CATEGORY_LABELS[category],
            "enabled": enabled,
            "count": len(rows),
            "groups": group_events(rows),
        })
    return {
        "sections": sections,
        "unread_count": unread,
        "has_events": bool(events),
        "read_at": read_at,
    }


# ------------------------------------------------------------------------- 路由

@app.get("/notifications", response_class=HTMLResponse)
async def notifications_page(request: Request, saved: str = "", read: str = ""):
    """Legacy bookmarks now lead to the announcement board."""
    email, redirect = page_auth(request)
    if redirect:
        return redirect
    return RedirectResponse('/announcements', status_code=303)


@app.post("/notifications/read")
async def mark_all_read(request: Request):
    """全部标为已读：把水位推到现在（§3.7 的「一个未读点」只有一个开关）。"""
    email, redirect = page_auth(request)
    if redirect:
        return redirect
    form = await request.form()
    _verify_csrf(request, form.get("csrf_token") or "")
    if not store.mark_notifications_read(email):
        raise HTTPException(503, "已读状态保存失败，请稍后重试")
    return RedirectResponse(url="/notifications?read=1", status_code=303)


@app.post("/notifications/preferences")
async def save_notification_preferences(request: Request):
    """类别开关。复选框在表单里 = 开，不在 = 关（四类一次提交，各自独立）。"""
    email, redirect = page_auth(request)
    if redirect:
        return redirect
    form = await request.form()
    _verify_csrf(request, form.get("csrf_token") or "")
    prefs = {category: form.get(category) is not None
             for category in store.NOTIFICATION_CATEGORIES}
    if not store.set_notification_preferences(email, prefs):
        raise HTTPException(503, "通知偏好保存失败，请稍后重试")
    return RedirectResponse(url="/notifications?saved=1", status_code=303)


# --------------------------------------------------------------------------- TODO
# 生成端（别的波次的文件，本工作项不得改动）：
#
#   1. 支付成功 / 待支付 / 作废 / 退款结果、权益分配失败 —— 现在由订单状态**派生**，
#      不需要写入；若将来要改成事件推送，写 ``store.record_notification(email, kind,
#      subject_type="order", subject_id=order_id, dedupe_key=f"order:{order_id}:{kind}")``
#      即可，派生侧同 key 会自动让位（build_feed 已存的优先）。
#   2. 服务中断 / 维护通知 —— 没有可读取的真相源（健康度状态由别的工作项持有），
#      等状态页那一侧落地后在**故障发生处**写一条 ``service_outage``。
#   3. 「保留期即将结束」的提前提醒 —— 设计文档只定义了事件，没有定义提前几天、
#      是否提醒。在阈值定下来之前不发明一个：现在只在保留期内给出「保留到哪天」。
#   4. 到期提醒的**外发**（邮件）—— 本工作项只做站内信（§3.7 的范围）。
