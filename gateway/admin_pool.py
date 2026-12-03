"""管理后台分区路由（admin_pool）：号池管理 ``/admin/pool``（W6-B）。

单独成模块而不是继续堆进 `gateway/admin.py`：那是所有管理页的枢纽，多个工作项
同时改它必然冲突。分区模块各自持有自己的路由，共享的鉴权/CSRF/渲染约定见
`gateway/admin.py` 与 `templates/admin_base.html`。

规格来源
--------
* ``INTERFACE_DESIGN.md`` §4.2.2「列表」——12 个必需列、7 类筛选、搜索范围
  （备注 + 分组 + 账号摘要 + 档位）、服务端排序白名单、分页 20/50/100
* §4.2.2 的四条做法——列显隐 + 版本化迁移、lite DTO + ETag/304、
  跨页两级全选（筛选一变即清空）、按筛选批量（本项只交付选择模型）
* §4.2.8「详情抽屉」——身份 / 验证状态 / 健康 / 席位清单 / 绑定代理 / 变更历史
* §4.2.5「编辑」——只可改元数据，**不可编辑凭据本体**
* §5.8「三条跨层硬约束」——读操作的匿名化、凭据脱敏、写操作审计
* §2.2 / §2.3——单一设计系统、零外部依赖、状态用「形状 + 文案」
* ``BROWSER_ACCEPTANCE.md`` B3（列表验收）与 D2（管理侧同步可见）

三条硬约束在这个模块里的落地方式
--------------------------------
1. **绝不回显凭据**：账号只以 ``anon_id``（sha256 前 12 位）出现，节点只以
   ``anon_id(proxy_url)`` 出现。列表行、详情、JSON 接口三处都走同一条出口，
   所以「打了码的字段」不会被另一处原样带出去。
2. **取不到就写「不可用」**：每个数据源各自记录可用性（``sources``），读失败时
   页面与接口都给出原因，绝不用 0 或空字符串冒充读数。页面上的 0 会被读成
   「一切正常」，那是比「不可用」严重得多的误导。
3. **写操作留痕**：编辑走 CSRF + 审计，且只接受白名单字段（``note`` /
   ``group_name`` / ``nickname`` / ``tags``）——凭据本体不进任何写路径（§4.2.5）。

页面完全服务端渲染：没有 CDN、没有前端框架、没有图表库。自动刷新走本模块自己的
lite DTO 接口（带 ETag/304），不引入第二套数据口径。
"""
from __future__ import annotations

import hashlib
import json
import time
from collections import defaultdict
from typing import Any, Dict, List, Optional, Sequence, Tuple
from urllib.parse import urlencode

from fastapi import HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response

from app import app, templates
import utils.audit as audit
import utils.store as store
import utils.user_csrf as user_csrf
from gateway import admin
from utils import fleet_health
from utils.Logger import logger
from utils.antiban import bucket as antiban_bucket
from utils.antiban import circuit as antiban_circuit
from utils.antiban import protection as antiban_protection
from utils.antiban.concurrency import anon_id
from utils.configs import api_prefix
import utils.configs as configs
from utils.token_type import detect_token_type

# --------------------------------------------------------------------------- 常量

POOL_PATH = "/admin/pool"
POOL_DATA_PATH = "/admin/pool/data"
POOL_EDIT_PATH = "/admin/pool/accounts/{anon_id}/edit"
POOL_CREDENTIAL_UPDATE_PATH = "/admin/api/pool/accounts/update-credentials"

#: 详情抽屉由 ``?account=<anon_id>`` 打开 —— 列表与详情在同一页（§4.2.8 的抽屉）。
DETAIL_PARAM = "account"

#: 列定义 ``(key, label, required)``。``required`` = §4.2.2 的 12 个必需列。
#: 非必需列是「重列」，默认隐藏但可开（§4.2.2 第 1 条）。
COLUMNS: Tuple[Tuple[str, str, bool], ...] = (
    ("account", "账号", True),
    ("plan", "档位", True),
    ("circuit", "熔断状态", True),
    ("seats", "正式席位", True),
    ("trial_bound", "试用挂载", True),
    ("trial_inflight", "试用在途", True),
    ("credential", "凭据状态", True),
    ("backoff", "退避剩余", True),
    ("node", "当前节点", True),
    ("group", "分组", True),
    ("tag", "标签", True),
    ("last_error", "最近错误", True),
    ("last_check", "最后验证", True),
    ("actions", "操作", True),
    ("note", "备注", False),
    ("created", "加入时间", False),
    ("backoff_level", "退避级别", False),
)
REQUIRED_COLUMNS: Tuple[str, ...] = tuple(key for key, _, req in COLUMNS if req)
COLUMN_LABELS: Dict[str, str] = {key: label for key, label, _ in COLUMNS}
DEFAULT_HIDDEN_COLUMNS: Tuple[str, ...] = tuple(
    key for key, _, _ in COLUMNS
    if key not in {"account", "plan", "circuit", "seats", "trial_inflight", "last_error", "actions"}
)

#: 列显隐的持久化键。**带版本号**：默认值变更时旧用户的存储必须被迁移掉，
#: 否则「默认值」对老用户永远不生效（§4.2.2 第 1 条）。
HIDDEN_STORAGE_KEY = "pool-hidden-columns"
HIDDEN_VERSION_KEY = "pool-hidden-columns-version"
COLUMN_VERSION = "3"

#: 分页档位（§4.2.2 规模阈值段）。
PAGE_SIZES: Tuple[int, ...] = (20, 50, 100)
DEFAULT_PAGE_SIZE = 20

#: 自动刷新档位与行内操作后的静默窗（秒）——§4.2.2 第 2 条。
REFRESH_OPTIONS: Tuple[int, ...] = (5, 10, 15, 30)
DEFAULT_REFRESH_S = 30
QUIET_WINDOW_S = 15

#: 服务端排序白名单：键 = 排序字段，值 = 默认方向（§4.2.2「服务端排序（白名单）」）。
SORT_KEYS: Dict[str, str] = {
    "last_check": "desc",
    "created": "desc",
    "seats": "desc",
    "account": "asc",
    "plan": "asc",
}
DEFAULT_SORT_KEY = "created"
DEFAULT_SORT_DIR = "desc"

CIRCUIT_STATES: Tuple[str, ...] = ("CLOSED", "OPEN", "HALF_OPEN")
BACKOFF_LEVELS: Tuple[int, ...] = (0, 1, 2)

#: 启用状态与绑定席位两个布尔筛选（§4.2.2 的 7 类筛选）。
STATUS_ENABLED = "enabled"
STATUS_DISABLED = "disabled"
BOUND_YES = "bound"
BOUND_NO = "unbound"

#: 占容量的席位状态（``ALGORITHM_POOL.md`` §5.1 不变量 2：保留期内的席位占容量）。
SEAT_OCCUPIED_STATES = ("active", "holding")

#: 凭据形态的显示名（§4.2.2 的 AT / ST / RT / cookie）。
CREDENTIAL_LABELS = {
    "AccessToken": "AT",
    "SessionToken": "ST",
    "RefreshToken": "RT",
    "CustomToken": "cookie",
    "Unknown": "不可用",
}

#: 行内操作（``BROWSER_ACCEPTANCE.md`` §1.6 固定锚点：名词性可访问名）。
#: 操作由 W6-C/D/E 的 CSRF API 与 SSE/服务端任务承接。
ROW_ACTIONS: Tuple[Tuple[str, str], ...] = (
    ("测试", "单条测试（SSE 流式）"),
    ("刷新", "凭据刷新与失败退避"),
    ("删除", "软删除（回收站 7 天）与影响面提示"),
)

#: 可编辑字段白名单（§4.2.5：凭据本体不可编辑，凭据变更走「导入更新」）。
EDITABLE_FIELDS: Tuple[str, ...] = ("note", "group_name", "nickname")
FIELD_MAX_LEN = 200
TAGS_META_KEY = "pool.account_tags.v1"
MAX_TAGS = 10
MAX_TAG_LENGTH = 32


def _parse_tags(raw: str) -> List[str]:
    if len(raw) > 1000 or any(ord(c) < 32 or ord(c) == 127 for c in raw):
        raise HTTPException(400, "标签不能含控制字符，输入最多 1000 字符")
    tags = list(dict.fromkeys(t.strip() for t in raw.replace("，", ",").split(",") if t.strip()))
    if len(tags) > MAX_TAGS or any(len(t) > MAX_TAG_LENGTH for t in tags):
        raise HTTPException(400, "最多 10 个标签，每个最多 32 字符")
    return tags


def _tag_map(conn=None) -> Dict[str, List[str]]:
    tags = _meta(TAGS_META_KEY, {}, conn)
    if not isinstance(tags, dict) or any(
        not isinstance(k, str) or not isinstance(v, list) or len(v) > MAX_TAGS
        or any(not isinstance(t, str) or not t or len(t) > MAX_TAG_LENGTH
               or any(ord(c) < 32 or ord(c) == 127 for c in t) for t in v)
        for k, v in tags.items()
    ):
        raise ValueError("Invalid account tag metadata")
    return tags

#: 跨页全选带回前端的 ID 上限：超出时明确标注截断，不静默丢。
SELECT_ALL_LIMIT = 5000


# ----------------------------------------------------------------------- 取值助手

def _now() -> float:
    return time.time()


def fmt_mmss(seconds) -> str:
    """退避剩余 → ``mm:ss``（§4.2.2 的「OPEN 时显示 mm:ss」，D2 断言递减）。

    向上取整：剩 0.4 秒显示 ``00:00`` 会被读成「已经好了」，而实际还没放开。
    """
    try:
        value = float(seconds or 0)
    except (TypeError, ValueError):
        return "—"
    if value <= 0:
        return "—"
    total = int(value + 0.999)
    return f"{total // 60:02d}:{total % 60:02d}"


def fmt_relative(seconds_ago) -> str:
    """相对时间。粒度刻意粗到「分钟」，否则每次刷新都变、ETag 永远命中不了 304。"""
    try:
        delta = float(seconds_ago)
    except (TypeError, ValueError):
        return "不可用"
    if delta < 0:
        delta = 0.0
    if delta < 60:
        return "刚刚"
    if delta < 3600:
        return f"{int(delta // 60)} 分钟前"
    if delta < 86400:
        return f"{int(delta // 3600)} 小时前"
    return f"{int(delta // 86400)} 天前"


def fmt_clock(ts) -> str:
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(float(ts)))
    except (TypeError, ValueError):
        return "不可用"


def _relative(ts, now) -> str:
    try:
        value = float(ts or 0)
    except (TypeError, ValueError):
        return "不可用"
    if value <= 0:
        return "未验证"
    return fmt_relative(now - value)


def _probe_store() -> bool:
    """账号库是否可读。

    ``store.list_accounts()`` 把读失败吞成空列表，于是「一个号都没有」与「读不出来」
    在页面上长得一模一样。这里先做一次**会抛**的探针（``get_meta(strict=True)``），
    让两者可分 —— §3.11 的空状态三准则在管理侧同样成立。
    """
    try:
        store.get_meta("migrated", strict=True)
        return True
    except Exception as exc:
        logger.warning(f"[admin][pool] account store unavailable: {type(exc).__name__}")
        return False


def _seat_index() -> Dict[str, List[Dict[str, Any]]]:
    """账号 → 绑定席位清单（只读）。

    席位行的用户标识用 **seed 的不可逆摘要**，不用邮箱：席位清单不需要 PII，
    而邮箱是个人信息（§5.8 的匿名化约束）。有效期来自该用户已支付订单里最晚的
    ``expires_at``；取不到就是 0，页面渲染成「不可用」而不是编一个日期。
    """
    users = store.list_users() or []
    auth = store.list_user_auth() or []
    orders = store.list_orders() or []
    seed_email = {row.get("seed"): row.get("email") for row in auth}
    expiry: Dict[str, float] = {}
    for order in orders:
        if str(order.get("status") or "") != "paid":
            continue
        email = order.get("email")
        expires_at = float(order.get("expires_at") or 0)
        if email and expires_at > expiry.get(email, 0.0):
            expiry[email] = expires_at

    index: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for user in users:
        account = user.get("current_account")
        if not account:
            continue
        email = seed_email.get(user.get("seed")) or ""
        index[account].append({
            "seed_anon": anon_id(user.get("seed") or ""),
            "plan": user.get("plan_type") or "unknown",
            "seat_state": user.get("status") or "unknown",
            "expires_at": expiry.get(email, 0.0),
        })
    return index


def _credential_form(token: str) -> str:
    kind = detect_token_type(token or "")
    if kind == "CustomToken" or (kind == "RefreshToken" and not token.startswith("rt_")):
        return "未确认"
    return CREDENTIAL_LABELS.get(kind, "不可用")


def _credential_presence(account: Dict[str, Any]) -> Dict[str, Optional[bool]]:
    """Project only presence, never private values; opaque keys prove no token type.

    An imported credential_set is the durable inventory. Without that inventory,
    a recognized primary token confirms its own type only; other types stay unknown.
    Malformed inventory is not evidence of absence.
    """
    presence = {key: None for key in ("access_token", "session_token", "refresh_token")}
    try:
        info = json.loads(account.get("refresh_info") or "{}")
    except (TypeError, ValueError):
        info = {}
    bundle = info.get("credential_set") if isinstance(info, dict) else None
    if isinstance(bundle, dict):
        for key in presence:
            value = bundle.get(key)
            presence[key] = bool(value.strip()) if isinstance(value, str) else False if value is None else None
    token = account.get("token") or ""
    kind = detect_token_type(token)
    # Length alone is a legacy routing heuristic, not proof of a refresh token.
    primary = {"AccessToken": "access_token", "SessionToken": "session_token",
               "RefreshToken": "refresh_token"}.get(kind)
    if kind == "RefreshToken" and not token.startswith("rt_"):
        primary = None
    if primary:
        presence[primary] = True
    if isinstance(info, dict) and isinstance(info.get("token"), str):
        if detect_token_type(info["token"]) == "AccessToken":
            presence["access_token"] = True
    return presence


def _trial_index() -> Dict[str, Dict[str, int]]:
    """Read mounts and open requests separately from paid occupancy.

    A user purchasing while a request is open still has an inflight trial. The
    reservation schema has no immutable account_id: attribution follows the
    current binding, not a reconstruction of the original execution account.
    """
    with store._connect() as conn:
        rows = conn.execute(
            "SELECT u.current_account, COUNT(DISTINCT CASE WHEN u.status='trial' THEN u.seed END), COUNT(r.res_id) "
            "FROM users u LEFT JOIN trial_reservations r "
            "ON r.seed=u.seed AND r.status='reserved' "
            "WHERE u.current_account IS NOT NULL "
            "GROUP BY u.current_account"
        ).fetchall()
    return {account: {"trial_bound": bound, "trial_inflight": inflight}
            for account, bound, inflight in rows}


