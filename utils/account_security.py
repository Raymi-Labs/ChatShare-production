"""用户侧账号安全：会话的设备与来源描述、注销保留期、会话列表的视图模型。

这里是**纯函数 + 数据整形**：不碰数据库（会话行的读写留在 :mod:`utils.store`），
不碰 FastAPI（cookie 与路由留在 :mod:`gateway.user`）。分开的理由很实际 ——
「一台设备该怎么称呼」这类展示规则会随真实 UA 样本迭代，而每一次迭代都不该需要
数据迁移或回填脚本；反过来，会话行的读写是安全边界，不该混着展示逻辑。

两件事在这里定死：

* **设备标签**取自 UA，判不出就如实说「未知设备」，不猜一个看起来专业的假标签 ——
  会话列表的用途是让用户认出「这台不是我」，一个编造出来的标签比没有标签更坏。
* **注销保留期**与席位保留期同源（``docs/ALGORITHM_POOL.md`` §5.1 的公式与 15 天
  上限），差别只有下限：席位可以是 0 天（1 天套餐到期即释放），注销不行，
  见 :func:`retention_days`。
"""
from __future__ import annotations

import ipaddress
import re
import time
from typing import Any, Dict, Iterable, List, Optional

# 注销二次确认的确认词（参照 OpenAI 的 DELETE 输入）。做成常量而不是模板里的字面量：
# 校验与展示必须是同一个值，分开写迟早会漂移成「页面说 DELETE、后端认别的」。
CONFIRM_WORD = "DELETE"

# 会话列表一次最多列出多少条：够用，且不让一张表随登录次数无限长。
SESSION_LIST_LIMIT = 20

# 保留期的下限与上限。上限与席位保留期一致（ALGORITHM_POOL §5.1：15 天，与云厂商
# 同类值一致）；下限是我的选择，理由见 retention_days。
MIN_RETENTION_DAYS = 7
MAX_RETENTION_DAYS = 15

# 内网地址：只认标准里的私有/环回/链路本地段。不用 ``ipaddress.is_private`` ——
# 它把 TEST-NET（203.0.113.0/24 等文档用段）也算私有，于是那些地址会被显示成
# 「本地网络」，而它们既不是私有也不是本地，是一句假话。
_LOCAL_NETWORKS = tuple(
    ipaddress.ip_network(net)
    for net in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "127.0.0.0/8",
                "169.254.0.0/16", "::1/128", "fc00::/7", "fe80::/10")
)

# UA 解析：顺序有意义（Edge 的 UA 里含 Chrome，Chrome 的含 Safari），先匹配具体的。
_DEVICE_RULES = (
    (re.compile(r"Edg[e/]", re.I), "Edge"),
    (re.compile(r"OPR/|Opera", re.I), "Opera"),
    (re.compile(r"CriOS", re.I), "Chrome"),
    (re.compile(r"Firefox/|FxiOS", re.I), "Firefox"),
    (re.compile(r"Chrome/", re.I), "Chrome"),
    (re.compile(r"Safari/", re.I), "Safari"),
    (re.compile(r"curl/|Wget/|python-requests|httpx|Go-http-client|okhttp", re.I), "命令行工具"),
)

_OS_RULES = (
    (re.compile(r"iPhone", re.I), "iPhone"),
    (re.compile(r"iPad", re.I), "iPad"),
    (re.compile(r"Android", re.I), "Android"),
    (re.compile(r"Windows", re.I), "Windows"),
    (re.compile(r"Macintosh|Mac OS X", re.I), "macOS"),
    (re.compile(r"CrOS", re.I), "ChromeOS"),
    (re.compile(r"Linux|X11", re.I), "Linux"),
)

UNKNOWN_DEVICE = "未知设备"


def describe_device(user_agent: str) -> str:
    """UA → 「浏览器 · 系统」；认不出来返回「未知设备」。

    只做粗粒度识别，不引入 UA 库：这张列表的用途是「用户自己认得出哪台是自己的」，
    精确到版本号没有增益，反而会随 Chromium 的版本策略不断失真。
    """
    ua = (user_agent or "").strip()
    if not ua:
        return UNKNOWN_DEVICE
    browser = next((label for pattern, label in _DEVICE_RULES if pattern.search(ua)), "")
    system = next((label for pattern, label in _OS_RULES if pattern.search(ua)), "")
    if browser and system:
        return f"{browser} · {system}"
    return browser or system or UNKNOWN_DEVICE


def describe_source(ip: str) -> str:
    """来源地址 → 展示文本：内网/本机归成「本地网络」，其余如实显示 IP。

    **不做归属地反查**（本工作项的决定）：反查要走外网 HTTP、带秒级超时，而这条路径
    在每个登录请求上。IP 本身已经能回答「这台是不是我」——而这是会话列表存在的
    全部理由（§3.6 理由段）。留出这一个函数作为将来的接入点：要加反查就改这里，
    存储层不用动。
    """
    ip = (ip or "").strip()
    if not ip or ip == "unknown":
        return "未知"
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return "未知"
    if any(addr in net for net in _LOCAL_NETWORKS):
        return "本地网络"
    return ip