def _anon_of(value) -> str:
    text = value if isinstance(value, str) else ""
    return anon_id(text) if text else ""


# --------------------------------------------------------------------------- 采样

def collect_rows(now: Optional[float] = None) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
    """号池列表的唯一采样点：账号 × 熔断 × 节点 × 席位。

    返回 ``(rows, sources)``。``sources`` 逐源记录可用性，页面与接口据此渲染
    「不可用（原因）」；任何一源读失败都**不影响**其余列。

    行内部带 ``token``（用于编辑定位），但**对外出口一律经** :func:`public_row`
    去掉它 —— 内部持有凭据与对外回显凭据是两件事。
    """
    now = _now() if now is None else float(now)
    sources: Dict[str, Any] = {
        "accounts": {"available": True, "reason": ""},
        "circuit": {"available": True, "reason": ""},
        "nodes": {"available": True, "reason": ""},
        "seats": {"available": True, "reason": ""},
        "trials": {"available": True, "reason": ""},
        "tags": {"available": True, "reason": ""},
    }

    if not _probe_store():
        sources["accounts"] = {"available": False, "reason": "账号库不可读"}
        return [], sources
    try:
        accounts = list(store.list_accounts() or [])
    except Exception as exc:
        logger.warning(f"[admin][pool] list_accounts failed: {type(exc).__name__}")
        sources["accounts"] = {"available": False, "reason": "账号库不可读"}
        return [], sources

    try:
        seats = _seat_index()
    except Exception as exc:
        logger.warning(f"[admin][pool] seat index failed: {type(exc).__name__}")
        seats = {}
        sources["seats"] = {"available": False, "reason": "席位库不可读"}

    try:
        tags = _tag_map()
    except Exception:
        tags = {}
        sources["tags"] = {"available": False, "reason": "标签元数据不可读"}

    try:
        trial_counts = _trial_index()
    except Exception as exc:
        trial_counts = {}
        sources["trials"] = {"available": False, "reason": "试用记录不可读"}
        logger.warning(f"[admin][pool] trial index failed: {type(exc).__name__}")

    capacity = int(getattr(configs, "max_shared_seeds_per_account", 0) or 0)

    rows: List[Dict[str, Any]] = []
    for account in accounts:
        token = str(account.get("token") or "")
        if not token:
            continue

        try:
            circuit_snap = antiban_circuit.snapshot_circuit_state(token) or {}
        except Exception as exc:
            circuit_snap = {}
            sources["circuit"] = {"available": False, "reason": "熔断表不可读"}
            logger.warning(f"[admin][pool] circuit snapshot failed: {type(exc).__name__}")

        try:
            proxy_url = antiban_bucket.get_bucket_proxy(token)
        except Exception as exc:
            proxy_url = None
            sources["nodes"] = {"available": False, "reason": "节点登记处不可读"}
            logger.warning(f"[admin][pool] node lookup failed: {type(exc).__name__}")

        account_seats = seats.get(token) or []
        used = sum(1 for seat in account_seats
                   if str(seat.get("seat_state")) in SEAT_OCCUPIED_STATES)
        status = str(account.get("status") or "")

        rows.append({
            "token": token,
            "anon_id": anon_id(token),
            "plan": str(account.get("plan_type") or "unknown"),
            "credential": _credential_form(token),
            "credential_presence": _credential_presence(account),
            "circuit": str(circuit_snap.get("state") or "CLOSED"),
            "backoff_level": int(circuit_snap.get("backoff_level") or 0),
            "next_available": float(circuit_snap.get("next_available") or 0.0),
            "last_error": str(circuit_snap.get("last_error_kind") or ""),
            "node": _anon_of(proxy_url),
            "group": str(account.get("group_name") or ""),
            "tags": tags.get(anon_id(token), []) if sources["tags"]["available"] else None,
            "note": str(account.get("note") or ""),
            "nickname": str(account.get("nickname") or ""),
            "status": status,
            "enabled": status != fleet_health.STATUS_DISABLED,
            "seats_used": used if sources["seats"]["available"] else None,
            "trial_bound": trial_counts.get(token, {}).get("trial_bound", 0) if sources["trials"]["available"] else None,
            "trial_inflight": trial_counts.get(token, {}).get("trial_inflight", 0) if sources["trials"]["available"] else None,
            "seats_total": len(account_seats),
            "seats_capacity": capacity,
            "bound": bool(used),
            "last_check": float(account.get("last_health_check") or 0),
            "created": float(account.get("created_at") or 0),
            "updated": float(account.get("updated_at") or 0),
            "seats": account_seats,
        })

    return rows, sources


def _backoff_seconds(row: Dict[str, Any], now: float) -> int:
    """退避剩余（秒，向上取整）。

    取整不是美化：毫秒级的剩余量是噪声，把它放进 DTO 会让 ETag 每毫秒都变，
    条件请求于是永远命中不了 304 —— 而 304 恰恰是「没有变化就别重绘」的那道闸。
    取整之后，同一秒内的两次采样得到同一个指纹。
    """
    try:
        remaining = float(row.get("next_available") or 0.0) - now
    except (TypeError, ValueError):
        return 0
    if remaining <= 0:
        return 0
    return int(remaining + 0.999)


def public_row(row: Dict[str, Any], now: float) -> Dict[str, Any]:
    """对外（JSON 接口 / 前端合并行）的行结构：**丢弃 token**。

    lite DTO 的另一半含义在这里：只给扁平字段，不给对象图，也不给内部定位键。
    """
    capacity = int(row.get("seats_capacity") or 0)
    remain = _backoff_seconds(row, now)
    return {
        "anon_id": row.get("anon_id") or "",
        "plan": row.get("plan") or "",
        "credential": row.get("credential") or "",
        "credential_presence": row.get("credential_presence"),
        "circuit": row.get("circuit") or "",
        "backoff_level": int(row.get("backoff_level") or 0),
        "backoff_s": remain,
        "backoff_mmss": fmt_mmss(remain),
        "seats_used": row.get("seats_used"),
        "trial_bound": row.get("trial_bound"),
        "trial_inflight": row.get("trial_inflight"),
        "seats_capacity": capacity,
        "node": row.get("node") or "",
        "group": row.get("group") or "",
        "tags": row.get("tags"),
        "note": row.get("note") or "",
        "nickname": row.get("nickname") or "",
        "enabled": bool(row.get("enabled")),
        "status": row.get("status") or "",
        "bound": bool(row.get("bound")),
        "last_error": row.get("last_error") or "",
        "last_check": float(row.get("last_check") or 0.0),
        "created": float(row.get("created") or 0.0),
    }


# ------------------------------------------------------------------- 筛选/搜索/排序

def apply_filters(rows: Sequence[Dict[str, Any]], filters: Dict[str, str]) -> List[Dict[str, Any]]:
    """7 类筛选（§4.2.2）。空值 = 不筛；标签与分组条件取交集。"""
    out = list(rows)

    plan = (filters.get("plan") or "").strip().lower()
    if plan:
        out = [row for row in out if str(row.get("plan") or "").lower() == plan]

    circuit = (filters.get("circuit") or "").strip().upper()
    if circuit:
        out = [row for row in out if str(row.get("circuit") or "").upper() == circuit]

    backoff = (filters.get("backoff") or "").strip()
    if backoff:
        try:
            level = int(backoff)
        except (TypeError, ValueError):
            return []
        out = [row for row in out if int(row.get("backoff_level") or 0) == level]

    group = (filters.get("group") or "").strip()
    if group:
        out = [row for row in out if str(row.get("group") or "") == group]

    tag = (filters.get("tag") or "").strip()
    if tag:
        out = [row for row in out if tag in (row.get("tags") or [])]

    status = (filters.get("status") or "").strip().lower()
    if status == STATUS_ENABLED:
        out = [row for row in out if row.get("enabled")]
    elif status == STATUS_DISABLED:
        out = [row for row in out if not row.get("enabled")]

    bound = (filters.get("bound") or "").strip().lower()
    if bound == BOUND_YES:
        out = [row for row in out if row.get("bound")]
    elif bound == BOUND_NO:
        out = [row for row in out if not row.get("bound")]

    return out


def apply_search(rows: Sequence[Dict[str, Any]], query: str) -> List[Dict[str, Any]]:
    """搜索范围 = 备注 + 分组 + 标签 + 账号摘要 + 档位（§4.2.2）。

    **不只搜名字**：参考实现的搜索只匹配账号名，被自己的调研标为弱点。昵称与
    分组同属「运营者记得住的东西」，一起进范围。
    """
    needle = (query or "").strip().lower()
    if not needle:
        return list(rows)
    out = []
    for row in rows:
        haystack = " ".join((
            str(row.get("note") or ""),
            str(row.get("group") or ""),
            str(row.get("nickname") or ""),
            str(row.get("anon_id") or ""),
            str(row.get("plan") or ""),
            str(row.get("credential") or ""),
            " ".join(row.get("tags") or []),
        )).lower()
        if needle in haystack:
            out.append(row)
    return out


def sort_key_for(key: str) -> str:
    """排序键白名单：不在表内的一律退回默认键（不接受任意字段名）。"""
    return key if key in SORT_KEYS else DEFAULT_SORT_KEY


def sort_rows(rows: Sequence[Dict[str, Any]], key: str = DEFAULT_SORT_KEY,
              direction: str = DEFAULT_SORT_DIR) -> List[Dict[str, Any]]:
    """服务端排序（白名单键 + 方向）。

    缺失值排在最后（升序降序都在最后）：没有读数的行不该抢占榜首。同值时以
    账号摘要为稳定次级键，保证分页之间不会出现同一行重复或漏掉。
    """
    key = sort_key_for(key)
    reverse = (direction or DEFAULT_SORT_DIR).lower() != "asc"

    def value_of(row: Dict[str, Any]):
        raw = row.get(key)
        if key in ("last_check", "created"):
            return float(raw or 0.0)
        if key == "seats":
            return int(row.get("seats_used") or 0)
        return str(raw or "")

    known = [row for row in rows if _sort_value_present(row, key)]
    unknown = [row for row in rows if not _sort_value_present(row, key)]
    known.sort(key=lambda row: (value_of(row), str(row.get("anon_id") or "")), reverse=reverse)
    unknown.sort(key=lambda row: str(row.get("anon_id") or ""))
    return known + unknown


def _sort_value_present(row: Dict[str, Any], key: str) -> bool:
    if key in ("last_check", "created"):
        return float(row.get(key) or 0.0) > 0
    if key == "seats":
        return row.get("seats_used") is not None
    return bool(str(row.get(key) or "").strip())


def paginate(rows: Sequence[Dict[str, Any]], page: int, size: int) -> Tuple[List[Dict[str, Any]], int, int]:
    """返回 ``(本页行, 归一化页码, 总页数)``。页码越界时返回空页而不是报错。"""
    size = size if size in PAGE_SIZES else DEFAULT_PAGE_SIZE
    total = len(rows)
    pages = max(1, (total + size - 1) // size)
    try:
        page = int(page)
    except (TypeError, ValueError):
        page = 1
    page = max(1, min(page, pages))
    start = (page - 1) * size
    return list(rows[start:start + size]), page, pages


# --------------------------------------------------------------------------- 查询

def parse_query(params) -> Dict[str, Any]:
    """把查询参数归一化成一份可判定的查询（所有校验都在服务端做）。"""
    get = params.get
    size_raw = get("size")
    try:
        size = int(size_raw)
    except (TypeError, ValueError):
        size = DEFAULT_PAGE_SIZE
    if size not in PAGE_SIZES:
        size = DEFAULT_PAGE_SIZE

    sort = sort_key_for((get("sort") or "").strip())
    direction = (get("dir") or SORT_KEYS.get(sort, DEFAULT_SORT_DIR)).strip().lower()
    if direction not in ("asc", "desc"):
        direction = SORT_KEYS.get(sort, DEFAULT_SORT_DIR)

    return {
        "plan": (get("plan") or "").strip(),
        "circuit": (get("circuit") or "").strip(),
        "backoff": (get("backoff") or "").strip(),
        "group": (get("group") or "").strip(),
        "tag": (get("tag") or "").strip(),
        "status": (get("status") or "").strip(),
        "bound": (get("bound") or "").strip(),
        "q": (get("q") or "").strip(),
        "size": size,
        "page": get("page") or "1",
        "sort": sort,
        "dir": direction,
        "account": (get(DETAIL_PARAM) or "").strip(),
    }


def _facets(rows: Sequence[Dict[str, Any]]) -> Dict[str, List[str]]:
    """筛选控件的候选值来自**当前读数**，不是写死的枚举表。"""
    plans = sorted({str(row.get("plan") or "") for row in rows if row.get("plan")})
    groups = sorted({str(row.get("group") or "") for row in rows if row.get("group")})
    return {"plans": plans, "groups": groups,
            "tags": sorted({tag for row in rows for tag in (row.get("tags") or [])})}


def pool_view(query: Dict[str, Any], now: Optional[float] = None) -> Tuple[Dict[str, Any], List[Dict[str, Any]]]:
    """列表页与 lite DTO 共用的唯一构建器。

    返回 ``(payload, 本页内部行)``。第二个值是**内部**结构（带 ``token``，用于渲染
    与编辑定位），只有页面首屏用它；JSON 出口一律只序列化前者。
    """
    now = _now() if now is None else float(now)
    rows, sources = collect_rows(now=now)

    filtered = apply_filters(rows, query)
    filtered = apply_search(filtered, query.get("q") or "")
    ordered = sort_rows(filtered, query.get("sort"), query.get("dir"))
    page_rows, page, pages = paginate(ordered, query.get("page"), query.get("size"))

    payload = {
        "generated_at": now,
        "available": bool(sources["accounts"]["available"]),
        "reason": sources["accounts"]["reason"],
        "sources": sources,
        "pool_total": len(rows),
        "total": len(ordered),
        "page": page,
        "page_size": query.get("size") or DEFAULT_PAGE_SIZE,
        "page_count": pages,
        "query": {key: value for key, value in query.items()},
        "facets": _facets(rows),
        "all_ids": [row.get("anon_id") or "" for row in ordered[:SELECT_ALL_LIMIT]],
        "all_ids_truncated": len(ordered) > SELECT_ALL_LIMIT,
        "rows": [dict(public_row(row, now), cells=row_cells(row, now)) for row in page_rows],
    }
    return payload, page_rows


# ------------------------------------------------------------------------- 单元格

def _cell(key: str, text: str, **extra) -> Dict[str, Any]:
    cell = {"key": key, "text": text}
    cell.update(extra)
    return cell


def row_cells(row: Dict[str, Any], now: float) -> List[Dict[str, Any]]:
    """一行的单元格结构：**服务端与前端刷新共用同一份**（§4.2.2 第 2 条）。

    两边各自渲染会漂移，所以显示文案（``mm:ss`` / 相对时间 / 「不可用」）也在
    这里算完，JS 只做拼装。
    """
    anon = row.get("anon_id") or ""
    capacity = int(row.get("seats_capacity") or 0)
    used = int(row.get("seats_used") or 0)
    seats_text = f"{used} / {capacity}" if capacity > 0 else f"{used} / 不可用"
    holding = sum(1 for seat in row.get("seats", []) if seat.get("seat_state") == "holding")
    active = max(0, used - holding)
    vacant = max(0, capacity - used)
    # Bound the visual strip for unusually large configured pools; counts remain exact.
    shapes = ("■" * min(active, 50) + "◧" * min(holding, 50) + "□" * min(vacant, 50))
    seats_text += "  " + shapes
    seats_title = f"占用 {active} · 保留中 {holding} · 空置 {vacant}" if capacity > 0 else f"占用 {active} · 保留中 {holding} · 容量未配置"
    if row.get("seats_used") is None:
        seats_text, seats_title = "不可用", "席位记录不可读"
    presence = row.get("credential_presence") or {}
    credential_text = " · ".join(
        f"{label} {'已保存' if presence.get(key) is True else '未提供' if presence.get(key) is False else '未确认'}"
        for key, label in (("access_token", "AT"), ("session_token", "ST"), ("refresh_token", "RT"))
    )

    remain = _backoff_seconds(row, now)
    circuit = str(row.get("circuit") or "CLOSED")
    shape = {"CLOSED": "●", "OPEN": "⊗", "HALF_OPEN": "○"}.get(circuit, "○")
    node = str(row.get("node") or "")

    return [
        _cell("account", anon, cls="num", mono=True),
        _cell("plan", str(row.get("plan") or "unknown")),
        _cell("circuit", f"{shape} {circuit}", cls=f"circuit circuit--{circuit.lower()}",
              state=circuit),
        _cell("seats", seats_text, cls="num", title=seats_title),
        _cell("trial_bound", str(row["trial_bound"]) if row.get("trial_bound") is not None else "不可用", cls="num", title="临时挂载的试用用户数，不占正式席位"),
        _cell("trial_inflight", str(row["trial_inflight"]) if row.get("trial_inflight") is not None else "不可用", cls="num", title="尚未完成或退回的试用请求数"),
        _cell("credential", credential_text),
        _cell("backoff", fmt_mmss(remain), cls="num" if remain else "muted"),
        _cell("node", node or "不可用", cls="num" if node else "muted"),
        _cell("group", str(row.get("group") or "") or "未分组", cls="" if row.get("group") else "muted"),
        _cell("tag", "不可用" if row.get("tags") is None else "、".join(row["tags"]) or "—"),
        _cell("last_error", str(row.get("last_error") or "") or "—",
              cls="" if row.get("last_error") else "muted"),
        _cell("last_check", _relative(row.get("last_check"), now),
              cls="" if row.get("last_check") else "muted",
              title=fmt_clock(row.get("last_check")) if row.get("last_check") else "从未验证"),
        _cell("actions", "", buttons=[
            {"label": "测试", "href": "", "disabled": False, "action": "test", "title": ROW_ACTIONS[0][1]},
            {"label": "刷新", "href": "", "disabled": False, "action": "refresh", "title": ROW_ACTIONS[1][1]},
            {"label": "编辑", "href": f"{pool_path()}?{DETAIL_PARAM}={anon}", "disabled": False,
             "title": "编辑备注与分组（凭据本体不可编辑）"},
            {"label": "删除", "href": "", "disabled": False, "action": "delete", "title": ROW_ACTIONS[2][1]},
        ]),
        _cell("note", str(row.get("note") or "") or "—", cls="" if row.get("note") else "muted"),
        _cell("created", fmt_clock(row.get("created")) if row.get("created") else "不可用",
              cls="num" if row.get("created") else "muted"),
        _cell("backoff_level", str(int(row.get("backoff_level") or 0)), cls="num"),
    ]


# --------------------------------------------------------------------- 详情抽屉

DETAIL_BLOCKS: Tuple[str, ...] = ("身份", "验证状态", "健康", "席位清单", "绑定代理", "变更历史")


def account_detail(anon: str, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """单条账号的详情（§4.2.8 的六块）。找不到返回 ``None``。

    每一块各自标注可用性：验证状态可以「未探测过」，席位可以「读不到」，
    变更历史今天**没有记录源**——那就写「不可用」，不拿别的东西顶替。
    """
    now = _now() if now is None else float(now)
    if not anon:
        return None
    rows, sources = collect_rows(now=now)
    row = next((item for item in rows if item.get("anon_id") == anon), None)
    if row is None:
        return None

    token = str(row.get("token") or "")
    try:
        verdict = dict(fleet_health.get_last_verdict(token) or {})
        dimensions = dict(fleet_health.get_last_dimensions(token) or {})
    except Exception as exc:
        verdict, dimensions = {}, {}
        logger.warning(f"[admin][pool] verdict lookup failed: {type(exc).__name__}")

    dims = dimensions.get("dimensions") if isinstance(dimensions, dict) else None
    dim_rows = []
    if isinstance(dims, dict):
        for name, entry in dims.items():
            entry = entry if isinstance(entry, dict) else {}
            dim_rows.append({
                "name": str(name),
                "status": str(entry.get("status") or "unknown"),
                "reason": str(entry.get("reason") or ""),
            })

    try:
        dead = bool(antiban_circuit.is_token_dead(token))
    except Exception:
        dead = False

    node_state = ""
    if row.get("node"):
        try:
            node_state = antiban_bucket.node_health(
                antiban_bucket.account_location(token).get("current"))
        except Exception:
            node_state = ""

    return {
        "row": row,
        "cells": row_cells(row, now),
        "sources": sources,
        "identity": {
            "anon_id": row.get("anon_id") or "",
            "plan": row.get("plan") or "unknown",
            "credential": row.get("credential") or "不可用",
            "credential_presence": row.get("credential_presence"),
            "group": row.get("group") or "未分组",
            "group_raw": row.get("group") or "",
            "tags_raw": ", ".join(row.get("tags") or []),
            "note": row.get("note") or "—",
            "note_raw": row.get("note") or "",
            "nickname": row.get("nickname") or "—",
            "status": row.get("status") or "unknown",
            "created": fmt_clock(row.get("created")) if row.get("created") else "不可用",
            "updated": fmt_clock(row.get("updated")) if row.get("updated") else "不可用",
        },
        "verification": {
            "available": bool(verdict),
            "status": str(verdict.get("status") or ""),
            "reason": str(verdict.get("reason") or ""),
            "checked_at": fmt_clock(verdict.get("checked_at")) if verdict.get("checked_at") else "不可用",
            "relative": _relative(row.get("last_check"), now),
            "dimensions": dim_rows,
        },
        "health": {
            "circuit": row.get("circuit") or "CLOSED",
            "backoff_level": int(row.get("backoff_level") or 0),
            "backoff_mmss": fmt_mmss(max(0.0, float(row.get("next_available") or 0.0) - now)),
            "last_error": row.get("last_error") or "",
            "dead": dead,
        },
        "seats": [
            {
                "user": seat.get("seed_anon") or "",
                "plan": seat.get("plan") or "unknown",
                "state": seat.get("seat_state") or "unknown",
                "expires_at": (fmt_clock(seat.get("expires_at"))
                               if float(seat.get("expires_at") or 0) > 0 else "不可用"),
            }
            for seat in (row.get("seats") or []) if seat.get("seat_state") != "trial"
        ],
        "usage": {key: row.get(key) for key in ("seats_used", "seats_capacity", "trial_bound", "trial_inflight")},
        "seats_available": bool(sources["seats"]["available"]),
        "seats_reason": sources["seats"]["reason"],
        "node": {
            "anon_id": row.get("node") or "",
            "state": node_state or "不可用",
            "note": "代理 URL 与凭据不回显（§5.8）；节点只以不可逆摘要出现。",
        },
        "history": {
            "available": False,
            "reason": "暂无变更记录源（凭据轮换与状态变更时间线随 W6-C / W6-E 落库）",
            "known": [
                {"label": "加入时间", "value": fmt_clock(row.get("created")) if row.get("created") else "不可用"},
                {"label": "最后更新", "value": fmt_clock(row.get("updated")) if row.get("updated") else "不可用"},
                {"label": "最后验证", "value": _relative(row.get("last_check"), now)},
            ],
        },
    }


def _token_for_anon(anon: str) -> Optional[str]:
    """anon_id → token。只在服务端内存里做一次比对，不对前端暴露反向映射。"""
    if not anon:
        return None
    try:
        accounts = store.list_accounts() or []
    except Exception as exc:
        logger.warning(f"[admin][pool] edit lookup failed: {type(exc).__name__}")
        return None
    for account in accounts:
        token = str(account.get("token") or "")
        if token and (account.get('account_id') == anon or anon_id(token) == anon):
            return token
    return None


# --------------------------------------------------------------------- 鉴权与出口

def _require_pool_page(request: Request):
    """与 ``gateway/admin.py`` 既有管理页**同一道**闸门，一字不放宽。

    三道判据按序：IP 白名单（403）→ 未配口令（503）→ 未登录（302 到登录页）。
    顺序与既有页面一致：被白名单挡住的人连「后台是否配置过」都不该看出来。
    """
    admin.require_ip_whitelist(request)
    admin.check_rate_limit(f"admin-page:{admin.get_client_key(request)}", 60, 60)
    if not admin.get_admin_secrets():
        raise HTTPException(
            status_code=503,
            detail="Admin backend disabled: ADMIN_PASSWORD is not configured.",
        )
    if not admin.is_admin_authorized(request):
        return RedirectResponse(url=admin.admin_login_path(), status_code=302)
    return None


def pool_path() -> str:
    return f"/{api_prefix}{POOL_PATH}" if api_prefix else POOL_PATH


def pool_data_path() -> str:
    return f"/{api_prefix}{POOL_DATA_PATH}" if api_prefix else POOL_DATA_PATH


#: 页面上下文里的列元数据（模板与前端都用它，避免两处各写一份列清单）。
def columns_context() -> List[Dict[str, Any]]:
    return [
        {"key": key, "label": label, "required": required,
         "hidden": key in DEFAULT_HIDDEN_COLUMNS, "sortable": key in SORT_KEYS}
        for key, label, required in COLUMNS
    ]


def query_string(query: Dict[str, Any], **overrides) -> str:
    """由当前查询派生一个链接的查询串（排序 / 翻页 / 详情回跳共用）。

    空值不写进串里：``?plan=&tag=&q=`` 这种地址会把「没筛」渲染成「筛了空值」，
    运营者复制地址给别人时也读不出意图。
    """
    params: List[Tuple[str, str]] = []
    for key, value in query.items():
        if key in overrides:
            continue
        if value in ("", None):
            continue
        params.append((str(key), str(value)))
    for key, value in overrides.items():
        if value in ("", None):
            continue
        params.append((str(key), str(value)))
    return urlencode(params)


def _next_direction(key: str, query: Dict[str, Any]) -> str:
    """点一列时的下一个方向。

    当前就在按这一列排 → 反向（B3 步骤 10：「再点一次 → 断言反向」）；
    否则取这一列的默认方向（时间类倒序、账号类升序）。
    """
    if query.get("sort") == key:
        return "asc" if (query.get("dir") or "") == "desc" else "desc"
    return SORT_KEYS[key]


def _link_context(query: Dict[str, Any]) -> Dict[str, Any]:
    root = pool_path()
    prev_page = max(1, int(query.get("page") or 1) - 1)
    next_page = int(query.get("page") or 1) + 1
    return {
        "sort_hrefs": {
            key: f"{root}?{query_string(query, sort=key, dir=_next_direction(key, query), page=1)}"
            for key in SORT_KEYS
        },
        "prev_href": f"{root}?{query_string(query, page=prev_page)}",
        "next_href": f"{root}?{query_string(query, page=next_page)}",
    }


# --------------------------------------------------------------------------- 路由

async def routing_admin_pool_page(request: Request):
    """号池管理页（§4.2.2 列表 + §4.2.8 详情抽屉）。"""
    redirect = _require_pool_page(request)
    if redirect is not None:
        return redirect

    query = parse_query(request.query_params)
    payload, _page_rows = pool_view(query)
    now = payload["generated_at"]
    detail = account_detail(query.get("account"), now=now)

    return templates.TemplateResponse(
        "admin_pool.html",
        {
            "request": request,
            "api_prefix": api_prefix,
            "nav_active": "",
            "pool_root": pool_path(),
            "pool_data_path": pool_data_path(),
            "payload": payload,
            "query": query,
            "columns": columns_context(),
            "required_columns": REQUIRED_COLUMNS,
            "hidden_keys": set(DEFAULT_HIDDEN_COLUMNS),
            "hidden_storage_key": HIDDEN_STORAGE_KEY,
            "hidden_version_key": HIDDEN_VERSION_KEY,
            "column_version": COLUMN_VERSION,
            "page_sizes": PAGE_SIZES,
            "refresh_options": REFRESH_OPTIONS,
            "default_refresh_s": DEFAULT_REFRESH_S,
            "quiet_window_s": QUIET_WINDOW_S,
            "circuit_states": CIRCUIT_STATES,
            "circuit_shapes": {"CLOSED": "●", "OPEN": "⊗", "HALF_OPEN": "○"},
            "backoff_levels": BACKOFF_LEVELS,
            "detail": detail,
            "generated_at": fmt_clock(payload["generated_at"]),
            "return_to": f"{pool_path()}?{query_string(query)}",
            "close_detail_href": f"{pool_path()}?{query_string(query, account='')}",
            **_link_context(query),
        },
        headers={"Cache-Control": "no-store"},
    )


def _etag_for(payload: Dict[str, Any]) -> str:
    """内容指纹：**不含采样时刻**（``generated_at``）。

    采样时刻描述的是「服务端什么时候看的」，不是「看到了什么」——把它算进去，
    每次请求都会得到新 ETag，304 永远不会命中，条件请求就退化成了一句空话。
    反过来说，退避倒计时（``backoff_s`` / ``backoff_mmss``）**要**算进去：它确实
    在变，此时返回 200 才是诚实的。
    """
    stable = {key: value for key, value in payload.items() if key != "generated_at"}
    body = json.dumps(stable, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return 'W/"' + hashlib.sha256(body).hexdigest()[:32] + '"'


async def routing_admin_pool_data(request: Request):
    """lite DTO + ETag/304（§4.2.2 第 2 条）。

    自动刷新打这个接口：命中 304 时浏览器不重绘，页面只合并变化行。响应里不含
    内部定位键（``token``），只有 :func:`public_row` 的扁平字段。
    """
    admin.require_admin_auth(request)
    query = parse_query(request.query_params)
    payload, _page_rows = pool_view(query)
    etag = _etag_for(payload)
    headers = {"ETag": etag, "Cache-Control": "no-cache"}
    if (request.headers.get("if-none-match") or "").strip() == etag:
        return Response(status_code=304, headers=headers)
    body = json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return Response(content=body, media_type="application/json", headers=headers)


async def routing_admin_pool_edit(request: Request, anon_id: str):
    """编辑元数据（§4.2.5）：备注 / 分组 / 昵称 / 多值标签。

    三件事按序，缺一不可：
      1. 同一道管理闸门（未登录 401，白名单 403，未配口令 503）；
      2. CSRF 双提交校验；
      3. 字段白名单 —— **凭据本体不进写路径**，多给的键一律丢弃。
    """
    admin.require_admin_auth(request)
    form = await request.form()
    user_csrf.verify(request, form.get("csrf_token"))

    token = _token_for_anon(anon_id)
    if not token:
        raise HTTPException(status_code=404, detail="Account not found in the pool")

    fields: Dict[str, str] = {}
    for key in EDITABLE_FIELDS:
        if key not in form:
            continue
        value = str(form.get(key) or "").strip()[:FIELD_MAX_LEN]
        if value:
            fields[key] = value
        else:
            fields[key] = ""  # Explicitly clearing editable metadata is supported.

    if "tags" in form:
        tags = _parse_tags(str(form.get("tags") or ""))
        try:
            with _transaction() as conn:
                if not conn.execute("SELECT 1 FROM accounts WHERE token=?", (token,)).fetchone():
                    raise HTTPException(404, "账号已删除，请刷新")
                mapping = _tag_map(conn)
                for sibling in store.sibling_account_tokens(conn, token):
                    stable = conn.execute('SELECT account_id FROM accounts WHERE token=?', (sibling,)).fetchone()[0]
                    legacy = globals()['anon_id'](sibling)
                    mapping.pop(stable, None)
                    mapping.pop(legacy, None)
                if tags:
                    mapping[anon_id] = tags
                if fields:
                    _upsert(conn, token, fields)
                _put_meta(conn, TAGS_META_KEY, mapping)
            ok = True
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(503, "标签元数据不可用，修改未保存") from None
    else:
        ok = bool(store.annotate_account(token, **fields)) if fields else False
    audit.record(
        "pool.account.edit",
        actor="operator",
        subject=audit.subject_id(anon_id),
        ok=ok,
        detail={"count": 1, "fields": ",".join(sorted([*fields, *(["tags"] if "tags" in form else [])])) or "none"},
    )

    return RedirectResponse(url=_return_to(form.get("return_to"), anon_id), status_code=303)


def _return_to(raw, anon_id: str) -> str:
    """回跳目标只允许本页（防开放重定向）：必须是本后台的号池路径。"""
    root = pool_path()
    target = str(raw or "").strip()
    if not target.startswith(root) or "//" in target or "\\" in target:
        target = root
    if f"{DETAIL_PARAM}=" not in target:
        joiner = "&" if "?" in target else "?"
        target = f"{target}{joiner}{DETAIL_PARAM}={anon_id}"
    return target


# 路由：无条件挂载（未配 API_PREFIX 的部署也要能打开），配了前缀再加一份。
async def inventory_page(request: Request):
    from gateway.admin_inventory import page
    return await page(request)


async def inventory_data(request: Request):
    from gateway.admin_inventory import data
    return await data(request)


async def inventory_mutate(request: Request):
    from gateway.admin_inventory import mutate
    return await mutate(request)


async def inventory_result(request: Request, batch_id: str = ''):
    from gateway.admin_inventory import switch_result
    return await switch_result(request, batch_id)


def _mount(path_prefix: str) -> None:
    app.add_api_route(f"{path_prefix}{POOL_PATH}", inventory_page,
                      methods=["GET"], response_class=HTMLResponse)
    app.add_api_route(f"{path_prefix}{POOL_DATA_PATH}", inventory_data,
                      methods=["GET"])
    app.add_api_route(f"{path_prefix}/admin/pool/operate", inventory_mutate, methods=["POST"])
    app.add_api_route(f"{path_prefix}/admin/pool/switch-result", inventory_result, methods=["GET"])
    app.add_api_route(f"{path_prefix}{POOL_EDIT_PATH}", routing_admin_pool_edit,
                      methods=["POST"], response_class=HTMLResponse)


_mount("")
if api_prefix:
    _mount(f"/{api_prefix}")

# ------------------------------------------------------------------ W6-C/D/E
# All operational metadata uses the existing SQLite meta table; no second database.
import asyncio
import csv
import hmac
import io
import secrets
import threading
from contextlib import contextmanager
from fastapi import File, Form, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from utils import globals as app_globals
from utils import pool_import
from utils.antiban import cooldown

TRASH_META_KEY = "pool.trash.v1"
IDENTITY_META_KEY = "pool.identities.v1"
TASK_META_KEY = "pool.tasks.v1"
IDEMPOTENCY_META_KEY = "pool.import.idempotency.v1"
REFRESH_META_KEY = "pool.refresh.backoff.v1"
_previews: dict = {}
_idempotency: dict = {}
_tasks: dict = {}
_refresh_locks: dict = {}
_ops_lock = threading.RLock()
_probe_slots = threading.BoundedSemaphore(8)
_PROBE_TOTAL_TIMEOUT = 75
_proof_key = secrets.token_bytes(32)
_restore_evidence: dict = {}
_recovery_windows: dict = {}
_PREVIEW_TTL = 900
_CREDENTIAL_UPDATE_STALE_KEYS = frozenset({
    "maintenance", "token", "jwt_exp", "timestamp", "last_success_at",
    "last_error", "last_error_at", "fail_count",
})


def _text(value):
    return value if isinstance(value, str) else ""


def _write_guard(request, csrf_token):
    admin.require_admin_auth(request)
    user_csrf.verify(request, _text(csrf_token))


def _json_response(body):
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


@contextmanager
def _transaction():
    # store's convenience mutations swallow DB exceptions; destructive operations
    # need rollback and must never report success after a failed write.
    with store._WRITE_LOCK:
        conn = store._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()


def _meta(key, default, conn=None):
    if conn is None:
        raw = store.get_meta(key, strict=True)
    else:
        row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        raw = row[0] if row else None
    return json.loads(raw) if raw else default


def _put_meta(conn, key, value):
    conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, json.dumps(value, ensure_ascii=False)))


def _upsert(conn, token, fields):
    fields = {k: v for k, v in fields.items() if k in store.ACCOUNT_COLUMNS and k != "token" and v is not None}
    fields["updated_at"] = int(time.time())
    columns = list(fields)
    conn.execute("INSERT INTO accounts(token," + ",".join(columns) + ") VALUES(?"
                 + ",?" * len(columns) + ") ON CONFLICT(token) DO UPDATE SET "
                 + ",".join(k + "=excluded." + k for k in columns),
                 [token] + list(fields.values()))


def _public_import(parsed):
    items = [{k: pool_import.mask_secret(str(v)) if isinstance(v, str) else v
              for k, v in item.items() if not k.startswith("_") and k not in ("email", "user_id", "raw", "note")}
             for item in parsed["items"]]
    for index, item in enumerate(items, 1):
        item['index'] = index
        email = parsed['items'][index - 1].get('_email') or parsed['items'][index - 1].get('email')
        if email:
            item['name'] = pool_import.mask_secret(str(email))[:200]
        if item.get("account_id"):
            item["account_id"] = anon_id(item["account_id"])
    counts = {kind: sum(item["action"] == kind for item in items)
              for kind in ("created", "updated", "skipped", "failed")}
    counts["total"] = len(items)
    return {"items": items, "counts": counts, "buckets": parsed["buckets"],
            "warnings": list(dict.fromkeys(parsed["warnings"])),
            "errors": [i for i in items if i["action"] == "failed"]}


def _classify_import(parsed, conn=None):
    identities = _meta(IDENTITY_META_KEY, {}, conn)
    existing = []
    if conn is None:
        rows = store.list_accounts()
    else:
        columns = ("token", "real_email", "refresh_info", "account_id")
        rows = [dict(zip(columns, row)) for row in conn.execute(
            "SELECT token,real_email,refresh_info,account_id FROM accounts ORDER BY rowid")]
    for row in rows:
        extra, _ = pool_import.enrich_jwt(row["token"])
        ident = identities.get(anon_id(row["token"]), {})
        try:
            cached = json.loads(row.get("refresh_info") or "{}")
            credentials = cached.get("credential_set", {}) if isinstance(cached, dict) else {}
        except (TypeError, ValueError):
            credentials = {}
        if not isinstance(credentials, dict):
            credentials = {}
        # Old refresh rotations could leave the digest-indexed identity behind.
        # Use this account's current AT as the same parsing hint used at import;
        # live qualification and account/member conflict checks still apply.
        if not extra and credentials.get("access_token"):
            extra, _ = pool_import.enrich_jwt(credentials["access_token"])
        primary_kind = {"SessionToken": "session_token", "RefreshToken": "refresh_token",
                        "AccessToken": "access_token"}.get(pool_import.detect_token_type(row["token"]))
        if primary_kind:
            credentials[primary_kind] = row["token"]
        existing.append({"_stable_id": row["account_id"], "_token": row["token"], "_user_id": ident.get("user_id") or extra.get("user_id", ""),
                         "_account_id": ident.get("account_id") or extra.get("account_id", ""),
                         "_email": row.get("real_email") or extra.get("email", ""),
                         "_credential_set": credentials})
    seen = set()
    for item in parsed["items"]:
        if item["action"] == "failed":
            continue
        # Derived preview state is never treated as operator input on recheck.
        token = item["_token_input"]
        incoming = item["_credential_input"]
        item.update(_token=token, _credential_set=dict(incoming),
                    _kind=pool_import.detect_token_type(token), **item["_identity_input"])
        if token in seen:
            item.update(action="skipped", message="本批重复凭据")
            continue
        seen.add(token)
        keys = set(pool_import.identity_keys(item))
        pinned_id = item.get("_stable_target_id")
        if pinned_id:
            target = next((entry for entry in existing if entry.get("_stable_id") == pinned_id), None)
            if target is None:
                item.update(action="failed", message="预览中的账号已不存在，请重新预览")
                continue
        else:
            target = next((entry for entry in existing if entry["_token"] == token), None)
        if target is not None and pool_import.account_conflict(target, item):
            item.update(action="failed", message="凭据与已有账号身份冲突")
            continue
        if target is None:
            matches = [entry for entry in existing if keys.intersection(pool_import.identity_keys(entry))
                       and not pool_import.account_conflict(entry, item)]
            if len(matches) > 1:
                item.update(action="failed", message="凭据匹配多个账号，未自动合并")
                continue
            target = matches[0] if matches else None
        if target:
            current = target.get("_credential_set", {})
            baseline = item.get("_credential_baseline")
            if baseline is not None and any(
                    current.get(name) != baseline.get(name) and value != current.get(name)
                    for name, value in incoming.items()):
                item.update(action="failed", message="预览后凭据已变化，请重新预览")
                continue
            if target.get("_stable_id") and not pinned_id:
                item["_stable_target_id"] = target["_stable_id"]
                item["_credential_baseline"] = dict(current)
            bundle = {**current, **incoming}
            primary = pool_import.primary_credential(bundle, token)
            item.update(action="updated", message="更新已有账号", _existing=target["_token"],
                        _token=primary, _kind=pool_import.detect_token_type(primary), _credential_set=bundle,
                        _user_id=item.get("_user_id") or target.get("_user_id", ""),
                        _account_id=item.get("_account_id") or target.get("_account_id", ""))
            target.update({k: v for k, v in item.items()
                           if k in ("_token", "_email", "_account_id", "_user_id", "_credential_set") and v})
        else:
            item.update(action="created", message="新增账号", _existing="")
            existing.append(dict(item))
    return parsed


def _credential_update_text(content: str) -> Dict[str, Any]:
    """Parse one operator-supplied credential record without writing anything."""
    text = _text(content)
    if not text.strip():
        raise HTTPException(400, "请粘贴新的账号 JSON 或凭据文本")
    if len(text.encode("utf-8")) > pool_import.UPLOAD_MAX_BYTES:
        raise HTTPException(413, "凭据内容超过 4 MiB (4194304 bytes)")
    try:
        parsed = pool_import.parse_import_text(text, max_lines=1, limit_label="凭据内容")
    except (ValueError, RecursionError) as exc:
        raise HTTPException(400, str(exc) if isinstance(exc, ValueError) else "JSON 嵌套超过 64 层") from None
    if len(parsed.get("items") or []) != 1:
        raise HTTPException(400, "更新凭据一次只能提交一条账号记录")
    item = parsed["items"][0]
    if item.get("action") == "failed":
        raise HTTPException(400, item.get("message") or "无法识别凭据")
    return parsed


def _reset_rotated_runtime(old_token: str, new_token: str) -> None:
    """Drop old-generation admission evidence after a credential rotation.

    The durable account identity remains the same, but circuit/cooldown/error
    state belongs to the old credential generation and must not keep a newly
    supplied credential out of its automatic qualification probe.
    """
    circuit_identity = None
    try:
        circuit_identity = antiban_circuit.durable_state.key(new_token)
    except Exception:
        pass
    for bucket in (app_globals.refresh_map, app_globals.fp_map,
                   app_globals.antiban_dead_tokens,
                   antiban_circuit._account_circuits,
                   antiban_circuit._account_backoff_level,
                   cooldown._account_next_available):
        bucket.pop(old_token, None)
        bucket.pop(new_token, None)
        if circuit_identity:
            bucket.pop(circuit_identity, None)
    app_globals.error_token_list[:] = [
        value for value in app_globals.error_token_list
        if value not in (old_token, new_token)
    ]
    try:
        antiban_circuit._persist_dead()
    except Exception:
        # The durable account status and qualification queue are authoritative;
        # a stale derived dead-token file is harmless and will be rebuilt.
        pass


def _rotate_account_credentials(anon: str, content: str, *, preview=False, expected_version=None) -> Dict[str, Any]:
    """Replace one account's credential generation while preserving its identity.

    This is deliberately a fixed-target operation.  It reuses the same parser and
    identity conflict rules as batch import, but pins classification to the current
    stable ``account_id`` so a pasted credential can never silently become another
    pool row.  The returned payload contains only masked/public fields.
    """
    token = _token_for_anon(_text(anon))
    if not token:
        raise HTTPException(404, "账号不存在")
    current = store.get_account_snapshot(token=token)
    if not current or not current.get("account_id"):
        raise HTTPException(409, "账号身份不可核实，请刷新后重试")
    parsed = _credential_update_text(content)
    parsed["items"][0]["_stable_target_id"] = current["account_id"]
    old_anon = anon_id(current["token"])
    circuit_identity = None
    try:
        circuit_identity = antiban_circuit.durable_state.key(current["token"])
    except Exception:
        circuit_identity = None

    from utils import import_qualification

    with _ops_lock, _transaction() as conn:
        conn.row_factory = __import__("sqlite3").Row
        row = conn.execute("SELECT * FROM accounts WHERE account_id=?", (current["account_id"],)).fetchone()
        if row is None:
            raise HTTPException(409, "账号已变化，请刷新后重试")
        if expected_version is not None and str(row['credential_version']) != str(expected_version):
            raise HTTPException(409, '凭据版本已变化，请重新预览')
        old_token = str(row["token"] or "")
        if conn.execute("SELECT 1 FROM credential_leases WHERE account_id=?", (current["account_id"],)).fetchone():
            raise HTTPException(409, "凭据维护正在进行，请稍后再更新")

        # Reclassify against the transaction snapshot.  This validates workspace
        # and member identity, while the stable target prevents cross-account merge.
        parsed = _classify_import(parsed, conn)
        item = parsed["items"][0]
        if item.get("action") != "updated" or item.get("_existing") != old_token:
            raise HTTPException(409, "新凭据与当前账号身份不一致，未更新")
        incoming = item.get("_credential_set") or {}
        if not isinstance(incoming, dict) or not incoming:
            raise HTTPException(400, "凭据集合为空，请提交有效账号 JSON")
        new_token = str(item.get("_token") or "")
        if not new_token:
            raise HTTPException(400, "凭据主令牌为空")
        if new_token != old_token and conn.execute(
                "SELECT account_id FROM accounts WHERE token=?", (new_token,)).fetchone():
            raise HTTPException(409, "新凭据已属于其他号池账号，未更新")

        try:
            existing_info = json.loads(row["refresh_info"] or "{}")
        except (TypeError, ValueError):
            raise HTTPException(409, "当前账号刷新记录不可解析，未更新") from None
        if not isinstance(existing_info, dict):
            raise HTTPException(409, "当前账号刷新记录格式无效，未更新")
        existing_bundle = existing_info.get("credential_set") or {}
        if not isinstance(existing_bundle, dict):
            raise HTTPException(409, "当前账号凭据集合格式无效，未更新")
        bundle = {**existing_bundle, **incoming}
        primary_field = {"SessionToken": "session_token", "RefreshToken": "refresh_token",
                         "AccessToken": "access_token"}.get(item.get("_kind"))
        if primary_field:
            bundle[primary_field] = new_token
        if bundle == existing_bundle and new_token == old_token:
            raise HTTPException(409, "新凭据与当前凭据相同，未更新")

        if preview:
            from utils.seed_lifecycle import _account_occupancy
            return {'account_id': current['account_id'], 'version': row['credential_version'],
                    'identity': '匹配指定账号', 'kinds': sorted(incoming),
                    'occupied_seats': _account_occupancy(conn, old_token, '', int(time.time()))[0],
                    'preserved': '账号ID、用户、席位、订单与会话归属均保留；暂停和停用状态保持'}

        # Maintenance outcomes describe a credential generation.  Keep the
        # inventory bundle and operator metadata, but discard old stop/error facts.
        refresh_info = {key: value for key, value in existing_info.items()
                        if key not in _CREDENTIAL_UPDATE_STALE_KEYS}
        refresh_info["credential_set"] = bundle
        encoded = json.dumps(refresh_info, ensure_ascii=False)

        if new_token != old_token:
            # rename_account carries paid seats, conversations, reservations,
            # tags and stable account_id in one transaction.
            if not store.rename_account(old_token, new_token, connection=conn, refresh_info=encoded):
                raise HTTPException(409, "账号凭据目标冲突，未更新")
        else:
            conn.execute("UPDATE accounts SET refresh_info=? WHERE account_id=?",
                         (encoded, current["account_id"]))

        # A rotation invalidates all descriptive evidence and starts a fresh
        # admission generation.  Manual disable remains manual.
        status = "disabled" if str(row["status"] or "") == "disabled" else "unhealthy"
        conn.execute("""UPDATE accounts SET token_type=?, refresh_info=?, status=?,
            last_health_check=NULL, updated_at=?, credential_version=credential_version+?
            WHERE account_id=?""", (
                item.get("_kind") or "", encoded, status, int(time.time()),
                0 if new_token != old_token else 1, current["account_id"],
            ))
        # The stable-identity trigger already advanced a renamed row.  The
        # explicit increment above is only for an in-place bundle replacement.

        conn.execute("DELETE FROM account_probe_dimensions WHERE token IN (?,?)", (old_token, new_token))
        conn.execute("DELETE FROM meta WHERE key=?", ("pool.health.latest:" + current["account_id"],))
        conn.execute("DELETE FROM meta WHERE key=?", ("credential_repair.v1." + current["account_id"],))
        if circuit_identity and circuit_identity.startswith("protection:"):
            conn.execute("DELETE FROM meta WHERE key=?", ("antiban.v2.circuit." + circuit_identity,))

        import_qualification.migrate(conn)
        conn.execute("""UPDATE import_qualification_items SET state='superseded',
            reason='credential_changed', owner='', lease_until=0, next_retry_at=0
            WHERE account_id=? AND state!='superseded'""", (current["account_id"],))
        new_row = conn.execute("SELECT account_id,credential_version,token FROM accounts WHERE account_id=?",
                               (current["account_id"],)).fetchone()
        if new_row is None:
            raise HTTPException(409, "账号更新未完成，请刷新后重试")
        item["_qualification_identity"] = (new_row["account_id"], new_row["credential_version"])
        identities = _meta(IDENTITY_META_KEY, {}, conn)
        identities.pop(old_anon, None)
        identities[anon_id(new_row["token"])] = {
            "user_id": item.get("_user_id", ""),
            "account_id": item.get("_account_id", ""),
        }
        _put_meta(conn, IDENTITY_META_KEY, identities)
        batch_id = "credential-" + secrets.token_urlsafe(12)
        public = {"phase": "credential_update", "preview_id": batch_id, "batch_id": batch_id,
                  **_public_import(parsed)}
        import_qualification.enqueue(conn, batch_id, parsed, public, int(time.time()))

    new_token = str(new_row["token"])
    from utils import credential_maintenance
    new_account = store.get_account_snapshot(account_id=current["account_id"])
    if new_account:
        credential_maintenance.publish(new_account, old_token)
    _reset_rotated_runtime(old_token, new_token)
    app_globals.refresh_map[new_token] = json.loads(encoded)
    if new_token not in app_globals.token_list:
        app_globals.token_list.append(new_token)
    audit.record("pool.account.credential_update", subject=audit.subject_id(old_anon),
                 detail={"result": "accepted", "credential_kind": item.get("_kind") or "unknown"})
    return {"batch_id": batch_id, "old_anon_id": old_anon, "anon_id": anon_id(new_token),
            "token": new_token, "account_id": current["account_id"], "version": int(new_row["credential_version"]),
            "public": public}


async def update_account_credentials(request: Request, anon_id: str = Form(""),
                                     content: str = Form(""), csrf_token: str = Form(""),
                                     phase: str = Form("commit"), version: str = Form("")):
    _write_guard(request, csrf_token)
    if _text(phase) == 'preview':
        return _json_response(_rotate_account_credentials(anon_id, content, preview=True))
    outcome = _rotate_account_credentials(anon_id, content, expected_version=_text(version) or None)

    def event(name, body):
        return f"event: {name}\ndata: {json.dumps(body, ensure_ascii=False)}\n\n"

    async def stream():
        public = {"batch_id": outcome["batch_id"], "anon_id": outcome["anon_id"]}
        yield event("credential_update_start", public)
        yield event("content", {"text": "凭据已保存，正在重新检测身份、订阅与服务路径…"})
        try:
            result = await _test_result(outcome["token"])
        except asyncio.TimeoutError:
            result = {"result": "inconclusive", "reason": "timeout", "recovered": False}
        except Exception:
            result = {"result": "inconclusive", "reason": "upstream_error", "recovered": False}
        result = {**result, **public}
        if result.get("result") == "passed":
            antiban_protection.recover(outcome["token"])
        yield event("status", result)
        yield event("credential_update_complete", result)

    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


async def import_accounts(request: Request, phase: str = Form("preview"), content: str = Form(""),
                          file: Optional[UploadFile] = File(None), preview_id: str = Form(""),
                          idempotency_key: str = Form(""), csrf_token: str = Form("")):
    from utils import seed_lifecycle
    _write_guard(request, csrf_token)
    with _ops_lock:
        for key in list(_previews):
            if _previews[key]["expires"] < time.time():
                del _previews[key]
    if _text(phase) == "preview":
        text = _text(content)
        if file is not None and hasattr(file, "read"):
            ext = (file.filename or "").rsplit(".", 1)[-1].lower()
            if ext in ("xls", "xlsx"):
                raise HTTPException(400, "Excel/xlsx 暂不支持；未引入 openpyxl，请导出 txt/json/csv")
            if ext not in pool_import.TEXT_EXTENSIONS:
                raise HTTPException(400, "仅支持 txt/json/csv 文件")
            raw = await file.read(pool_import.UPLOAD_MAX_BYTES + 1)
            if len(raw) > pool_import.UPLOAD_MAX_BYTES:
                raise HTTPException(413, "文件超过 4 MiB (4194304 bytes)")
            try:
                text = raw.decode("utf-8-sig")
            except UnicodeDecodeError:
                raise HTTPException(400, "文件不是有效 UTF-8，请转换编码后重试")
        if len(text.encode("utf-8")) > pool_import.UPLOAD_MAX_BYTES:
            raise HTTPException(413, "内容超过 4 MiB (4194304 bytes)")
        try:
            parsed = pool_import.parse_import_text(text)
            if len(parsed["items"]) > 5000:
                raise ValueError(f"展开后共 {len(parsed['items'])} 条，超过上限 5000 条；一条都没有写入")
        except (ValueError, RecursionError) as exc:
            raise HTTPException(400, str(exc) if isinstance(exc, ValueError) else "JSON 嵌套超过 64 层")
        with _ops_lock:
            parsed = _classify_import(parsed)
            if len(_previews) >= 32:
                raise HTTPException(429, "待确认导入过多，请完成已有预览后重试")
            key = secrets.token_urlsafe(24)
            _previews[key] = {"parsed": parsed, "expires": time.time() + _PREVIEW_TTL,
                              "digest": hashlib.sha256(text.encode()).hexdigest()}
        return _json_response({"phase": "preview", "preview_id": key, **_public_import(parsed)})
    if _text(phase) != "commit":
        raise HTTPException(400, "phase 必须为 preview 或 commit")
    key, preview_key = _text(idempotency_key), _text(preview_id)
    if not key or len(key) > 128:
        raise HTTPException(400, "提交需要有效幂等键")
    with _ops_lock:
        preview = _previews.get(preview_key)
        saved = _meta(IDEMPOTENCY_META_KEY, {})
        previous = saved.get(key)
        if previous and (previous["preview_id"] == preview_key or
                         preview and previous["digest"] == preview["digest"]):
            return _json_response({**previous["response"], "idempotent_replay": True})
        if previous:
            raise HTTPException(409, "幂等键已用于其他导入内容")
        if not preview:
            raise HTTPException(410, "预览已过期，请重新预览")
        parsed = preview["parsed"]
        replacements = []
        imported_refresh = {}
        with _transaction() as conn:
            parsed = _classify_import(parsed, conn)
            identities = _meta(IDENTITY_META_KEY, {}, conn)
            tags = _tag_map(conn)
            for item in parsed["items"]:
                if item["action"] not in ("created", "updated"):
                    continue
                token, old = item["_token"], item.get("_existing")
                if old and old != token:
                    # Credential update is an identity-preserving rotation, not a
                    # new seat: all live bindings and conversation ownership follow.
                    seed_lifecycle.move_order_reservations(conn, old, token)
                    conn.execute("UPDATE accounts SET token=? WHERE token=?", (token, old))
                    conn.execute("UPDATE users SET current_account=? WHERE current_account=?", (token, old))
                    conn.execute("UPDATE conversations SET account=? WHERE account=?", (token, old))
                    conn.execute("UPDATE OR REPLACE account_probe_dimensions SET token=? WHERE token=?", (token, old))
                    if anon_id(old) in tags:
                        tags[anon_id(token)] = tags.pop(anon_id(old))
                    identities.pop(anon_id(old), None)
                    replacements.append((old, token))
                    imported_refresh.pop(old, None)
                fields = {"token_type": item["_kind"]}
                for source, dest in (("_email", "real_email"), ("_plan", "plan_type"), ("_note", "note")):
                    if dest == 'plan_type' and item['action'] == 'updated':
                        continue  # A self-reported reimport cannot change a live Seat's tier.
                    if item.get(source):
                        fields[dest] = item[source]
                if item["action"] == "created":
                    fields.update(status="unhealthy", created_at=int(time.time()))
                cached = conn.execute("SELECT refresh_info,credential_version FROM accounts WHERE token=?", (token,)).fetchone()
                try:
                    refresh_info = json.loads(cached[0] or "{}") if cached else {}
                except (TypeError, ValueError):
                    raise HTTPException(409, "已有刷新记录不可解析，导入未提交") from None
                if not isinstance(refresh_info, dict):
                    raise HTTPException(409, "已有刷新记录格式无效，导入未提交")
                credential_set = refresh_info.get("credential_set") or {}
                if not isinstance(credential_set, dict):
                    raise HTTPException(409, "已有凭据集合格式无效，导入未提交")
                credential_set = dict(credential_set)
                primary_field = {'SessionToken': 'session_token', 'RefreshToken': 'refresh_token',
                                 'AccessToken': 'access_token'}.get(item['_kind'])
                if cached and primary_field:
                    credential_set[primary_field] = token
                refresh_info["credential_set"] = {**credential_set, **item.get("_credential_set", {})}
                fields["refresh_info"] = json.dumps(refresh_info, ensure_ascii=False)
                imported_refresh[token] = refresh_info
                _upsert(conn, token, fields)
                if cached and credential_set != refresh_info['credential_set']:
                    conn.execute('UPDATE accounts SET credential_version=credential_version+1 WHERE token=?', (token,))
                item['_qualification_identity'] = conn.execute(
                    'SELECT account_id,credential_version FROM accounts WHERE token=?', (token,)).fetchone()
                identities[anon_id(token)] = {"user_id": item["_user_id"], "account_id": item["_account_id"]}
            result = {"phase": "commit", "preview_id": preview_key, "batch_id": preview_key, "idempotent_replay": False,
                      **_public_import(parsed)}
            from utils import import_qualification
            import_qualification.enqueue(conn, preview_key, parsed, result, int(time.time()))
            saved[key] = {"digest": preview["digest"], "preview_id": preview_key,
                          "response": result, "created_at": time.time()}
            saved = dict(sorted(saved.items(), key=lambda p: p[1]["created_at"])[-100:])
            _put_meta(conn, TAGS_META_KEY, tags)
            _put_meta(conn, IDENTITY_META_KEY, identities)
            _put_meta(conn, IDEMPOTENCY_META_KEY, saved)
        for old, new in replacements:
            # SQLite already carries durable proxy/fingerprint fields. Move their
            # runtime mirrors as one identity, preserving throttling and dead gates.
            for bucket in (app_globals.refresh_map, app_globals.fp_map, app_globals.antiban_dead_tokens,
                           antiban_circuit._account_circuits, antiban_circuit._account_backoff_level,
                           cooldown._account_next_available):
                if old in bucket:
                    bucket[new] = bucket.pop(old)
            for key in ("bindings", "account_meta"):
                bucket = app_globals.routing_config.get(key, {})
                if old in bucket:
                    bucket[new] = bucket.pop(old)
            for key in ("account_index", "account_preferred", "account_since"):
                bucket = app_globals.antiban_bucket.get(key, {})
                if old in bucket:
                    bucket[new] = bucket.pop(old)
            for bucket in app_globals.antiban_bucket.get("buckets", {}).values():
                if old in bucket.get("accounts", []):
                    bucket["accounts"] = [new if token == old else token for token in bucket["accounts"]]
            app_globals.token_list[:] = [new if t == old else t for t in app_globals.token_list]
            app_globals.error_token_list[:] = [new if t == old else t for t in app_globals.error_token_list]
            for entry in app_globals.seed_map.values():
                if isinstance(entry, dict) and entry.get("token") == old:
                    entry["token"] = new
        # Publish the private bundle only after the SQLite transaction committed.
        app_globals.refresh_map.update(imported_refresh)
        for item in parsed["items"]:
            if item["action"] in ("created", "updated") and store.get_account(item["_token"]) is not None and item["_token"] not in app_globals.token_list:
                app_globals.token_list.append(item["_token"])
        _idempotency[key] = result
        audit.record("pool.import", detail={"count": result["counts"]["total"], "source": "import"})
        return _json_response(result)


async def import_report(request: Request, preview_id: str = ""):
    admin.require_admin_auth(request)
    from utils import import_qualification
    if request.query_params.get('format') == 'json':
        if not preview_id:
            return _json_response({'batches': import_qualification.recent_batches()})
        result = import_qualification.batch_report(preview_id)
        if result is None:
            raise HTTPException(404, "导入批次不存在")
        return _json_response(result)
    durable = import_qualification.batch_report(preview_id)
    preview = _previews.get(preview_id)
    if durable is None and (not preview or preview["expires"] < time.time()):
        raise HTTPException(410, "预览已过期")
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["序号", "账号", "行号", "原文", "原因"])
    for index, item in enumerate((durable or preview['parsed'])["items"], 1):
        qualification = item.get('qualification', {})
        if item["action"] == "failed" or qualification.get('state') in ('rejected', 'retry_wait', 'superseded'):
            writer.writerow([index, _csv_safe(item.get('name', '')), item["line"], _csv_safe(pool_import.mask_secret(item.get("raw", ""))),
                             qualification.get('reason') or item["message"]])
    return _download(output.getvalue(), "csv", "pool-import-errors")