def span_text(ts: Optional[int], now: Optional[int] = None) -> str:
    """时间戳 → 人话（刚刚 / N 分钟前 / …），超过一周给绝对日期。"""
    if not ts:
        return "—"
    now = int(time.time()) if now is None else int(now)
    delta = now - int(ts)
    if delta < 60:
        return "刚刚"
    if delta < 3600:
        return f"{delta // 60} 分钟前"
    if delta < 86400:
        return f"{delta // 3600} 小时前"
    if delta < 7 * 86400:
        return f"{delta // 86400} 天前"
    return time.strftime("%Y-%m-%d", time.localtime(int(ts)))


def date_text(ts: Optional[int]) -> str:
    if not ts:
        return "—"
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(int(ts)))


def retention_days(paid_days: Optional[int]) -> int:
    """注销保留期（天）：``min(max(floor(订阅天数 / 7), 7), 15)``。

    与席位保留期（``ALGORITHM_POOL.md`` §5.1）同一公式、同一 15 天上限，唯一的差别是
    7 天下限。下限的存在理由：席位保留期为 0 的语义是「到期即释放，数据在上游还在」，
    而账号注销为 0 的语义是「点一下，不可逆的东西立刻没了」——同一个数字在两种语境下
    的风险完全不同。合规只要求「15 个工作日内完成」，7 天留出了改主意的余地，
    也仍然远快于要求。

    ``paid_days`` = 当前有效订阅的整段时长（无有效订阅传 0）。
    """
    days = int(paid_days or 0)
    return min(max(days // 7, MIN_RETENTION_DAYS), MAX_RETENTION_DAYS)


def deletion_due_at(now: int, paid_days: Optional[int]) -> int:
    return int(now) + retention_days(paid_days) * 86400


def subscription_days(order: Dict[str, Any]) -> int:
    """一张已支付订单覆盖的整段天数（``created_at`` → ``expires_at``）。

    续费会把 ``expires_at`` 顺延（见 ``store.settle_order``），所以这个差值天然包含
    叠加出来的窗口 —— 保留期「按当时订阅重算」这条语义因此不需要额外状态。
    """
    try:
        start = int(order.get("created_at") or 0)
        end = int(order.get("expires_at") or 0)
    except (TypeError, ValueError):
        return 0
    if not start or not end or end <= start:
        return 0
    return (end - start) // 86400


def account_status(status: str) -> Dict[str, str]:
    """账号状态 → 展示文案 + 形状类别（§2.3：状态用形状 + 文案，不用色相）。"""
    value = (status or "active").strip().lower()
    if value == "pending_deletion":
        return {"label": "注销中", "kind": "warn"}
    if value == "banned":
        return {"label": "已停用", "kind": "warn"}
    if value == "unverified":
        return {"label": "未验证邮箱", "kind": "warn"}
    if value == "frozen":
        return {"label": "已冻结", "kind": "warn"}
    return {"label": "正常", "kind": "ok"}


def _session_is_live(row: Dict[str, Any], now: int) -> bool:
    """会话是否还可能被使用：没被吊销，且 token 还没到有效期。

    有效期取发行时算好的 ``expires_at``，而不是「最后一次活跃 + 上限」——后者会把一个
    连续用了 9 小时、token 早已过期的会话显示成「活跃」。
    """
    if row.get("revoked_at"):
        return False
    expires = int(row.get("expires_at") or 0)
    return bool(expires) and expires > now


def session_view(rows: Iterable[Dict[str, Any]], current_sid: str,
                 now: Optional[int] = None) -> List[Dict[str, Any]]:
    """会话行 → 列表视图（设备 / 最后活跃 / 来源 / 状态 / 是不是本机）。"""
    now = int(time.time()) if now is None else int(now)
    out: List[Dict[str, Any]] = []
    for row in rows:
        live = _session_is_live(row, now)
        current = bool(current_sid) and row.get("sid") == current_sid
        if row.get("revoked_at"):
            status_text = "已下线"
        elif not live:
            status_text = "已过期"
        elif current:
            status_text = "本机"
        else:
            status_text = "活跃"
        out.append({
            "sid": row.get("sid") or "",
            "device": describe_device(row.get("user_agent") or ""),
            "source": describe_source(row.get("ip") or ""),
            "live": live,
            "current": current,
            "status_text": status_text,
            "last_seen_text": span_text(row.get("last_seen") or row.get("created_at"), now),
            "created_text": date_text(row.get("created_at")),
            "revoked": bool(row.get("revoked_at")),
        })
    return out