def _csv_safe(value):
    value = str(value or "")
    return "'" + value if value.lstrip().startswith(("=", "+", "-", "@", "\t", "\r")) else value


def _download(content, fmt, name="pool-export"):
    return Response(content, media_type="text/csv; charset=utf-8" if fmt == "csv" else "application/json",
                    headers={"Content-Disposition": f'attachment; filename="{name}.{fmt}"',
                             "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"})


def _selected_tokens(ids="", filters="", allow_all=False):
    if _text(filters):
        try:
            params = json.loads(filters)
            if not isinstance(params, dict) or any(not isinstance(v, str) for v in params.values()):
                raise ValueError()
        except (ValueError, TypeError):
            raise HTTPException(400, "筛选条件格式错误")
        from gateway.admin_inventory import view
        selected = view(params)['all_ids']
        return [_token_for_anon(value) for value in selected]
    if _text(ids):
        tokens = []
        for value in dict.fromkeys(ids.split(",")):
            token = _token_for_anon(value.strip())
            if not token:
                raise HTTPException(404, "所选账号已变化，请刷新列表")
            tokens.append(token)
        return tokens
    if allow_all:
        from gateway.admin_inventory import view
        return [_token_for_anon(value) for value in view({})['all_ids']]
    raise HTTPException(400, "请先选择账号")


def _export(tokens, fmt, credentials=False, include_proxies=False, scope="all"):
    if fmt not in ("json", "csv"):
        raise HTTPException(400, "格式必须为 json 或 csv")
    rows = []
    for token in tokens:
        account = store.get_account(token)
        if account is None:
            raise HTTPException(409, "导出范围已变化，请重试")
        row = {"anon_id": anon_id(token), "plan_type": account.get("plan_type"),
               "status": account.get("status"), "group_name": account.get("group_name") or "",
               "note": account.get("note") or "", "nickname": account.get("nickname") or ""}
        if credentials:
            row.update(token=token, real_email=account.get("real_email") or "")
            if include_proxies:
                row.update(proxy_url=fleet_health._resolve_proxy(token) or "", proxy_name=account.get("proxy_name") or "")
        else:
            row = {k: pool_import.mask_secret(v.replace(token, "[redacted]")) if isinstance(v, str) else v for k, v in row.items()}
        rows.append(row)
    audit.record("pool.export", detail={"count": len(rows), "source": "credentials" if credentials else "masked",
                                        "outcome": "with_proxy" if include_proxies else "without_proxy", "status": scope})
    if fmt == "json":
        return _download(json.dumps({"accounts": rows}, ensure_ascii=False, indent=2), fmt)
    output = io.StringIO()
    if rows:
        writer = csv.DictWriter(output, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows({k: _csv_safe(v) for k, v in row.items()} for row in rows)
    return _download(output.getvalue(), fmt)


async def export_accounts(request: Request):
    admin.require_admin_auth(request)
    mode = request.query_params.get("mode", "masked")
    if mode not in ("masked", "filtered"):
        raise HTTPException(400, "含凭据导出需要二次验证")
    tokens = _selected_tokens(filters=json.dumps(dict(request.query_params)) if mode == "filtered" else "", allow_all=True)
    return _export(tokens, request.query_params.get("fmt", "json"), scope="filtered" if mode == "filtered" else "all")


def _stepup(password):
    if not admin.admin_password or not hmac.compare_digest(_text(password).encode(), admin.admin_password.encode()):
        raise HTTPException(403, "管理员身份验证失败")


async def export_credentials(request: Request, password: str = Form(""), count: str = Form(""),
                             fmt: str = Form("json"), csrf_token: str = Form(""),
                             include_proxies: str = Form(""), filters: str = Form("")):
    _write_guard(request, csrf_token)
    admin.check_rate_limit(f"pool-stepup:{admin.get_client_key(request)}", 10, 300)
    _stepup(password)
    tokens = _selected_tokens(filters=_text(filters), allow_all=True)
    if _text(count) != str(len(tokens)):
        raise HTTPException(400, f"请输入 {len(tokens)} 条以确认导出")
    return _export(tokens, _text(fmt) or "json", True, _text(include_proxies) in ("1", "true", "on"),
                   scope="filtered" if _text(filters) else "all")


async def reveal_account(request: Request, anon_id: str = Form(""), password: str = Form(""),
                         csrf_token: str = Form("")):
    _write_guard(request, csrf_token)
    admin.check_rate_limit(f"pool-stepup:{admin.get_client_key(request)}", 10, 300)
    _stepup(password)
    token = _token_for_anon(_text(anon_id))
    if not token:
        raise HTTPException(404, "账号不存在")
    audit.record("pool.reveal", subject=audit.subject_id(anon_id), detail={"count": 1})
    return _json_response({"token": token})


def _trash(conn):
    entries = _meta(TRASH_META_KEY, [], conn)
    entries = [e for e in entries if e["expires_at"] > time.time()]
    _put_meta(conn, TRASH_META_KEY, entries)
    return entries


def _soft_delete_one(token, reason=""):
    from utils.seed_lifecycle import _account_has_open_trial, _account_occupancy
    with _ops_lock, _transaction() as conn:
        count, _ = _account_occupancy(conn, token, "", int(time.time()))
        if count:
            raise HTTPException(409, f"该账号仍占用 {count} 个席位；请先迁移或解绑")
        if _account_has_open_trial(conn, token):
            raise HTTPException(409, "该账号仍有在途试用；请等待完成后再删除")
        from utils.pool_inventory import retirement_blocker
        blocker = retirement_blocker(conn, token, int(time.time()))
        if blocker:
            raise HTTPException(409, blocker)
        siblings = store.sibling_account_tokens(conn, token)
        conn.row_factory = __import__("sqlite3").Row
        row = conn.execute("SELECT * FROM accounts WHERE token=?", (token,)).fetchone()
        if row is None:
            raise HTTPException(404, "账号不存在")
        entries = _trash(conn)
        tags = _tag_map(conn)
        for sibling in siblings:
            saved = conn.execute('SELECT * FROM accounts WHERE token=?', (sibling,)).fetchone()
            saved_tags = list(dict.fromkeys(tags.pop(anon_id(sibling), []) + tags.pop(saved['account_id'], [])))
            entries.append({"anon_id": anon_id(sibling), "token": sibling, "account": dict(saved), "tags": saved_tags,
                            "reason": pool_import.mask_secret(reason)[:200], "deleted_at": int(time.time()), "expires_at": int(time.time()) + 7 * 86400})
            conn.execute('DELETE FROM accounts WHERE token=?', (sibling,))
            conn.execute('DELETE FROM account_probe_dimensions WHERE token=?', (sibling,))
        _put_meta(conn, TAGS_META_KEY, tags)
        _put_meta(conn, TRASH_META_KEY, entries)
    app_globals.token_list[:] = [t for t in app_globals.token_list if t not in siblings]
    app_globals.error_token_list[:] = [t for t in app_globals.error_token_list if t not in siblings]
    for sibling in siblings:
        app_globals.refresh_map.pop(sibling, None)
    audit.record("pool.delete", subject=audit.subject_id(anon_id(token)), detail={"count": 1, "reason": pool_import.mask_secret(reason)[:200]})
    return {"anon_id": anon_id(token), "ok": True}


async def delete_account(request: Request, anon_id: str = Form(""), reason: str = Form(""),
                         confirm: str = Form(""), csrf_token: str = Form("")):
    _write_guard(request, csrf_token)
    if _text(confirm) != "1" or not _text(reason).strip():
        raise HTTPException(400, "删除需要确认数量 1 并填写原因")
    token = _token_for_anon(_text(anon_id))
    if not token:
        raise HTTPException(404, "账号不存在")
    return _json_response(_soft_delete_one(token, reason=reason))


def purge_expired_trash():
    """Called by the periodic job as well as trash reads: expiry needs no UI visit."""
    with _ops_lock, _transaction() as conn:
        _trash(conn)


async def trash_accounts(request: Request):
    admin.require_admin_auth(request)
    with _ops_lock, _transaction() as conn:
        entries = _trash(conn)
    return _json_response({"retention_days": 7, "items": [
        {"anon_id": e["anon_id"], "deleted_at": e["deleted_at"], "expires_at": e["expires_at"],
         "reason": e.get("reason", "旧记录未提供原因"), "plan": e["account"].get("plan_type") or "unknown"} for e in entries]})


async def restore_trash(request: Request, anon_id: str = Form(""), csrf_token: str = Form("")):
    _write_guard(request, csrf_token)
    with _ops_lock, _transaction() as conn:
        entries = _trash(conn)
        entry = next((e for e in entries if e["anon_id"] == anon_id), None)
        if not entry:
            raise HTTPException(410, "回收记录已过期或不存在")
        token = entry["token"]
        if conn.execute("SELECT 1 FROM accounts WHERE token=?", (token,)).fetchone():
            raise HTTPException(409, "账号已存在，请刷新")
        tags = _tag_map(conn)
        if entry.get("tags"):
            tags[anon_id] = entry["tags"]
        _put_meta(conn, TAGS_META_KEY, tags)
        _upsert(conn, token, entry["account"])
        saved_id = entry['account'].get('account_id')
        if saved_id:
            if conn.execute('SELECT 1 FROM accounts WHERE account_id=? AND token!=?', (saved_id, token)).fetchone():
                raise HTTPException(409, '账号身份已存在，请核实后再恢复')
            conn.execute('UPDATE accounts SET account_id=?,credential_version=? WHERE token=?',
                         (saved_id, entry['account'].get('credential_version', 1), token))
            from utils import pool_inventory
            controls = pool_inventory._controls(conn)
            state = controls.setdefault(saved_id, {})
            state.update(paused=True, archived=False, last_action='unarchive', updated_at=int(time.time()))
            _put_meta(conn, pool_inventory.CONTROL_KEY, controls)
            from utils import import_qualification
            import_qualification.migrate(conn)
            conn.execute("UPDATE import_qualification_items SET state='pending',reason='verification_pending',"
                         "attempts=0,owner='',lease_until=0,next_retry_at=0 WHERE rowid=("
                         'SELECT MAX(rowid) FROM import_qualification_items WHERE account_id=?)', (saved_id,))
        _put_meta(conn, TRASH_META_KEY, [e for e in entries if e is not entry])
    if token not in app_globals.token_list:
        app_globals.token_list.append(token)
    if entry["account"].get("status") in ("unhealthy", "dead") and token not in app_globals.error_token_list:
        app_globals.error_token_list.append(token)
    if entry["account"].get("refresh_info"):
        app_globals.refresh_map[token] = json.loads(entry["account"]["refresh_info"])
    audit.record("pool.trash.restore", subject=audit.subject_id(anon_id), detail={"count": 1})
    return _json_response({"ok": True, "anon_id": anon_id})


async def batch_preview(request: Request, ids: str = Form(""), filters: str = Form(""),
                        action: str = Form(""), purpose: str = Form(""), csrf_token: str = Form("")):
    _write_guard(request, csrf_token)
    from utils import pool_inventory, promotion_pool
    from utils.seed_lifecycle import _account_occupancy
    tokens = _selected_tokens(_text(ids), _text(filters))
    items, occupied = [], 0
    with _transaction() as conn, store.account_identity_snapshot(conn):
        for token in tokens:
            row = conn.execute('SELECT account_id FROM accounts WHERE token=?', (token,)).fetchone()
            occupied += _account_occupancy(conn, token, "", int(time.time()))[0]
            item = {'account_id': row[0], 'eligible': True, 'reason': ''}
            try:
                if _text(action) == 'purpose':
                    _, current = promotion_pool._validate_change(conn, row[0], _text(purpose), int(time.time()))
                    item['expected_purpose'] = current
                elif _text(action) == 'delete':
                    blocker = pool_inventory.retirement_blocker(conn, token, int(time.time()))
                    if blocker:
                        raise ValueError(blocker)
            except ValueError as exc:
                item.update(eligible=False, reason=str(exc))
            items.append(item)
        impact = []
        if _text(action) == 'purpose':
            from utils.antiban import state
            with state.read_snapshot(conn):
                inventory = pool_inventory.on_conn(conn, int(time.time()))
            selected = {item['account_id'] for item in items if item['eligible']}
            changed = [r for r in inventory['rows'] if r['operation_id'] in selected
                       and not r['archived'] and r['pool_purpose'] != _text(purpose)]
            for supply in inventory['supply']:
                affected = [r for r in changed if r['tier'] == supply['tier']]
                delta = len(affected) * (1 if _text(purpose) == 'paid' else -1)
                impact.append({'tier': supply['tier'],
                    'paid_before': supply['paid'], 'paid_after': supply['paid'] + delta,
                    'benefits_before': supply['benefits'], 'benefits_after': supply['benefits'] - delta,
                    'removed_sellable': sum(r['vacant'] for r in affected) if delta < 0 else 0})
    return _json_response({'count': len(tokens), 'active_seats': occupied, 'occupied_seats': occupied,
                           'items': items, 'impact': impact})


def _save_tasks():
    with _transaction() as conn:
        saved = _meta(TASK_META_KEY, {}, conn)
        saved.update(_tasks)
        saved = dict(sorted(saved.items(), key=lambda p: p[1]["created_at"])[-32:])
        _put_meta(conn, TASK_META_KEY, saved)


def _task(task_id):
    task = _tasks.get(task_id)
    if task is None:
        task = _meta(TASK_META_KEY, {}).get(task_id)
        if task and task["status"] in ("queued", "running"):
            task = {**task, "status": "failed", "reason": "server_restarted"}
    if task is None:
        raise HTTPException(404, "任务不存在")
    return task


def _new_task(action, tokens, reason="", group_name="", *, idempotency_key="", request_digest="", tags=None, purpose="", expected=None):
    targets = [(token, (store.get_account_snapshot(token=token) or {}).get('account_id')) for token in tokens]
    with _ops_lock:
        if sum(t["status"] in ("queued", "running") for t in _tasks.values()) >= 8:
            raise HTTPException(429, "后台任务繁忙，请稍后重试")
        finished = sorted((k for k, t in _tasks.items() if t["status"] not in ("queued", "running")),
                          key=lambda k: _tasks[k]["created_at"])
        for old in finished[:max(0, len(_tasks) - 31)]:
            _tasks.pop(old, None)
        task_id = "pt-" + secrets.token_hex(12)
        task = {"task_id": task_id, "id": task_id, "action": action, "status": "queued", "total": len(tokens),
                "done": 0, "results": [], "created_at": time.time(), "concurrency_limit": min(8, len(tokens)) if action == "test" else 1,
                "idempotency_key": idempotency_key, "request_digest": request_digest,
                "target_account_id": targets[0][1] if action == "test" and len(targets) == 1 else None}
        _tasks[task_id] = task
        _save_tasks()

    def run():
        try:
            with _ops_lock:
                if task["status"] == "cancelled":
                    return
                task["status"] = "running"
                _save_tasks()
            async def test_all():
                pending = iter(targets)
                async def worker():
                    for old_token, account_id in pending:
                        with _ops_lock:
                            if task['status'] == 'cancelled':
                                return
                        current = store.get_account_snapshot(account_id=account_id) if account_id else None
                        try:
                            result = await _test_result(current['token'] if current else old_token)
                        except Exception:
                            result = {'ok': False, 'reason': 'internal_error'}
                        with _ops_lock:
                            task['done'] += 1
                            task['results'].append({'anon_id': account_id or anon_id(old_token), **result})
                            _save_tasks()
                await asyncio.gather(*(worker() for _ in range(8)))

            if action == 'test':
                asyncio.run(test_all())
            for old_token, account_id in ([] if action == 'test' else targets):
                current = store.get_account_snapshot(account_id=account_id) if account_id else None
                token = current['token'] if current else old_token
                with _ops_lock:
                    if task["status"] == "cancelled":
                        break
                try:
                    if action == "delete":
                        result = _soft_delete_one(token, reason=reason)
                    elif action in ("pause", "resume"):
                        from utils import pool_inventory
                        pool_inventory.control(account_id, action)
                        result = {"ok": True}
                    elif action == 'purpose':
                        from utils import promotion_pool
                        result = promotion_pool.set_purpose(account_id, purpose, expected_purpose=(expected or {}).get(account_id))
                        result['ok'] = True
                    elif action == 'tags':
                        with _transaction() as conn:
                            if not conn.execute('SELECT 1 FROM accounts WHERE token=?', (token,)).fetchone():
                                raise HTTPException(404, '账号不存在')
                            mapping = _tag_map(conn)
                            for sibling in store.sibling_account_tokens(conn, token):
                                sibling_id = conn.execute('SELECT account_id FROM accounts WHERE token=?', (sibling,)).fetchone()[0]
                                mapping.pop(anon_id(sibling), None)
                                mapping.pop(sibling_id, None)
                                if tags:
                                    mapping[sibling_id] = tags
                            _put_meta(conn, TAGS_META_KEY, mapping)
                        result = {'ok': True}
                    elif action == "group":
                        with _transaction() as conn:
                            if not conn.execute("SELECT 1 FROM accounts WHERE token=?", (token,)).fetchone():
                                raise HTTPException(404, "账号不存在")
                            _upsert(conn, token, {"group_name": group_name})
                        result = {"ok": True}
                    else:
                        result = asyncio.run(_refresh_serialized(token))
                except HTTPException as exc:
                    result = {"ok": False, "reason": "occupied_seats" if exc.status_code == 409 else "account_changed"}
                except ValueError as exc:
                    result = {"ok": False, "reason": str(exc)}
                except Exception:
                    result = {"ok": False, "reason": "internal_error"}
                with _ops_lock:
                    task["done"] += 1
                    task["results"].append({**result, "anon_id": account_id or anon_id(token)})
                    _save_tasks()
            with _ops_lock:
                if task["status"] != "cancelled":
                    task["status"] = "completed"
                _save_tasks()
            audit.record("pool.batch." + action, detail={"count": task["done"], "status": task["status"]})
        except Exception as exc:
            with _ops_lock:
                task["status"] = "failed"
                task["reason"] = "storage_error"
            logger.error(f"[pool] task failed type={type(exc).__name__}")
    threading.Thread(target=run, daemon=True, name=task_id).start()
    return _json_response(dict(task))


async def batch_accounts(request: Request, action: str = Form(""), ids: str = Form(""), filters: str = Form(""),
                         confirm: str = Form(""), reason: str = Form(""), group_name: str = Form(""),
                         csrf_token: str = Form(""), idempotency_key: str = Form(""),
                         tags: str = Form(""), purpose: str = Form(""), expected: str = Form("")):
    _write_guard(request, csrf_token)
    if action not in ("delete", "group", "refresh", "test", "pause", "resume", "tags", "purpose"):
        raise HTTPException(400, "未知批量操作")
    tag_values = _parse_tags(_text(tags)) if action == 'tags' else None
    purpose = _text(purpose)
    try:
        expected_values = json.loads(_text(expected) or '{}')
    except ValueError:
        raise HTTPException(400, '请先核对用途预览') from None
    if not isinstance(expected_values, dict):
        raise HTTPException(400, '请先核对用途预览')
    key = _text(idempotency_key)
    if len(key) > 128:
        raise HTTPException(400, "幂等键过长")
    digest = hashlib.sha256(json.dumps([action, _text(ids), _text(filters), _text(reason), _text(group_name), tag_values, purpose, expected_values], ensure_ascii=False).encode()).hexdigest()
    with _ops_lock:
        saved = {**_meta(TASK_META_KEY, {}), **_tasks}
        previous = next((t for t in saved.values() if key and t.get('idempotency_key') == key), None)
        if previous:
            if previous.get('request_digest') != digest:
                raise HTTPException(409, "幂等键已用于其他批量操作")
            return _json_response(dict(_task(previous['task_id'])))
        tokens = _selected_tokens(_text(ids), _text(filters))
        if action == 'purpose':
            current_ids = [(store.get_account_snapshot(token=token) or {}).get('account_id') for token in tokens]
            if purpose not in ('paid', 'benefits') or any(expected_values.get(aid) not in ('paid', 'benefits') for aid in current_ids):
                raise HTTPException(400, '请先预览并确认每个账号的当前用途')
        if action == 'tags' and not tag_values and _text(confirm) != str(len(tokens)):
            raise HTTPException(400, f'清空标签需输入数量 {len(tokens)}')
        if action == "delete" and (_text(confirm) != str(len(tokens)) or not _text(reason).strip()):
            raise HTTPException(400, f"请输入数量 {len(tokens)} 并填写删除原因")
        if action == "group" and not _text(group_name).strip() and _text(confirm) != str(len(tokens)):
            raise HTTPException(400, f"清空分组需输入数量 {len(tokens)}")
        return _new_task(action, tokens, _text(reason), _text(group_name).strip()[:FIELD_MAX_LEN],
                         idempotency_key=key, request_digest=digest, tags=tag_values, purpose=purpose, expected=expected_values)


async def list_tasks(request: Request):
    admin.require_admin_auth(request)
    with _ops_lock:
        saved = {**_meta(TASK_META_KEY, {}), **_tasks}
        items = [_task(key) for key in saved]
        fields = ('task_id', 'action', 'status', 'total', 'done', 'created_at')
        return _json_response({'items': [{k: task[k] for k in fields} for task in
                                        sorted(items, key=lambda t: t['created_at'], reverse=True)]})


async def get_task(request: Request, task_id: str):
    admin.require_admin_auth(request)
    with _ops_lock:
        return _json_response(dict(_task(task_id)))


async def cancel_task(request: Request, task_id: str, csrf_token: str = Form("")):
    _write_guard(request, csrf_token)
    with _ops_lock:
        task = _task(task_id)
        if task["status"] in ("queued", "running"):
            task["status"] = "cancelled"
            _tasks[task_id] = task
            _save_tasks()
        return _json_response({"ok": True, **task})


_TEST_REASONS = {"ok", "invalid_credential", "model_unavailable", "rate_limited", "timeout",
                 "incompatible", "upstream_error", "unknown", "recovering", "network_error",
                 "upstream_challenge", "upstream_5xx", "proxy_unavailable", "internal_error"}


def classify_test_reason(reason):
    return "passed" if reason == "ok" else "failed" if reason in ("invalid_credential", "model_unavailable") else "inconclusive"


def _test_reason(reason):
    if reason in _TEST_REASONS:
        return reason
    if reason in ("auth_failed", "token_malformed", "token_expired", "identity_mismatch", "unauthorized",
                  "session_unauthenticated", "session_identity_mismatch"):
        return "invalid_credential"
    if reason in ("network_error", "internal_error", "upstream_5xx", "service_path_failed"):
        return "upstream_error"
    if reason in ("not_json", "endpoint_unsupported", "identity_unverifiable", "no_base_url"):
        return "incompatible"
    return "unknown"


async def _probe_account(token, bypass_admission=True):
    # Manual probes deliberately use diagnostic exchange rather than verify_token.
    access, reason = await fleet_health._diagnose(token)
    if reason:
        reason = _test_reason(reason)
        return classify_test_reason(reason), reason
    reason, identity = fleet_health._identity_of(access)
    if reason:
        reason = _test_reason(reason)
        return classify_test_reason(reason), reason
    candidates = fleet_health._proxy_candidates(token)
    if not candidates:
        return "inconclusive", "proxy_unavailable"
    last = ("inconclusive", "upstream_error")
    for index, proxy_url in enumerate(candidates):
        transport = fleet_health._ProbeTransport(proxy_url)
        try:
            try:
                _, raw_reason = await asyncio.wait_for(fleet_health._probe_dimensions(
                    token, access, identity, transport, False, int(time.time())),
                    timeout=fleet_health.PROXY_ATTEMPT_TIMEOUT)
            except asyncio.TimeoutError:
                last = ("inconclusive", "network_error")
                logger.info(f"[pool] diagnostic account={anon_id(token)} exit_attempt={index + 1} reason=network_error")
                continue
            reason = _test_reason(raw_reason)
            dimensions = fleet_health.get_last_dimensions(token).get("dimensions", {})
            # Identity and service must be observed. Optional quota metadata does not
            # invalidate a successful service probe (fleet_health's same boundary).
            if reason == "ok" and any(
                    isinstance(dim, dict) and dim.get("status") in ("unknown", "not_probed")
                    for key, dim in dimensions.items() if key in ("credential", "service")):
                reason = "unknown"
            if reason == "unknown":
                retry_reason = fleet_health._proxy_retry_reason(fleet_health.get_last_dimensions(token), raw_reason)
                if retry_reason:
                    reason = _test_reason(retry_reason)
            last = (classify_test_reason(reason), reason)
            logger.info(f"[pool] diagnostic account={anon_id(token)} exit_attempt={index + 1} reason={reason}")
            if (index < len(candidates) - 1
                    and fleet_health._dimensions_need_proxy_retry(
                        fleet_health.get_last_dimensions(token), raw_reason)):
                continue
            if index > 0 and raw_reason in (fleet_health.REASON_OK, fleet_health.REASON_RECOVERING):
                await fleet_health._persist_successful_proxy(token, proxy_url)
            return last
        finally:
            await transport.release()
    return last


def make_restore_proof(account, cooldown, version, generation, target):
    data = json.dumps([account, cooldown, version, generation, target], separators=(",", ":"), sort_keys=True).encode()
    return hmac.new(_proof_key, data, hashlib.sha256).hexdigest()


def verify_restore_proof(proof, account, cooldown, version, generation, target):
    expected = make_restore_proof(account, cooldown, version, generation, target)
    return hmac.compare_digest(_text(proof), expected)


def _restore_state(token):
    row = store.get_account(token)
    if not row:
        return None
    try:
        proxy = fleet_health._resolve_proxy(token)
    except HTTPException:
        # A blocked sticky exit must not prevent the diagnostic from trying
        # other candidates. Keep the stored binding in the recovery fingerprint.
        proxy = row.get("proxy_url")
    # Resolving an unbound account may persist its first route. The proof must
    # fingerprint that resulting row, not the pre-assignment snapshot.
    row = store.get_account(token)
    if not row:
        return None
    rec = antiban_circuit._circuit_for(token)
    generation = [rec.opened_at, rec.halfopen_at, list(rec.error_ts), rec.last_error_kind,
                  rec.state.value, rec.probe_succeeded_at] if rec else []
    dead_state = (app_globals.antiban_dead_tokens.get(token)
                  if hasattr(app_globals.antiban_dead_tokens, "get")
                  else token in app_globals.antiban_dead_tokens)
    target = hashlib.sha256(json.dumps([proxy,
        getattr(configs, "chatgpt_base_url", ""), row.get("status"), row.get("refresh_info"),
        app_globals.refresh_map.get(token), token in app_globals.error_token_list,
        dead_state], sort_keys=True).encode()).hexdigest()
    return {"cooldown": cooldown.get_next_available(token), "version": hashlib.sha256(json.dumps(row, sort_keys=True).encode()).hexdigest(),
            "generation": generation, "target": target}


def _recover(token, proof):
    with _ops_lock, antiban_circuit._state_lock:
        state = _restore_state(token)
        evidence = _restore_evidence.get(anon_id(token))
        row = store.get_account(token)
        if not state or not evidence or time.time() - evidence["at"] > 300 or not row or row.get("status") == "disabled" \
                or not verify_restore_proof(proof, anon_id(token), **state) or not hmac.compare_digest(evidence["proof"], proof):
            raise HTTPException(409, "状态已变化，请重新测试后再决定")
        restricted = (row.get("status") in fleet_health._RECOVERABLE_STATUSES or
                      token in app_globals.error_token_list or antiban_circuit.is_token_dead(token))
        if restricted:
            signature = hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
            window = _recovery_windows.get(token)
            if window is None or window["signature"] != signature:
                _recovery_windows[token] = {"signature": signature, "since": time.time()}
                return False
            if time.time() - window["since"] < fleet_health._RECOVERY_DWELL_SECONDS:
                return False
        # Keep the account algorithm's OPEN -> HALF_OPEN -> CLOSED dwell. A manual
        # diagnostic is evidence, not permission to erase a live cooldown.
        circuit_state = antiban_circuit.maybe_open_halfopen(token)
        if circuit_state is antiban_circuit.CircuitState.OPEN:
            return False
        if circuit_state is antiban_circuit.CircuitState.HALF_OPEN:
            antiban_circuit.handle_response_success(token)
            antiban_circuit.maybe_open_halfopen(token)
            if antiban_circuit.circuit_state(token) is not antiban_circuit.CircuitState.CLOSED:
                return False
        if not store.apply_health_probe(token, row.get("status"), "healthy", int(time.time())):
            raise HTTPException(409, "状态已变化，请重新测试后再决定")
        # A successful authenticated probe may have used a different healthy
        # exit after the previous one returned a Cloudflare challenge.  Once
        # the durable health write wins, release that exit-scoped manual gate;
        # otherwise the account remains unroutable despite the fresh evidence.
        antiban_protection.recover(token)
        app_globals.clear_error_token(token)
        antiban_circuit.revive_token(token)
        _restore_evidence.pop(anon_id(token), None)
        _recovery_windows.pop(token, None)
        return True


async def _test_result(token):
    acquired = False
    try:
        async with asyncio.timeout(_PROBE_TOTAL_TIMEOUT):
            while not _probe_slots.acquire(blocking=False):
                await asyncio.sleep(.05)
            acquired = True
            return await _test_result_claimed(token)
    except asyncio.TimeoutError:
        return {"result": "inconclusive", "reason": "timeout", "recovered": False}
    except Exception as exc:
        logger.warning(f"[pool] diagnostic failed account={anon_id(token)} type={type(exc).__name__}")
        return {"result": "inconclusive", "reason": "internal_error", "recovered": False}
    finally:
        if acquired:
            _probe_slots.release()


async def _test_result_claimed(token):
    from utils import pool_inventory, import_qualification
    account, checked_at = store.get_account_snapshot(token=token), int(time.time())
    if account:
        qualification = await import_qualification.recheck_account(account['account_id'])
        if qualification is not None:
            passed = qualification['state'] == 'qualified'
            response = {'result': 'passed' if passed else 'failed',
                        'reason': 'ok' if passed else qualification['reason'], 'recovered': passed}
            current = store.get_account_snapshot(account_id=account['account_id'])
            if passed and current:
                # Publish the same credential/service evidence as a regular probe.
                await _persist_manual_success_evidence(current, checked_at)
            pool_inventory.record_diagnostic(current, response, checked_at)
            return response
    state = _restore_state(token)
    if state is None:
        return {"result": "inconclusive", "reason": "unknown", "recovered": False}
    proof = make_restore_proof(anon_id(token), **state)
    try:
        result, reason = await asyncio.wait_for(_probe_account(token, bypass_admission=True), timeout=45)
        reason = _test_reason(reason)
        result = classify_test_reason(reason)
    except asyncio.TimeoutError:
        result, reason = "inconclusive", "timeout"
    except Exception:
        result, reason = "inconclusive", "upstream_error"
    if result != "passed":
        _recovery_windows.pop(token, None)
        observed = fleet_health.get_last_dimensions(token)
        website = (observed.get('dimensions', {}).get('service') or {}).get('website')
        # Manual and scheduled checks share this path. A failed website must
        # retire a previous healthy verdict, not merely add a descriptive log.
        # Bind evidence to this attempt and credential generation; a new import
        # or manual disable must never be overwritten by a late probe.
        if (account and observed.get('checked_at', 0) >= checked_at
                and website in ('failed', 'unknown') and account.get('status') == 'healthy'):
            status = 'unhealthy' if website == 'failed' else 'degraded'
            if store.apply_health_probe(token, 'healthy', status, checked_at,
                                        expected_version=account['credential_version']):
                store.set_probe_dimensions(token, json.dumps(observed, sort_keys=True), checked_at)
    response = {"result": result, "reason": reason, "recovered": False}
    if result == "passed":
        for key, saved in list(_restore_evidence.items()):
            if time.time() - saved["at"] > 300:
                _restore_evidence.pop(key, None)
        if len(_restore_evidence) >= 512:
            oldest = min(_restore_evidence, key=lambda k: _restore_evidence[k]["at"])
            _restore_evidence.pop(oldest, None)
        _restore_evidence[anon_id(token)] = {"proof": proof, "at": time.time()}
        response["restore_proof"] = proof
        try:
            response["recovered"] = _recover(token, proof)
        except HTTPException:
            response["state_changed"] = True
        current = store.get_account_snapshot(token=token)
        if current and current.get("status") != "disabled":
            await _persist_manual_success_evidence(current, checked_at)
    pool_inventory.record_diagnostic(account, response, checked_at)
    audit.record("pool.test", subject=audit.subject_id(anon_id(token)), detail={"result": result, "reason": reason})
    return response


async def _persist_manual_success_evidence(account, checked_at: int) -> None:
    """Persist credential/service observations; shared settings are not admission evidence."""
    token = account.get("token") if isinstance(account, dict) else None
    if not token:
        return
    observed = fleet_health.get_last_dimensions(token)
    if observed.get("dimensions"):
        payload = dict(observed)
        payload["checked_at"] = int(checked_at)
        payload["credential_version"] = account.get("credential_version")
        try:
            store.set_probe_dimensions(token, json.dumps(payload, sort_keys=True), int(checked_at))
        except (store.StoreError, TypeError, ValueError):
            logger.warning("[pool] manual health dimensions persistence failed")


async def start_test_task(request: Request, anon_id: str = Form(""), csrf_token: str = Form("")):
    """Return immediately; task state survives page closure and reconnects."""
    _write_guard(request, csrf_token)
    token = _token_for_anon(_text(anon_id))
    if not token:
        raise HTTPException(404, "账号不存在")
    with _ops_lock:
        current = store.get_account_snapshot(token=token)
        if not current:
            raise HTTPException(404, '账号不存在')
        account_id = current['account_id']
        # Repeated clicks attach to the active check instead of creating more I/O.
        previous = next((t for t in _tasks.values() if t.get('target_account_id') == account_id
                         and t['status'] in ('queued', 'running')), None)
        if previous:
            return _json_response(dict(previous))
        return _new_task("test", [token])


async def test_account(request: Request, anon_id: str = Form(""), csrf_token: str = Form("")):
    _write_guard(request, csrf_token)
    token = _token_for_anon(_text(anon_id))
    if not token:
        raise HTTPException(404, "账号不存在")

    def event(name, body):
        return f"event: {name}\ndata: {json.dumps(body, ensure_ascii=False)}\n\n"

    async def stream():
        yield event("test_start", {"anon_id": anon_id})
        yield event("content", {"text": "正在验证凭据与服务路径…"})
        result = await _test_result(token)
        yield event("status", result)
        yield event("test_complete", result)
    return StreamingResponse(stream(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


async def batch_test(request: Request, ids: str = Form(""), filters: str = Form(""), csrf_token: str = Form("")):
    _write_guard(request, csrf_token)
    return _new_task("test", _selected_tokens(_text(ids), _text(filters)))


async def restore_account(request: Request, anon_id: str = Form(""), restore_proof: str = Form(""), csrf_token: str = Form("")):
    _write_guard(request, csrf_token)
    token = _token_for_anon(_text(anon_id))
    if not token:
        raise HTTPException(404, "账号不存在")
    return _json_response({"ok": True, "recovered": _recover(token, _text(restore_proof))})


async def _refresh_one(token):
    from chatgpt.refreshToken import rt2ac, sess2ac
    kind = detect_token_type(token)
    before = (app_globals.refresh_map.get(token) or {}).get("token")
    if kind not in ("SessionToken", "RefreshToken", "CustomToken"):
        return {"ok": False, "updated": False, "reason": "requires_session_or_refresh"}
    try:
        access = await (rt2ac(token, force_refresh=True) if kind == "RefreshToken" else sess2ac(token, force_refresh=True))
    except Exception:
        return {"ok": False, "updated": False, "reason": "refresh_failed"}
    return {"ok": bool(access), "updated": bool(access and access != before), "reason": "ok" if access != before else "unchanged"}


async def _refresh_serialized(token):
    with _ops_lock:
        lock = _refresh_locks.setdefault(token, threading.Lock())
    acquired = False
    try:
        while not acquired:
            acquired = lock.acquire(blocking=False)
            if not acquired:
                await asyncio.sleep(.01)
        with _ops_lock:
            backoffs = _meta(REFRESH_META_KEY, {})
            state = backoffs.get(anon_id(token), {})
        if state.get("until", 0) > time.time():
            return {"ok": False, "updated": False, "reason": "backoff", "retry_after": max(1, int(state["until"] - time.time()))}
        try:
            result = await asyncio.wait_for(_refresh_one(token), 60)
        except asyncio.TimeoutError:
            result = {"ok": False, "updated": False, "reason": "timeout"}
        except Exception:
            result = {"ok": False, "updated": False, "reason": "refresh_failed"}
        with _ops_lock, _transaction() as conn:
            backoffs = _meta(REFRESH_META_KEY, {}, conn)
            if result.get("ok") and result.get("updated"):
                backoffs.pop(anon_id(token), None)
            else:
                failures = min(int(state.get("failures", 0)) + 1, 7)
                backoffs[anon_id(token)] = {"failures": failures, "until": time.time() + min(30 * 2 ** (failures - 1), 1800)}
            _put_meta(conn, REFRESH_META_KEY, backoffs)
        audit.record("pool.refresh", subject=audit.subject_id(anon_id(token)), detail={"result": "updated" if result.get("updated") else "unchanged"})
        return result
    finally:
        if acquired:
            lock.release()


async def refresh_account(request: Request, anon_id: str = Form(""), ids: str = Form(""), filters: str = Form(""), csrf_token: str = Form("")):
    _write_guard(request, csrf_token)
    if _text(ids) or _text(filters):
        return _new_task("refresh", _selected_tokens(_text(ids), _text(filters)))
    token = _token_for_anon(_text(anon_id))
    if not token:
        raise HTTPException(404, "账号不存在")
    return _json_response(await _refresh_serialized(token))


def _mount_operations(prefix):
    root = prefix + "/admin/api/pool/accounts"
    for path, handler, methods in (
        ("/import", import_accounts, ["POST"]), ("/import/report", import_report, ["GET"]),
        ("/export", export_accounts, ["GET"]), ("/export/credentials", export_credentials, ["POST"]),
        ("/tasks", list_tasks, ["GET"]), ("/batch", batch_accounts, ["POST"]), ("/batch/preview", batch_preview, ["POST"]),
        ("/delete", delete_account, ["POST"]), ("/trash", trash_accounts, ["GET"]),
        ("/trash/restore", restore_trash, ["POST"]), ("/test", test_account, ["POST"]), ("/test/start", start_test_task, ["POST"]),
        ("/test/batch", batch_test, ["POST"]), ("/restore", restore_account, ["POST"]),
        ("/refresh", refresh_account, ["POST"]), ("/reveal", reveal_account, ["POST"]),
        ("/update-credentials", update_account_credentials, ["POST"]),
    ):
        app.add_api_route(root + path, handler, methods=methods)


_mount_operations("")
if api_prefix:
    _mount_operations("/" + api_prefix)
