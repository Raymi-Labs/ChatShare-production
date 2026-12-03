"""管理后台分区路由（admin_nodes）：代理管理 ``/admin/nodes``（W6-F / W6-G）。

单独成模块而不是继续堆进 `gateway/admin.py`：那是所有管理页的枢纽，多个工作项
同时改它必然冲突。分区模块各自持有自己的路由，共享的鉴权/CSRF/渲染约定见
`gateway/admin.py` 与 `templates/admin_base.html`。

规格来源
--------
* ``INTERFACE_DESIGN.md`` §4.3.1 代理模型（**不可变短 ID**、入口与出口分开建模）
* §4.3.2「列表」——12 个必需列 + 4 个可折叠进阶列、筛选（状态 / 类型 / 国家 /
  分组 / 标签 / **绑定账号数，含「绑定数为 0」**）、服务端排序白名单
  （延迟 / 成功率 / 绑定数 / 最后检测）
* §4.3.3「导入」——粘贴（≤500 行）/ 文件（≤4 MiB）/ 订阅 URL；默认协议；
  格式容错清单；去重键 ``(scheme, host, port, username)``；四类计数；
  失败清单可下载；订阅增量产出「新增 X / 移除 Y / 变更 Z」差异报告，
  **被移除但仍有绑定的节点进入「待处理」而不是静默删除**
* §4.3.4「测速与健康」——**失败必须显示 ``timeout``，不能显示 0 或空白**；
  降级的动作表现是「已停止分配新账号」标签，而不是节点从列表消失
* §4.3.5「双向可查」——代理列表有「绑定账号数」列且可筛选
* §4.3.6「编辑、删除」——删除要二次确认 + 先检查绑定 + 填原因 + 审计
* §4.3.7「凭据脱敏」——默认打码 ``user:••••``；导出含凭据需单独权限并写审计
* §5.1 导入五阶段与上限；**超限明确拒绝并告知实际条数与上限，绝不静默截断**
* §5.2 格式容错清单；§5.4 导出三档；§5.5 审计；§5.7 幂等键；§5.8 读操作匿名化
* §6.2 数据契约 ``GET /admin/api/nodes``
* ``BROWSER_ACCEPTANCE.md`` B8 / B9 / D3，以及 §1.6 的行内操作按钮名锚点

数据来自既有接口，取不到就写「不可用」
--------------------------------------
列表 **不新建存储**：代理条目来自 ``utils.routing.get_routing_config()``（proxies /
bindings），状态与检测计数来自 ``utils.proxy_health.snapshot_all_nodes()``（它转发
``utils.proxy_probe``），最近一次探测读数来自 ``utils.node_probe.last_measurement``。
其中

* **别名** 存在条目自带的 ``name``（``utils.store.save_proxies`` 会持久化它）；
* **备注 / 国家 / 类型 / 供应商 / 标签 / 分组 / 人工停用 / 待处理** 存在
  ``utils.store`` 的通用 KV（``meta`` 表，键 :data:`META_KEY`）里 —— 这是
  ``utils.payment_settings`` 已经在用的同一个持久化入口，因此不需要改 ``store.py``
  的建表脚本就能让元数据不随重启丢失。代理「表扩字段」需要动 ``utils/store.py``，
  不属本工作项的文件范围；
* **最后使用时间**没有只读接口可取 —— 列表里显示「不可用」，不拿一个相近的
  时间戳冒充（§7 的取数约束）。

这个模块**不导入** ``utils/antiban/guard.py`` 的顶层（它在 ``utils.Client`` 的导入
路径上，且会拉起整个 antiban 栈）；``digest_of`` 里按需导入。

三处偏离，写在这里而不是悄悄做掉
--------------------------------
1. **失败清单的「原文」按脱敏输出**：清单是页面上的可下载产物，而 §5.8 / §7.2 要求
   读操作只出现不可逆摘要。内嵌凭据的行不能原样回显，所以 ``user:pass@`` 一律
   先打码再进清单。诊断价值（行号 + 行的形状 + 原因）不受影响。
2. **``.xlsx`` / ``.xls`` 显式拒绝**：设计文档要求导入支持 CSV / Excel，而 Excel
   要 ``openpyxl``，它不在 ``requirements.txt`` 里（新增生产依赖需要先问）。按
   「未覆盖的形态显式拒绝 + 说明原因」处理，不做半吊子解析。
3. **文件行数另设 20000 行上限**：§5.1 只给文件定了 4 MiB 的**字节**上限，而 4 MiB
   的 ``host:port`` 文本约 35 万行 —— 逐条结果全部留在服务端预览里是几百 MB 的
   内存事故。超出时**明确拒绝并给出实际行数与上限**（不是截断）。

本轮**未覆盖**（写给下一位，免得被当成已做完）
--------------------------------------------
* §4.3.3 的「订阅 URL **定时**拉取」：手动「立即拉取」已交付；定时拉取要先把订阅
  地址持久化，再把拉取挂到应用的调度器上 —— 两者都在本工作项的文件范围之外。
* §4.3.7 的「会话级运营模式开关」：单条明文走 reveal 端点（独立审计），批量取明文
  走含凭据导出（step-up + 强确认 + 审计）—— 开关要解决的两个场景已各有出口，
  真正的会话态开关留到有会话概念的那一轮。
* 导航入口：``templates/admin_base.html`` 的左侧导航由 W6-A 持有，本页只在导航
  已链接到 ``/admin/nodes`` 之前**不**自行添加链接（那个文件不在本工作项的可改面内）。
"""
from __future__ import annotations

import asyncio
import csv
from copy import deepcopy
from functools import wraps
import hashlib
import hmac
import io
import json
import re
import secrets
import threading
import time
from collections import OrderedDict
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

from fastapi import Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from app import app, templates
import utils.audit as audit
import utils.store as store
import utils.user_csrf as user_csrf
from gateway import admin as admin_gate
from utils import configs
from utils import node_migrations
from utils import node_probe
from utils import proxy_observations
from utils import proxy_health as ph
from utils import proxy_probe
from utils import routing
from utils.antiban.concurrency import anon_id
from utils.configs import api_prefix
from utils.Logger import logger

# --------------------------------------------------------------------------- 常量

NODES_PATH = "/admin/nodes"
NODES_DATA_PATH = "/admin/api/nodes"

#: 导入上限（§5.1 的代理层）。两层的粘贴上限不同是设计里明写的：凭据一行一条、
#: 代理一行一套，单行体量与单次录入量本来就不同。
PASTE_MAX_LINES = 500
UPLOAD_MAX_BYTES = 4 * 1024 * 1024
#: 文件侧的行数护栏 —— §5.1 只给了字节上限，见模块 docstring 第 3 条偏离。
FILE_MAX_LINES = 20000

SUPPORTED_SCHEMES: Tuple[str, ...] = ("http", "https", "socks5", "socks5h")
DEFAULT_SCHEME = "socks5"
#: 文件扩展名白名单。其余（含 .xlsx）走显式拒绝，不做「猜一种解析方式」。
TEXT_EXTENSIONS: Tuple[str, ...] = ("txt", "csv", "text", "list", "conf")

#: 凭据打码（§4.3.7）：列表、预览、脱敏导出与页面文案共用同一个形态。
MASKED_PASSWORD = "••••"

#: 代理元数据的持久化键（``utils.store`` 的通用 KV，见模块 docstring）。
META_KEY = "proxy_node_meta"
META_MAX_ENTRIES = 2000

#: 预览与幂等记录都是有界的进程内状态：下载链接与「重复提交只生效一次」都只需要
#: 活过一次会话的时窗。
PREVIEW_TTL_S = 1800
MAX_PREVIEWS = 6
IDEMPOTENCY_TTL_S = 1800
MAX_IDEMPOTENCY = 32

#: 延迟三档分级（§4.3.4「延迟数字 + 三档分级」）。设计未给阈值，这里是展示层的
#: 取值，不参与任何调度判定。
LATENCY_BANDS: Tuple[Tuple[float, str], ...] = ((300.0, "快"), (1000.0, "中"))
LATENCY_SLOW_LABEL = "慢"

#: 12 个必需列 + 4 个可折叠进阶列（§4.3.2）。
COLUMNS: Tuple[Tuple[str, str, bool], ...] = (
    ("id", "ID", True),
    ("alias", "别名", True),
    ("proxy_type", "类型", True),
    ("scheme", "协议", True),
    ("entry", "入口", True),
    ("country", "国家", True),
    ("state", "状态", True),
    ("latency", "延迟", True),
    ("success_rate", "成功率", True),
    ("bindings", "绑定账号数", True),
    ("last_checked", "最后检测", True),
    ("actions", "操作", True),
    ("last_used", "最后使用时间", False),
    ("check_count", "检测次数", False),
    ("note", "备注", False),
    ("provider", "供应商", False),
)
SORTABLE_COLUMNS: Tuple[str, ...] = ("latency", "success_rate", "bindings", "last_checked")

#: 服务端排序白名单：键 = 排序字段，值 = 默认方向（§4.3.2）。
SORT_KEYS: Dict[str, str] = {
    "id": "asc",
    "alias": "asc",
    "latency": "desc",
    "success_rate": "desc",
    "bindings": "desc",
    "last_checked": "desc",
}
DEFAULT_SORT_KEY = "id"

STATES: Tuple[str, ...] = ("healthy", "degraded", "unusable", "disabled")
#: 状态语义用「形状 + 文案」承载（§2.3）；disabled 与 unusable 必须可区分 ——
#: 一个是我们关的，一个是上游关的，处置动作完全不同（§4.2.1 第 2 条）。
STATE_VIEW: Dict[str, Tuple[str, str]] = {
    "healthy": ("●", "健康"),
    "degraded": ("◐", "降级"),
    "unusable": ("○", "上游不可用"),
    "disabled": ("⊗", "人工停用"),
}
NOT_ASSIGNABLE_LABEL = "已停止分配新账号"
PENDING_REMOVAL_LABEL = "待处理"

UNAVAILABLE = "不可用"
TIMEOUT_LABEL = "timeout"

#: 批量测速并发（§4.3.4 / B10）。测试会把它降到 1 以便取消插队。
BATCH_TEST_CONCURRENCY = 4
MAX_TASKS = 32
TASK_TTL_S = 3600

#: 全角分隔符归一化（§5.2）。只做设计清单里列出的那两个，不做「顺手全部转半角」——
#: 归一化会穿透到凭据本体，范围越大越容易把密码改坏。
_FULLWIDTH = {"：": ":", "；": ";"}
_NOTE_RE = re.compile(r"\{([^{}]*)\}\s*$")
_MASK_URL_RE = re.compile(r"(?<=//)([^:@/\s]+):([^@/\s]+)@")


# ------------------------------------------------------------------- 解析与标识

class ParsedProxy:
    """一条被解析出来的代理（不含任何展示逻辑）。"""

    __slots__ = ("scheme", "host", "port", "username", "password", "note")

    def __init__(self, scheme: str, host: str, port: int, username: str,
                 password: str, note: str = "") -> None:
        self.scheme = scheme
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.note = note

    @property
    def key(self) -> Tuple[str, str, int, str]:
        """去重键 ``(scheme, host, port, username)``（§4.3.3 / §5.3）。

        **凭据的密码不进键**：换密码不该把一条代理变成两条。
        """
        return (self.scheme, self.host.lower(), self.port, self.username)

    @property
    def hostport(self) -> str:
        return f"[{self.host}]:{self.port}" if ":" in self.host else f"{self.host}:{self.port}"

    @property
    def url(self) -> str:
        """规范化连接串（写库 / 探测用的那一份，**含凭据**）。"""
        if self.username:
            return f"{self.scheme}://{self.username}:{self.password}@{self.hostport}"
        return f"{self.scheme}://{self.hostport}"

    @property
    def entry(self) -> str:
        """可展示的入口（§4.3.7 默认打码）。"""
        if self.username:
            return f"{self.username}:{MASKED_PASSWORD}@{self.hostport}"
        return self.hostport


def _plain(value, default: str = "") -> str:
    """``Form(...)`` 声明的参数在**直接调用**（测试、内部复用）时是声明对象而不是值。

    真实请求由 FastAPI 把表单字段解成字符串；这里把另一种调用形态也收敛成字符串，
    免得 ``.strip()`` 在一个不是字符串的对象上崩掉。
    """
    return value if isinstance(value, str) else default


def _normalize(line: str) -> str:
    text = "".join(_FULLWIDTH.get(ch, ch) for ch in str(line or ""))
    return text.strip()


def parse_proxy_line(raw: str, default_scheme: str = DEFAULT_SCHEME) -> Tuple[Optional[ParsedProxy], str]:
    """解析一行代理，返回 ``(ParsedProxy | None, 失败原因)``。

    支持的形态（§4.3.3）：``scheme://user:pass@host:port``、
    ``scheme://host:port:user:pass``（服务商导出的非标准格式）、
    ``host:port`` / ``host:port:user:pass``（沿用页面选定的默认协议）、
    IPv6 主机必须加方括号 ``[2001:db8::1]:8000:user:pass``、行尾备注 ``{备注}``。

    逐条失败而不是整批失败：一条坏数据不毁整批（§5.1 第 1 阶段）。
    """
    text = _normalize(raw)
    if not text:
        return None, "空行"

    note = ""
    match = _NOTE_RE.search(text)
    if match:
        note = match.group(1).strip()
        text = text[:match.start()].strip()
    if not text:
        return None, "只有备注，没有代理地址"

    scheme = ""
    rest = text
    if "://" in text:
        scheme, _, rest = text.partition("://")
        scheme = scheme.strip().lower()
    else:
        scheme = str(default_scheme or "").strip().lower()
        if not scheme:
            return None, "既没有协议头，页面也没有选默认协议"
    if scheme not in SUPPORTED_SCHEMES:
        if str(default_scheme or "").strip().lower() == scheme and "://" not in text:
            return None, f"默认协议 {scheme} 不受支持（支持 http / https / socks5 / socks5h）"
        return None, f"不支持的协议 {scheme}（支持 http / https / socks5 / socks5h）"
    rest = rest.split("?", 1)[0].split("#", 1)[0].strip().rstrip("/")
    if not rest:
        return None, "缺少主机与端口"

    userinfo = ""
    if "@" in rest:
        userinfo, _, rest = rest.rpartition("@")
        userinfo = userinfo.strip()

    bracketed = rest.startswith("[")
    tail: List[str] = []
    if bracketed:
        end = rest.find("]")
        if end < 0:
            return None, "IPv6 主机缺少右方括号（正确写法 [host]:port:user:pass）"
        host = rest[1:end].strip()
        after = rest[end + 1:]
        if after.startswith(":"):
            tail = after[1:].split(":")
        elif after:
            return None, "方括号之后只能是 :port:user:pass"
        else:
            return None, "缺少端口"
    else:
        if "::" in rest or rest.count(":") > 3:
            # 未加方括号的 IPv6：`2001:db8::2:8000` 这类。冒号既是分隔符又是地址
            # 本体的一部分，没有可靠解析，只能报错并给出正确写法（§5.2）。
            return None, "IPv6 主机必须加方括号，形如 [host]:port:user:pass"
        parts = rest.split(":")
        if len(parts) == 2:
            host, tail = parts[0].strip(), [parts[1]]
        elif len(parts) == 4:
            host, tail = parts[0].strip(), parts[1:]
        else:
            return None, "无法识别的格式（期望 host:port 或 host:port:user:pass）"
    if not host:
        return None, "缺少主机名"
    if any(ch.isspace() for ch in host):
        return None, "主机名里不能有空格"

    port_raw = (tail[0] if tail else "").strip()
    if not port_raw.isdigit():
        return None, f"端口必须是数字，收到 {port_raw or '空'!r}"
    port = int(port_raw)
    if not 1 <= port <= 65535:
        return None, f"端口必须在 1-65535 之间，收到 {port}"

    tail_creds = [part.strip() for part in tail[1:]]
    if tail_creds and userinfo:
        return None, "凭据只能出现一次（user:pass@ 与 host:port:user:pass 不能同时用）"
    if tail_creds:
        if len(tail_creds) != 2:
            return None, "无法识别的格式（期望 host:port:user:pass）"
        username, password = tail_creds[0], tail_creds[1]
    elif userinfo:
        if ":" in userinfo:
            username, _, password = userinfo.partition(":")
        else:
            username, password = userinfo, ""
        username, password = username.strip(), password.strip()
    else:
        username, password = "", ""
    if userinfo and not username:
        return None, "用户名不能为空"

    return ParsedProxy(scheme, host, port, username, password, note), ""


def stable_id_of(parsed: Optional[ParsedProxy], raw: str = "") -> str:
    """§4.3.1 的不可变短 ID。由**身份**派生（不是位置序号），因此全量替换也不会漂。

    ``build_group_assignments`` 用的 ``proxy-{n}`` 是位置序号，重排一次就换 id ——
    按 §4.3.1「导入导出、批量更新、审计都以它对齐」，那不能当对外标识。
    """
    material = "|".join(str(part) for part in parsed.key) if parsed else str(raw or "")
    return "px-" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:12]


def digest_of(proxy_url: str) -> str:
    """代理 URL 的不可逆摘要（§7.2：可对齐，不可还原）。"""
    from utils.antiban.guard import redact_proxy

    return redact_proxy(proxy_url)


def mask_credentials(value: str) -> str:
    """把 ``//user:pass@`` 里的密码换成 ``••••``，其余原样保留。

    失败清单与预览都要用到它：清单是页面上的产物，不能把凭据带出去（§5.8）。
    非标准形态 ``host:port:user:pass`` 在**解析失败且形状确定**时单独处理。
    """
    text = str(value or "")
    masked = _MASK_URL_RE.sub(lambda m: f"{m.group(1)}:{MASKED_PASSWORD}@", text)
    if "://" not in masked and "[[" not in masked and "::" not in masked:
        parts = masked.split(":")
        if len(parts) == 4:
            parts[3] = MASKED_PASSWORD
            masked = ":".join(parts)
    return masked


# ------------------------------------------------------------------ 元数据（KV）

def load_meta() -> Dict[str, Dict[str, Any]]:
    """代理元数据（备注 / 国家 / 类型 / 供应商 / 标签 / 分组 / 停用 / 待处理）。

    读失败返回空字典：元数据是**附加信息**，读不出来不该让整个列表变成错误页 ——
    每一列各自会显示「不可用」。写失败会记日志（:func:`save_meta`）。
    """
    try:
        raw = store.get_meta(META_KEY)
    except Exception as exc:  # noqa: BLE001 - 旁路读取失败不阻断列表
        logger.warning(f"[admin][nodes] meta read failed: {type(exc).__name__}")
        return {}
    if not raw:
        return {}
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        logger.warning("[admin][nodes] meta is not valid JSON; treating as empty")
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(key): dict(value) for key, value in data.items() if isinstance(value, dict)}


def save_meta(meta: Dict[str, Dict[str, Any]]) -> None:
    """写回元数据。超界时按最近使用时间裁剪，不静默丢最新的那条。"""
    if len(meta) > META_MAX_ENTRIES:
        ordered = sorted(meta.items(), key=lambda kv: float(kv[1].get("updated_at") or 0),
                         reverse=True)[:META_MAX_ENTRIES]
        meta = dict(ordered)
    try:
        store.set_meta(META_KEY, json.dumps(meta, ensure_ascii=False, sort_keys=True))
    except Exception as exc:  # noqa: BLE001 - 旁路写入失败不阻断主流程
        logger.error(f"[admin][nodes] meta write failed: {type(exc).__name__}")



_node_write_lock = threading.RLock()


def _serialized_node_write(fn):
    """Serialize snapshot, validation, durable commit and runtime publication."""
    @wraps(fn)
    def wrapped(*args, **kwargs):
        with _node_write_lock:
            return fn(*args, **kwargs)
    return wrapped


def _save_node_state(config, *, meta=None, changed_bindings=(), migration=None):
    """Commit durable node facts together, then publish their runtime mirrors."""
    from utils import globals as app_globals
    fps = {}
    old_bindings = deepcopy((routing.get_routing_config() or {}).get("bindings") or {})
    config["updated_at"] = routing.utc_now()
    try:
        with store._WRITE_LOCK, store._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM proxies")
            for entry in config.get("proxies") or []:
                conn.execute("INSERT INTO proxies(name,proxy_url,group_size,created_at) VALUES(?,?,?,?)",
                             (entry.get("name") or entry["proxy_url"], entry["proxy_url"],
                              int(entry.get("group_size") or 25), int(time.time())))
            for token in changed_bindings:
                binding = config["bindings"][token]
                row = conn.execute("SELECT fingerprint FROM accounts WHERE token=?", (token,)).fetchone()
                fp = json.loads(row[0]) if row and row[0] else deepcopy(app_globals.fp_map.get(token) or {})
                fp.update(proxy_url=binding["proxy_url"], proxy_name=binding.get("proxy_name"),
                          group=binding.get("group"), updated_at=config["updated_at"])
                fps[token] = fp
                conn.execute("UPDATE accounts SET proxy_name=?,proxy_url=?,group_name=?,fingerprint=?,updated_at=? WHERE token=?",
                             (binding.get("proxy_name"), binding["proxy_url"], binding.get("group"),
                              json.dumps(fp, ensure_ascii=False), int(time.time()), token))
            if meta is not None:
                bounded = dict(sorted(meta.items(), key=lambda kv: float(kv[1].get("updated_at") or 0),
                                      reverse=True)[:META_MAX_ENTRIES])
                conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                             (META_KEY, json.dumps(bounded, ensure_ascii=False, sort_keys=True)))
            if migration is not None:
                dwell_s = float(getattr(configs, "node_migrate_dwell_s", 0) or 0)
                now = time.time()
                for prior in node_migrations.load_migrations(conn=conn, strict=True):
                    if now - prior["at"] < dwell_s and set(prior["accounts"]) & set(migration["accounts"]):
                        raise HTTPException(409, f"最短停留时间内不得二次迁移（dwell {int(dwell_s)}s）")
                node_migrations.append_migration(migration, conn=conn)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error(f"[admin][nodes] transaction failed: {type(exc).__name__}")
        raise HTTPException(503, "节点修改未保存，请稍后重试") from None
    app_globals.routing_config = config
    app_globals.fp_map.update(fps)
    for token in changed_bindings:
        old_url = str((old_bindings.get(token) or {}).get("proxy_url") or "")
        new_url = config["bindings"][token]["proxy_url"]
        if old_url and old_url != new_url:
            proxy_probe.unbind_account(old_url, anon_id(token))
        proxy_probe.bind_account(new_url, anon_id(token))
    from utils.antiban import bucket as antiban_bucket
    antiban_bucket.resync_from_routing(assign_unbound=False)
    if migration is not None and configs.enable_antiban:
        # An explicit operator migration establishes a new preferred exit.
        # Otherwise the periodic recovery sweep silently undoes it after dwell.
        for token in changed_bindings:
            current = app_globals.antiban_bucket.get('account_index', {}).get(token)
            if current:
                app_globals.antiban_bucket.setdefault('account_preferred', {})[token] = current
                app_globals.antiban_bucket.setdefault('account_since', {})[token] = time.time()
        antiban_bucket._persist()


def _touch_meta(meta: Dict[str, Dict[str, Any]], node_id: str) -> Dict[str, Any]:
    entry = meta.setdefault(node_id, {})
    entry["updated_at"] = time.time()
    return entry


# ----------------------------------------------------------------------- 取数

def _relative(seconds_ago: float) -> str:
    if seconds_ago < 60:
        return "刚刚"
    if seconds_ago < 3600:
        return f"{int(seconds_ago // 60)} 分钟前"
    if seconds_ago < 86400:
        return f"{int(seconds_ago // 3600)} 小时前"
    return f"{int(seconds_ago // 86400)} 天前"


def _relative_ts(ts) -> str:
    try:
        value = float(ts or 0)
    except (TypeError, ValueError):
        return UNAVAILABLE
    if value <= 0:
        return UNAVAILABLE
    return _relative(max(0.0, time.time() - value))


def _latency_grade(ms: float) -> str:
    for bound, label in LATENCY_BANDS:
        if ms < bound:
            return label
    return LATENCY_SLOW_LABEL


def _meta_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return ",".join(mask_credentials(str(part).strip()) for part in value if str(part).strip())
    text = str(value).strip()
    return mask_credentials(text)


def _tags_of(value: Any) -> List[str]:
    text = _meta_text(value)
    if not text:
        return []
    return [part.strip() for part in re.split(r"[,，;；]", text) if part.strip()]


def _binding_counts(bindings: Dict[str, Any]) -> Dict[str, int]:
    """账号 → 代理的绑定关系取反，得到「绑定账号数」（§4.3.5 反向可查）。"""
    counts: Dict[str, int] = {}
    for token, binding in (bindings or {}).items():
        if not token or not isinstance(binding, dict):
            continue
        url = str(binding.get("proxy_url") or "").strip()
        if url:
            counts[url] = counts.get(url, 0) + 1
    return counts


def _binding_anons(bindings: Dict[str, Any]) -> Dict[str, List[str]]:
    """url → 绑定账号 anon_id 列表。读路径只出摘要，不回 token。"""
    anons: Dict[str, List[str]] = {}
    for token, binding in (bindings or {}).items():
        if not token or not isinstance(binding, dict):
            continue
        url = str(binding.get("proxy_url") or "").strip()
        if url:
            anons.setdefault(url, []).append(anon_id(str(token)))
    for url, items in anons.items():
        items.sort()
    return anons


def _node_snapshot() -> Tuple[Dict[str, Dict[str, Any]], bool]:
    """节点快照按**匿名摘要**索引；读失败返回 ``({}, False)`` 而不是抛。"""
    try:
        rows = ph.snapshot_all_nodes() or []
    except Exception as exc:  # noqa: BLE001 - 探测登记处读失败要显式降级
        logger.warning(f"[admin][nodes] node snapshot unavailable: {type(exc).__name__}")
        return {}, False
    index: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        if isinstance(row, dict) and row.get("node_id"):
            index[str(row["node_id"])] = row
    return index, True


def _measurement(url: str) -> Optional[Dict[str, Any]]:
    try:
        record = node_probe.last_measurement(url)
    except Exception as exc:  # noqa: BLE001 - 最近一次读数缺失只影响一列
        logger.warning(f"[admin][nodes] last measurement unavailable: {type(exc).__name__}")
        return None
    if isinstance(record, dict):
        return dict(record)
    samples = proxy_observations.history(url, 1)
    return samples[0] if samples else None


def _build_row(entry: Dict[str, Any], bind_counts: Dict[str, int],
               snapshots: Dict[str, Dict[str, Any]], nodes_available: bool,
               meta: Dict[str, Dict[str, Any]],
               bind_anons: Optional[Dict[str, List[str]]] = None) -> Dict[str, Any]:
    raw_url = str(entry.get("proxy_url") or "").strip()
    parsed, parse_error = parse_proxy_line(raw_url, DEFAULT_SCHEME)
    if parsed is None:
        parsed, _ = parse_proxy_line(raw_url, "")
    node_id = stable_id_of(parsed, raw_url)
    item_meta = meta.get(node_id, {})
    disabled = bool(item_meta.get("disabled"))
    pending = bool(item_meta.get("pending_removal"))

    digest = digest_of(raw_url)
    snapshot = snapshots.get(digest) or {}
    success = int(snapshot.get("probe_success_count") or 0)
    failure = int(snapshot.get("probe_failure_count") or 0)
    checked_at = snapshot.get("last_probe_ts")
    measurement = _measurement(raw_url)

    if disabled:
        state, state_shape, state_label = "disabled", STATE_VIEW["disabled"][0], STATE_VIEW["disabled"][1]
    elif not nodes_available:
        state, state_shape, state_label = "", "", UNAVAILABLE
    else:
        state = str(snapshot.get("state") or "healthy")
        shape, label = STATE_VIEW.get(state, ("○", state))
        state_shape, state_label = shape, label

    latency_ms: Optional[float] = None
    latency_state = "unknown"
    if measurement is not None:
        if measurement.get("ok"):
            try:
                latency_ms = float(measurement.get("latency_ms"))
                latency_state = "ok"
            except (TypeError, ValueError):
                latency_state = "unknown"
        else:
            latency_state = "timeout"
    elif snapshot.get("latency_ms") is not None:
        try:
            latency_ms = float(snapshot["latency_ms"])
            latency_state = "ok"
        except (TypeError, ValueError):
            latency_state = "unknown"
    elif checked_at or success or failure:
        # 探过但没有任何延迟读数 → 上一次是失败的。显示 timeout，不显示 0（§4.3.4）。
        latency_state = "timeout"

    if latency_state == "ok" and latency_ms is not None:
        latency_display = f"{round(latency_ms)} ms"
        latency_grade = _latency_grade(latency_ms)
    elif latency_state == "timeout":
        latency_display, latency_grade = TIMEOUT_LABEL, ""
    else:
        latency_display, latency_grade = UNAVAILABLE, ""

    rate = snapshot.get("success_rate")
    try:
        rate_value = float(rate) if rate is not None else None
    except (TypeError, ValueError):
        rate_value = None
    try:
        checked_ts = float(checked_at) if checked_at else 0.0
    except (TypeError, ValueError):
        checked_ts = 0.0

    alias = mask_credentials(str(entry.get("name") or "").strip()) or (parsed.hostport if parsed else UNAVAILABLE)
    assignable = state == "healthy" and not pending and proxy_observations.admitted(raw_url)
    return {
        "id": node_id,
        "alias": alias,
        "proxy_type": _meta_text(item_meta.get("proxy_type")),
        "proxy_type_display": _meta_text(item_meta.get("proxy_type")) or UNAVAILABLE,
        "scheme": parsed.scheme if parsed else "",
        "scheme_display": parsed.scheme if parsed else UNAVAILABLE,
        "host": parsed.host if parsed else "",
        "port": parsed.port if parsed else 0,
        "username": parsed.username if parsed else "",
        "entry": parsed.entry if parsed else UNAVAILABLE,
        "has_credentials": bool(parsed and parsed.username),
        "country": _meta_text(item_meta.get("country")),
        "country_display": _meta_text(item_meta.get("country")) or UNAVAILABLE,
        "provider": _meta_text(item_meta.get("provider")),
        "provider_display": _meta_text(item_meta.get("provider")) or UNAVAILABLE,
        "tags": _tags_of(item_meta.get("tags")),
        "group": _meta_text(item_meta.get("group")),
        "group_display": _meta_text(item_meta.get("group")) or UNAVAILABLE,
        "state": state,
        "state_shape": state_shape,
        "state_label": state_label,
        "state_display": f"{state_shape} {state_label}".strip(),
        "assignable": assignable,
        "assignable_label": "" if assignable else NOT_ASSIGNABLE_LABEL,
        "disabled": disabled,
        "pending_removal": pending,
        "pending_label": PENDING_REMOVAL_LABEL if pending else "",
        "note": _meta_text(item_meta.get("note")),
        "note_display": _meta_text(item_meta.get("note")) or UNAVAILABLE,
        "latency_ms": latency_ms if latency_state == "ok" else None,
        "latency_display": latency_display,
        "latency_grade": latency_grade,
        "latency_state": latency_state,
        "success_rate": rate_value,
        "success_rate_display": f"{round(rate_value * 100)}%" if rate_value is not None else UNAVAILABLE,
        "bound_account_count": int(bind_counts.get(raw_url, 0)),
        "bound_accounts": list((bind_anons or {}).get(raw_url, [])),
        "check_count": success + failure,
        "fail_count": failure,
        "last_checked_ts": checked_ts,
        "last_checked_display": _relative_ts(checked_ts),
        "last_used_display": UNAVAILABLE,
        "digest": digest,
        "parse_error": parse_error,
        "parse_ok": parsed is not None,
    }


def _normalize_filters(filters: Optional[Dict[str, Any]]) -> Dict[str, str]:
    clean: Dict[str, str] = {}
    for key in ("state", "type", "country", "group", "tag", "bindings", "q"):
        clean[key] = _plain((filters or {}).get(key)).strip()
    if clean["state"] and clean["state"] not in STATES:
        clean["state"] = ""
    if clean["bindings"] not in ("", "zero", "some"):
        clean["bindings"] = ""
    return clean


def _normalize_sort(sort: Optional[Dict[str, Any]]) -> Dict[str, str]:
    key = str((sort or {}).get("key") or "").strip()
    if key not in SORT_KEYS:
        key = DEFAULT_SORT_KEY
    direction = str((sort or {}).get("dir") or "").strip().lower()
    if direction not in ("asc", "desc"):
        direction = SORT_KEYS[key]
    return {"key": key, "dir": direction}


def _matches(row: Dict[str, Any], filters: Dict[str, str]) -> bool:
    if filters["state"] and row["state"] != filters["state"]:
        return False
    if filters["type"] and row["proxy_type"] != filters["type"]:
        return False
    if filters["country"] and row["country"] != filters["country"]:
        return False
    if filters["group"] and row["group"] != filters["group"]:
        return False
    if filters["tag"] and filters["tag"] not in row["tags"]:
        return False
    if filters["bindings"] == "zero" and row["bound_account_count"] != 0:
        return False
    if filters["bindings"] == "some" and row["bound_account_count"] == 0:
        return False
    needle = filters["q"].lower()
    if needle:
        haystack = " ".join([
            row["alias"], row["host"], str(row["port"]), row["note"], row["country"],
            row["proxy_type"], row["provider"], row["group"], " ".join(row["tags"]),
            row["id"], row["digest"],
        ]).lower()
        if needle not in haystack:
            return False
    return True


def _sort_value(row: Dict[str, Any], key: str):
    if key == "latency":
        return row["latency_ms"] if row["latency_state"] == "ok" else float("inf")
    if key == "success_rate":
        return row["success_rate"] if row["success_rate"] is not None else -1.0
    if key == "bindings":
        return row["bound_account_count"]
    if key == "last_checked":
        return row["last_checked_ts"]
    if key == "alias":
        return row["alias"].lower()
    return row["id"]


def _filter_options(rows: Sequence[Dict[str, Any]]) -> Dict[str, List[str]]:
    """筛选下拉的候选值 —— 从**当前数据**里取，不写死一份可能与现实无关的枚举。"""
    def uniq(values: Iterable[str]) -> List[str]:
        seen = {value for value in values if value}
        return sorted(seen)

    return {
        "state": [state for state in STATES if any(row["state"] == state for row in rows)],
        "type": uniq(row["proxy_type"] for row in rows),
        "country": uniq(row["country"] for row in rows),
        "group": uniq(row["group"] for row in rows),
        "tag": uniq(tag for row in rows for tag in row["tags"]),
    }


async def collect_nodes(filters: Optional[Dict[str, Any]] = None,
                        sort: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """列表数据。异步只是为了让 handler 与测试调用同一个入口（内部没有 await）。"""
    clean_filters = _normalize_filters(filters)
    clean_sort = _normalize_sort(sort)
    sources = {"config": True, "nodes": True, "bindings": True}

    try:
        config = routing.get_routing_config() or {}
    except Exception as exc:  # noqa: BLE001 - 配置读失败要显式降级成「不可用」
        logger.warning(f"[admin][nodes] routing config unavailable: {type(exc).__name__}")
        config, sources["config"] = {}, False
    proxies = [entry for entry in (config.get("proxies") or []) if isinstance(entry, dict)]
    bindings = config.get("bindings") or {}
    if not isinstance(bindings, dict):
        bindings, sources["bindings"] = {}, False

    snapshots, nodes_available = _node_snapshot()
    sources["nodes"] = nodes_available
    meta = load_meta()
    bind_counts = _binding_counts(bindings)
    bind_anons = _binding_anons(bindings)

    all_rows = [_build_row(entry, bind_counts, snapshots, nodes_available, meta,
                           bind_anons)
                for entry in proxies]
    rows = [row for row in all_rows if _matches(row, clean_filters)]
    rows.sort(key=lambda row: _sort_value(row, clean_sort["key"]),
              reverse=clean_sort["dir"] == "desc")

    return {
        "rows": rows,
        "total": len(rows),
        "in_fleet": len(all_rows),
        "filters": clean_filters,
        "sort": clean_sort,
        "columns": [{"key": key, "label": label, "required": required}
                    for key, label, required in COLUMNS],
        "sortable": list(SORTABLE_COLUMNS),
        "filter_options": _filter_options(all_rows),
        "sources": sources,
        "pending": [row for row in all_rows if row["pending_removal"]],
    }


def _public_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """lite DTO：去掉派生字段，**只给打码值与摘要**（§5.8 / §6.2）。"""
    def clean(value):
        if isinstance(value, str):
            return mask_credentials(value)
        if isinstance(value, list):
            return [clean(v) for v in value]
        if isinstance(value, dict):
            return {k: clean(v) for k, v in value.items()}
        return value
    return clean({key: value for key, value in row.items() if key != "parse_error"})


# ----------------------------------------------------------------------- 导入

#: 以这些字符开头的单元格会被 Excel 当公式执行。导出与失败清单都是给运营者**下载后用
#: 表格软件打开**的产物，而内容里带着用户粘贴的原文。
_CSV_FORMULA_PREFIX = ("=", "+", "-", "@", "\t", "\r")


def _csv_cell(value) -> str:
    """CSV 单元格：给以公式字符开头的取值加一个前导单引号。

    这是「下载为 CSV」这类产物的经典问题（CSV injection）。代价是这一格在纯文本里
    会多一个单引号 —— 只发生在以 ``= + - @`` 开头的取值上，而那在代理清单里本就意味着
    这一行是坏的。原文其余部分逐字保留。
    """
    text = "" if value is None else str(value)
    return "'" + text if text.startswith(_CSV_FORMULA_PREFIX) else text


def _csv_bytes(rows: Iterable[Sequence[Any]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    for row in rows:
        writer.writerow([_csv_cell(cell) for cell in row])
    return ("﻿" + buffer.getvalue()).encode("utf-8")


def _split_lines(text: str) -> Tuple[List[Tuple[int, str]], int, int]:
    """切行并分类：返回 ``([(行号, 原文)], 空行数, 注释行数)``。

    行号是**原始文本里的行号**（含被跳过的空行与注释行）—— 失败清单要能对回
    用户贴进来的那一行，重编号会让「第 6 行」指到别处。
    """
    normalized = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    candidates: List[Tuple[int, str]] = []
    blank = comment = 0
    for index, raw in enumerate(normalized.split("\n"), start=1):
        stripped = raw.strip()
        if not stripped:
            blank += 1
            continue
        if stripped.startswith("#"):
            comment += 1
            continue
        candidates.append((index, raw))
    return candidates, blank, comment


def _unique_name(desired: str, scheme: str, node_id: str, taken: set) -> str:
    """给出一条**在车队内唯一**的 ``name``。

    ``proxies.name`` 在 ``utils/store.py`` 里是主键：重名会让 ``save_proxies`` 的整批
    INSERT 失败，而那个失败只写一行 error 日志 —— 车队库会静默地与内存里的配置分叉，
    直到下次重启才暴露（旧列表回来了）。所以别名必须逐条唯一，且去重规则要**确定**：
    同样的输入永远得到同样的名字，不掺随机数，否则每次导入都会把名字改一遍。
    """
    base = (desired or "").strip() or f"{scheme}://{node_id[3:]}"
    for candidate in (base, f"{base} · {scheme}", f"{base} · {node_id[-4:]}"):
        if candidate not in taken:
            taken.add(candidate)
            return candidate
    candidate = f"{base} · {node_id}"
    taken.add(candidate)
    return candidate


def _names_in_use(proxies: Iterable[Dict[str, Any]], skip: Optional[Dict[str, Any]] = None) -> set:
    return {str(entry.get("name") or "").strip()
            for entry in proxies if isinstance(entry, dict) and entry is not skip}


def _existing_index(proxies: Sequence[Dict[str, Any]]) -> Dict[Tuple[str, str, int, str], Dict[str, Any]]:
    index: Dict[Tuple[str, str, int, str], Dict[str, Any]] = {}
    for entry in proxies:
        url = str(entry.get("proxy_url") or "").strip()
        if not url:
            continue
        parsed, _ = parse_proxy_line(url, "")
        if parsed is None:
            parsed, _ = parse_proxy_line(url, DEFAULT_SCHEME)
        if parsed is None:
            continue
        index.setdefault(parsed.key, {"entry": entry, "parsed": parsed})
    return index


def _parse_batch(text: str, default_scheme: str, proxies: Sequence[Dict[str, Any]],
                 meta: Dict[str, Dict[str, Any]], *, max_lines: int, limit_label: str
                 ) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], Dict[str, int], int, int]:
    """解析一整批，产出逐条结果 + 四类计数。**只读**：不碰配置、不碰元数据。"""
    candidates, blank, comment = _split_lines(text)
    if len(candidates) > max_lines:
        raise HTTPException(
            status_code=400,
            detail=(f"{limit_label} 共 {len(candidates)} 条，超过上限 {max_lines} 条；"
                    f"一条都没有写入（不做静默截断）。请分批导入。"),
        )

    existing = _existing_index(proxies)
    items: List[Dict[str, Any]] = []
    errors: List[Dict[str, Any]] = []
    counts = {"created": 0, "skipped": 0, "failed": 0, "changed": 0}
    seen: Dict[Tuple[str, str, int, str], str] = {}

    for position, (lineno, raw) in enumerate(candidates, start=1):
        parsed, error = parse_proxy_line(raw, default_scheme)
        if parsed is None:
            counts["failed"] += 1
            masked_raw = mask_credentials(raw)
            failure = {"index": position, "line": lineno, "raw": masked_raw,
                       "message": error}
            errors.append(failure)
            # 失败项与成功项**键集合一致**：消费方（模板 / 下载清单 / 接口）不需要
            # 两套解析。§4.2.3 的 items[{index, name, action, message}] 同理。
            items.append({"index": position, "line": lineno, "id": "", "name": "",
                          "alias": "", "action": "failed", "message": error,
                          "raw": masked_raw, "scheme": "", "host": "", "port": 0,
                          "username": "", "note": "", "entry": "", "digest": "",
                          "_url": "", "_key": None})
            continue

        node_id = stable_id_of(parsed)
        alias = parsed.note or parsed.hostport
        known = existing.get(parsed.key)
        if parsed.key in seen:
            action = "skipped"
        elif known is None:
            action = "created"
        else:
            stored_note = _meta_text(meta.get(stable_id_of(known["parsed"]), {}).get("note"))
            stored_name = str(known["entry"].get("name") or "").strip()
            has_note = bool(parsed.note)
            action = "changed" if (parsed.url != known["parsed"].url or
                                    (has_note and (parsed.note != stored_note or stored_name != alias))) else "skipped"
        seen.setdefault(parsed.key, node_id)
        counts[action] += 1
        item = {
            "index": position,
            "line": lineno,
            "id": node_id,
            "name": alias,
            "alias": alias,
            "action": action,
            "message": "",
            "scheme": parsed.scheme,
            "host": parsed.host,
            "port": parsed.port,
            "username": parsed.username,
            "note": parsed.note,
            "entry": parsed.entry,
            "digest": digest_of(parsed.url),
            "raw": mask_credentials(raw),
            # 服务端专用：写入时用得到，出响应前一律剥掉（见 _public_item）。
            "_url": parsed.url,
            "_key": parsed.key,
        }
        items.append(item)

    counts["total"] = len(items)
    return items, errors, counts, blank, comment


def _public_item(item: Dict[str, Any]) -> Dict[str, Any]:
    return _public_row({key: value for key, value in item.items() if not key.startswith("_")})


def _evict_previews(now: float) -> None:
    for key in [key for key, value in _previews.items()
                if now - float(value.get("created_at") or 0) > PREVIEW_TTL_S]:
        _previews.pop(key, None)
    while len(_previews) > MAX_PREVIEWS:
        _previews.popitem(last=False)


def _store_preview(items, errors, counts, default_scheme, source, body_hash) -> str:
    now = time.time()
    _evict_previews(now)
    preview_id = "pv-" + secrets.token_hex(8)
    _previews[preview_id] = {
        "created_at": now,
        "items": items,
        "errors": errors,
        "counts": counts,
        "default_scheme": default_scheme,
        "source": source,
        "body_hash": body_hash,
    }
    return preview_id


async def _read_source(content: str, upload: Optional[UploadFile], source_label: str
                       ) -> Tuple[str, str]:
    """取回待解析文本；文件走扩展名 / 字节上限，超限与未覆盖形态都显式拒绝。"""
    if upload is None or not getattr(upload, "filename", ""):
        return str(content or ""), source_label
    name = str(upload.filename)
    extension = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if extension in ("xlsx", "xls", "xlsm"):
        raise HTTPException(
            status_code=400,
            detail=("暂不支持 Excel（." + extension + "）：解析 Excel 需要 openpyxl，"
                    "它不在本项目依赖里。请另存为 CSV 或每行一条的文本后重试。"),
        )
    if extension and extension not in TEXT_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=(f"不支持的文件类型 .{extension}；接受 "
                    + " / ".join("." + item for item in TEXT_EXTENSIONS)),
        )
    payload = await upload.read(UPLOAD_MAX_BYTES + 1)
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    if len(payload) > UPLOAD_MAX_BYTES:
        raise HTTPException(
            status_code=413,
            detail=(f"文件 {len(payload)} 字节超过上限 {UPLOAD_MAX_BYTES} 字节（4 MiB）；"
                    f"一条都没有写入（不做静默截断）。"),
        )
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise HTTPException(status_code=400, detail="文件不是 UTF-8 文本，无法解析") from None
    return text, f"file:{name}"


def _body_hash(text: str, default_scheme: str) -> str:
    return hashlib.sha256(f"{default_scheme}\n{text}".encode("utf-8")).hexdigest()


@_serialized_node_write
def _commit_items(items: Sequence[Dict[str, Any]], source: str, preview_id: str) -> Dict[str, int]:
    """把预览过的条目写进路由配置与元数据。**原地更新，不新建重复条目**（§5.3）。"""
    config = deepcopy(routing.get_routing_config() or {})
    proxies = [entry for entry in (config.get("proxies") or []) if isinstance(entry, dict)]
    try:
        raw = store.get_meta(META_KEY, strict=True)
        meta = json.loads(raw) if raw else {}
        if not isinstance(meta, dict) or any(not isinstance(v, dict) for v in meta.values()):
            raise ValueError("Invalid node metadata")
    except Exception:
        raise HTTPException(503, "节点元数据不可读，修改未保存") from None
    existing = _existing_index(proxies)
    taken = _names_in_use(proxies)
    counts = {"created": 0, "skipped": 0, "failed": 0, "changed": 0}

    changed_bindings = []
    for item in items:
        action = item["action"]
        counts[action] = counts.get(action, 0) + 1
        if action not in ("created", "changed"):
            continue
        node_id = item["id"]
        entry_meta = _touch_meta(meta, node_id)
        if item["note"]:
            entry_meta["note"] = item["note"]
        known = existing.get(item["_key"])
        if known is None:
            entry_meta["admission_required_at"] = time.time()
            entry = {"id": f"proxy-{len(proxies) + 1}",
                     "name": _unique_name(item["alias"], item["scheme"], node_id, taken),
                     "proxy_url": item["_url"]}
            proxies.append(entry)
            existing[item["_key"]] = {"entry": entry, "parsed": None}
        else:
            old_url = known["entry"]["proxy_url"]
            if old_url != item["_url"]:
                entry_meta["admission_required_at"] = time.time()
                known["entry"]["proxy_url"] = item["_url"]
                for token, binding in config.get("bindings", {}).items():
                    if binding.get("proxy_url") == old_url:
                        binding["proxy_url"] = item["_url"]
                        changed_bindings.append(token)
        if known is not None and item["note"]:
            # 命中已有条目：**原地更新**（§4.2.3 的「更新而非跳过」），不新建重复条目。
            taken.discard(str(known["entry"].get("name") or "").strip())
            known["entry"]["name"] = _unique_name(item["alias"], item["scheme"], node_id, taken)
            for token, binding in config.get('bindings', {}).items():
                if binding.get('proxy_url') == known['entry']['proxy_url']:
                    binding['proxy_name'] = known['entry']['name']
                    if token not in changed_bindings:
                        changed_bindings.append(token)

    config["proxies"] = proxies
    _save_node_state(config, meta=meta, changed_bindings=changed_bindings)
    audit.record(
        "node.imported",
        detail={"count": counts.get("created", 0), "outcome": "committed", "source": source},
    )
    logger.info(
        f"[admin][nodes] import committed: created={counts.get('created', 0)} "
        f"changed={counts.get('changed', 0)} skipped={counts.get('skipped', 0)} "
        f"failed={counts.get('failed', 0)} preview={preview_id}"
    )
    return counts


async def import_nodes(request: Request, phase: str = Form("preview"), content: str = Form(""),
                       preview_id: str = Form(""), idempotency_key: str = Form(""),
                       default_scheme: str = Form(DEFAULT_SCHEME),
                       file: Optional[UploadFile] = None, csrf_token: str = Form(""),
                       ) -> JSONResponse:
    """批量导入（两阶段，§5.1）：``preview`` 只解析不写入，``commit`` 才写。

    两阶段而不是一次提交：设计把「预览」列为不可省的第 3 阶段（现状完全没有），
    而且提交的是**预览过的那一份**，避免同一次粘贴解析两次得到两个结果。
    """
    _guard_write(request, csrf_token)
    phase = _plain(phase, "preview").strip().lower()
    if phase not in ("preview", "commit"):
        raise HTTPException(status_code=400, detail="phase 只支持 preview / commit")

    if phase == "commit":
        return _commit_preview(_plain(preview_id), _plain(idempotency_key))

    scheme = _plain(default_scheme, DEFAULT_SCHEME).strip().lower()
    text, source = await _read_source(_plain(content), file, "paste")
    max_lines = FILE_MAX_LINES if source != "paste" else PASTE_MAX_LINES
    limit_label = "文件" if source != "paste" else "粘贴内容"
    config = routing.get_routing_config() or {}
    proxies = [entry for entry in (config.get("proxies") or []) if isinstance(entry, dict)]
    items, errors, counts, blank, comment = _parse_batch(
        text, scheme, proxies, load_meta(), max_lines=max_lines, limit_label=limit_label)
    counts["total"] = len(items)
    counts["blank"] = blank
    counts["comment"] = comment
    preview_id = _store_preview(items, errors, counts, scheme, source, _body_hash(text, scheme))

    base = _base_path()
    return JSONResponse({
        "ok": True,
        "phase": "preview",
        "preview_id": preview_id,
        "source": source,
        "default_scheme": scheme or DEFAULT_SCHEME,
        "limits": {"paste_lines": PASTE_MAX_LINES, "file_bytes": UPLOAD_MAX_BYTES,
                   "file_lines": FILE_MAX_LINES},
        "counts": counts,
        "items": [_public_item(item) for item in items],
        "errors": errors,
        "warnings": [],
        "report_url": f"{base}/import/report?preview_id={preview_id}&fmt=csv",
    }, headers={"Cache-Control": "no-store"})


def _commit_preview(preview_id: str, idempotency_key: str) -> JSONResponse:
    key = (idempotency_key or "").strip()
    if not key:
        raise HTTPException(
            status_code=400,
            detail="导入是写操作，必须带幂等键（§5.7）：同一请求体重复提交只生效一次。",
        )
    record = _previews.get((preview_id or "").strip())
    if record is None:
        raise HTTPException(status_code=404, detail="预览已不存在（可能已过期），请重新解析")
    if time.time() - float(record.get("created_at") or 0) > PREVIEW_TTL_S:
        _previews.pop(preview_id, None)
        raise HTTPException(status_code=410, detail="预览已过期，请重新解析后再提交")

    now = time.time()
    for stale in [k for k, v in _idempotency.items()
                  if now - float(v.get("at") or 0) > IDEMPOTENCY_TTL_S]:
        _idempotency.pop(stale, None)
    prior = _idempotency.get(key)
    if prior is not None:
        if prior["body_hash"] != record["body_hash"]:
            raise HTTPException(status_code=409, detail="幂等键已被另一次导入使用")
        body = dict(prior["result"])
        body["idempotent_replay"] = True
        return JSONResponse(body, headers={"Cache-Control": "no-store"})

    counts = _commit_items(record["items"], record["source"], preview_id)
    counts["total"] = len(record["items"])
    body = {
        "ok": True,
        "phase": "commit",
        "preview_id": preview_id,
        "source": record["source"],
        "counts": counts,
        "items": [_public_item(item) for item in record["items"]],
        "errors": record["errors"],
        "warnings": [],
        "idempotent_replay": False,
    }
    _idempotency[key] = {"body_hash": record["body_hash"], "result": body, "at": now}
    while len(_idempotency) > MAX_IDEMPOTENCY:
        _idempotency.popitem(last=False)
    return JSONResponse(body, headers={"Cache-Control": "no-store"})


async def import_report(request: Request, preview_id: str = "", fmt: str = "csv") -> Response:
    """失败清单下载（§5.1 第 5 阶段）：行号 + 原文（脱敏）+ 原因。"""
    admin_gate.require_admin_auth(request)
    record = _previews.get((preview_id or "").strip())
    if record is None:
        raise HTTPException(status_code=404, detail="失败清单已不存在（可能已过期）")
    rows = [["行号", "原文（凭据已打码）", "失败原因"]]
    for failure in record["errors"]:
        rows.append([str(failure["line"]), failure["raw"], failure["message"]])
    filename = f"nodes-import-failed-{time.strftime('%Y%m%d-%H%M%S')}.csv"
    return Response(
        _csv_bytes(rows),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"',
                 "Cache-Control": "no-store"},
    )


# ----------------------------------------------------------------------- 订阅

async def _fetch_subscription(url: str) -> str:
    """拉取订阅源文本。上限与超时都在这里兜住；调用方只处理 HTTPException。"""
    from utils.Client import Client

    client = Client(proxy=None, timeout=20)
    try:
        response = await client.get(url)
        status = int(getattr(response, "status_code", 0) or 0)
        if status != 200:
            raise HTTPException(status_code=502, detail=f"订阅源返回 {status}")
        text = getattr(response, "text", "") or ""
        if len(text.encode("utf-8")) > UPLOAD_MAX_BYTES:
            raise HTTPException(status_code=413, detail=f"订阅源内容超过 {UPLOAD_MAX_BYTES} 字节上限")
        return text
    finally:
        try:
            await client.discard()
        except Exception as exc:  # noqa: BLE001 - 归还连接失败不影响已取到的正文
            logger.debug(f"[admin][nodes] subscription client discard failed: {type(exc).__name__}")


async def subscription_fetch(request: Request, url: str = Form(""),
                             default_scheme: str = Form(DEFAULT_SCHEME),
                             csrf_token: str = Form("")) -> JSONResponse:
    """「立即拉取」（§4.3.3）：产出差异报告；**被移除但仍有绑定的节点进待处理**。"""
    _guard_write(request, csrf_token)
    target = _plain(url).strip()
    scheme = urlsplit(target).scheme.lower()
    if scheme not in ("http", "https"):
        raise HTTPException(
            status_code=400,
            detail="订阅 URL 只支持 http / https（按 URL 取任意协议不在设计覆盖范围内）",
        )

    try:
        text = await _fetch_subscription(target)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 - 拉取失败是有界的外部错误
        logger.warning(f"[admin][nodes] subscription fetch failed: {type(exc).__name__}")
        raise HTTPException(status_code=502, detail="订阅源拉取失败（网络错误或超时）") from None

    config = routing.get_routing_config() or {}
    proxies = [entry for entry in (config.get("proxies") or []) if isinstance(entry, dict)]
    meta = load_meta()
    bind_counts = _binding_counts(config.get("bindings") or {})
    items, errors, counts, blank, comment = _parse_batch(
        text, _plain(default_scheme, DEFAULT_SCHEME).strip().lower(), proxies, meta,
        max_lines=FILE_MAX_LINES, limit_label="订阅清单")

    incoming = {item["_key"]: item for item in items if item.get("_key")}
    existing = _existing_index(proxies)
    created, changed, removed, pending, restored = [], [], [], [], []
    updated_meta = dict(meta)
    updated_proxies = list(proxies)

    for key, item in incoming.items():
        known = existing.get(key)
        if known is None:
            created.append(item)
            continue
        # 又回到订阅源 = 撤销「待处理」：否则一条被标过的节点会永远挂着那个标签。
        node_id = stable_id_of(known["parsed"])
        entry_meta = updated_meta.get(node_id)
        if isinstance(entry_meta, dict) and entry_meta.get("pending_removal"):
            entry_meta.pop("pending_removal", None)
            entry_meta.pop("pending_reason", None)
            entry_meta["updated_at"] = time.time()
            restored.append({"id": node_id,
                             "alias": str(known["entry"].get("name") or ""),
                             "host": known["parsed"].host, "port": known["parsed"].port,
                             "entry": known["parsed"].entry})
        if item["note"] and item["name"] != str(known["entry"].get("name") or "").strip():
            changed.append(item)

    for key, known in existing.items():
        if key in incoming:
            continue
        url_value = str(known["entry"].get("proxy_url") or "").strip()
        node_id = stable_id_of(known["parsed"], url_value)
        parsed = known["parsed"]
        host = parsed.host if parsed else ""
        port = parsed.port if parsed else 0
        if bind_counts.get(url_value, 0) > 0:
            # §4.3.3：仍有绑定账号 → 进「待处理」，不静默删除。
            entry_meta = _touch_meta(updated_meta, node_id)
            entry_meta["pending_removal"] = True
            entry_meta["pending_reason"] = "订阅源已移除但仍绑定账号"
            pending.append({"id": node_id, "alias": str(known["entry"].get("name") or ""),
                            "host": host, "port": port,
                            "entry": parsed.entry if parsed else UNAVAILABLE,
                            "bound_account_count": bind_counts.get(url_value, 0)})
            continue
        removed.append({"id": node_id, "alias": str(known["entry"].get("name") or ""),
                        "host": host, "port": port,
                        "entry": parsed.entry if parsed else UNAVAILABLE})
        updated_proxies = [entry for entry in updated_proxies if entry is not known["entry"]]
        updated_meta.pop(node_id, None)

    taken = _names_in_use(updated_proxies)
    if created or changed:
        for item in created:
            updated_proxies.append({
                "id": f"proxy-{len(updated_proxies) + 1}",
                "name": _unique_name(item["alias"], item["scheme"], item["id"], taken),
                "proxy_url": item["_url"],
            })
            entry_meta = _touch_meta(updated_meta, item["id"])
            if item["note"]:
                entry_meta["note"] = item["note"]
        for item in changed:
            known = existing[item["_key"]]
            taken.discard(str(known["entry"].get("name") or "").strip())
            known["entry"]["name"] = _unique_name(item["alias"], item["scheme"],
                                                  item["id"], taken)
            entry_meta = _touch_meta(updated_meta, item["id"])
            entry_meta["note"] = item["note"] or entry_meta.get("note", "")

    config["proxies"] = updated_proxies
    routing.save_routing_config(config)
    save_meta(updated_meta)
    audit.record("node.subscription_fetched", detail={
        "count": len(created), "outcome": f"removed:{len(removed)}",
        "source": digest_of(target),
    })
    logger.info(
        f"[admin][nodes] subscription diff: +{len(created)} -{len(removed)} "
        f"~{len(changed)} pending={len(pending)}"
    )
    return JSONResponse({
        "ok": True,
        "url_digest": digest_of(target),
        "counts": {"created": len(created), "removed": len(removed),
                   "changed": len(changed), "pending": len(pending),
                   "restored": len(restored),
                   "failed": counts["failed"], "total": counts["total"],
                   "blank": blank, "comment": comment},
        "created": [_public_item(item) for item in created],
        "changed": [_public_item(item) for item in changed],
        "removed": removed,
        "pending": pending,
        "restored": restored,
        "errors": errors,
        "note": ("被移除但仍绑定账号的节点进入「待处理」，不会自动删除；"
                 "由运营者决定迁移还是保留"),
    }, headers={"Cache-Control": "no-store"})


# ----------------------------------------------------------------- 单条操作

def _row_by_id(node_id: str) -> Dict[str, Any]:
    wanted = _plain(node_id).strip()
    if not wanted:
        raise HTTPException(status_code=400, detail="缺少 node_id")
    for row in _all_rows_sync():
        if row["id"] == wanted:
            return row
    raise HTTPException(status_code=404, detail="找不到该代理")


def _all_rows_sync() -> List[Dict[str, Any]]:
    """同步取一份完整列表（供单条操作用；``collect_nodes`` 只是它的异步外壳）。"""
    config = routing.get_routing_config() or {}
    proxies = [entry for entry in (config.get("proxies") or []) if isinstance(entry, dict)]
    snapshots, nodes_available = _node_snapshot()
    meta = load_meta()
    bindings = config.get("bindings") or {}
    bind_counts = _binding_counts(bindings)
    bind_anons = _binding_anons(bindings)
    return [_build_row(entry, bind_counts, snapshots, nodes_available, meta,
                       bind_anons)
            for entry in proxies]


async def test_node(request: Request, node_id: str = Form(""), csrf_token: str = Form("")
                    ) -> JSONResponse:
    """单条测速（§4.3.4）：立即执行，展示延迟；失败展示 ``timeout``。

    走的是生产探测的同一条路径（``proxy_probe.probe_all`` + ``node_probe.probe_node``），
    因此手动测速也会驱动节点状态机 —— 测了一次成功，恢复窗口就真的开始走。
    """
    _guard_write(request, csrf_token)
    row = _row_by_id(node_id)
    config = routing.get_routing_config() or {}
    url = ""
    for entry in (config.get("proxies") or []):
        if not isinstance(entry, dict):
            continue
        parsed, raw_url = _existing_identity(entry)
        if stable_id_of(parsed, raw_url) == row["id"]:
            url = raw_url
            break
    if not url:
        raise HTTPException(status_code=404, detail="找不到该代理的连接串")
    from utils import proxy_probe

    evacuate = None
    try:
        from utils.antiban import bucket as antiban_bucket
        evacuate = antiban_bucket.evacuate_node
    except Exception:  # noqa: BLE001 - antiban 未启用时没有迁出回调
        evacuate = None
    await proxy_probe.probe_all([url], node_probe.throttled(node_probe.probe_node),
                                evacuate=evacuate)
    fresh = _row_by_id(row["id"])
    return JSONResponse({
        "ok": True,
        "id": fresh["id"],
        "digest": fresh["digest"],
        "latency_display": fresh["latency_display"],
        "latency_state": fresh["latency_state"],
        "latency_grade": fresh["latency_grade"],
        "state": fresh["state"],
        "state_display": fresh["state_display"],
        "success_rate_display": fresh["success_rate_display"],
        "last_checked_display": fresh["last_checked_display"],
    }, headers={"Cache-Control": "no-store"})


def _existing_identity(entry: Dict[str, Any]) -> Tuple[Optional[ParsedProxy], str]:
    url = str(entry.get("proxy_url") or "").strip()
    parsed, _ = parse_proxy_line(url, "")
    if parsed is None:
        parsed, _ = parse_proxy_line(url, DEFAULT_SCHEME)
    return parsed, url


async def reveal_node(request: Request, node_id: str = Form(""), csrf_token: str = Form("")
                      ) -> JSONResponse:
    """按需查看单条明文（§4.2.4）：**独立动作 + 独立审计事件**。

    列表永远只渲染打码值；这里返回的明文给前端写剪贴板，不落库、不渲染、不进日志。
    """
    _guard_write(request, csrf_token)
    row = _row_by_id(node_id)
    config = routing.get_routing_config() or {}
    for entry in (config.get("proxies") or []):
        if not isinstance(entry, dict):
            continue
        parsed, url = _existing_identity(entry)
        if stable_id_of(parsed, url) == row["id"]:
            audit.record("node.revealed", subject=audit.subject_id(row["digest"]),
                         detail={"count": 1, "source": "reveal"})
            return JSONResponse({"ok": True, "id": row["id"], "digest": row["digest"],
                                 "proxy_url": url},
                                headers={"Cache-Control": "no-store"})
    raise HTTPException(status_code=404, detail="找不到该代理")


async def edit_node(request: Request, node_id: str = Form(""), alias: str = Form(""),
                    note: str = Form(""), country: str = Form(""), ptype: str = Form(""),
                    provider: str = Form(""), tags: str = Form(""), group: str = Form(""),
                    csrf_token: str = Form("")) -> JSONResponse:
    """编辑元数据（§4.3.6）。别名之外全部是元数据；**凭据本体不走这条路径**。"""
    _guard_write(request, csrf_token)
    row = _row_by_id(node_id)
    config = routing.get_routing_config() or {}
    proxies = [entry for entry in (config.get("proxies") or []) if isinstance(entry, dict)]
    meta = load_meta()
    entry_meta = _touch_meta(meta, row["id"])
    for key, value in (("note", _plain(note)), ("country", _plain(country)),
                       ("proxy_type", _plain(ptype)), ("provider", _plain(provider)),
                       ("group", _plain(group))):
        text = str(value).strip()[:200]
        if text:
            entry_meta[key] = text
        else:
            entry_meta.pop(key, None)
    tag_list = _tags_of(_plain(tags))
    if tag_list:
        entry_meta["tags"] = tag_list
    else:
        entry_meta.pop("tags", None)

    alias_text = _plain(alias).strip()[:200]
    if alias_text:
        taken = _names_in_use(proxies)
        for entry in proxies:
            parsed, url = _existing_identity(entry)
            if stable_id_of(parsed, url) != row["id"]:
                continue
            taken.discard(str(entry.get("name") or "").strip())
            entry["name"] = _unique_name(alias_text, parsed.scheme if parsed else "",
                                         row["id"], taken)
            break

    config["proxies"] = proxies
    routing.save_routing_config(config)
    save_meta(meta)
    audit.record("node.edited", subject=audit.subject_id(row["digest"]),
                 detail={"count": 1, "source": "edit"})
    fresh = _row_by_id(row["id"])
    return JSONResponse({"ok": True, "id": fresh["id"], "alias": fresh["alias"],
                         "entry": fresh["entry"], "country": fresh["country_display"],
                         "proxy_type": fresh["proxy_type_display"],
                         "provider": fresh["provider_display"], "tags": fresh["tags"],
                         "note": fresh["note_display"]},
                        headers={"Cache-Control": "no-store"})


async def set_disabled(request: Request, node_id: str = Form(""), disabled: str = Form("true"),
                       csrf_token: str = Form("")) -> JSONResponse:
    """人工停用 / 启用（§4.3.1 的 ``disabled``）。

    这是 operator 控制的持久开关，与上游的 ``unusable`` 是两个独立事实：一个是
    我们关的（需要人开），一个是上游关的（等它自愈）。合并成一个枚举会让处置动作
    无从判断（§4.2.1 第 2 条）。
    """
    _guard_write(request, csrf_token)
    row = _row_by_id(node_id)
    flag = _plain(disabled).strip().lower() in ("1", "true", "yes", "on")
    meta = load_meta()
    entry_meta = _touch_meta(meta, row["id"])
    if flag:
        entry_meta["disabled"] = True
    else:
        entry_meta.pop("disabled", None)
    save_meta(meta)
    audit.record("node.disabled" if flag else "node.enabled",
                 subject=audit.subject_id(row["digest"]),
                 detail={"count": 1, "status": "disabled" if flag else "enabled"})
    fresh = _row_by_id(row["id"])
    return JSONResponse({"ok": True, "id": fresh["id"], "state": fresh["state"],
                         "state_display": fresh["state_display"],
                         "disabled": fresh["disabled"]},
                        headers={"Cache-Control": "no-store"})


async def delete_node(request: Request, node_id: str = Form(""), reason: str = Form(""),
                      confirm: str = Form(""), csrf_token: str = Form("")) -> JSONResponse:
    """删除（§4.3.6）：二次确认（输入 id）+ 先检查绑定 + 填原因 + 审计。

    有绑定账号时**默认拒绝**并给出影响面 —— 删除一条仍有账号在用的出口，等于让那些
    账号下一次请求就打在一个不存在的节点上。
    """
    _guard_write(request, csrf_token)
    row = _row_by_id(node_id)
    bound = int(row["bound_account_count"])
    if bound > 0:
        raise HTTPException(
            status_code=409,
            detail=f"该代理仍有 {bound} 个绑定账号，已拒绝删除。请先迁移这些账号或强制解绑。",
        )
    text = _plain(reason).strip()
    if not text:
        raise HTTPException(status_code=400, detail="删除必须填写原因（写入审计）")
    if _plain(confirm).strip() != row["id"]:
        raise HTTPException(status_code=400,
                            detail=f"请输入该代理的 ID（{row['id']}）以确认删除")

    config = routing.get_routing_config() or {}
    proxies = [entry for entry in (config.get("proxies") or []) if isinstance(entry, dict)]
    kept = []
    for entry in proxies:
        parsed, url = _existing_identity(entry)
        if stable_id_of(parsed, url) != row["id"]:
            kept.append(entry)
    meta = load_meta()
    removed = next((entry for entry in proxies if stable_id_of(*_existing_identity(entry)) == row['id']), None)
    if removed:
        # Private restore material stays in the authenticated database, never in a GET payload.
        store.set_meta('proxy.deleted.' + row['id'], json.dumps({'entry': removed, 'meta': meta.get(row['id'], {}), 'at': time.time()}))
    meta.pop(row["id"], None)
    config = deepcopy(config)
    config["proxies"] = kept
    _save_node_state(config, meta=meta)
    audit.record("node.deleted", subject=audit.subject_id(row["digest"]),
                 detail={"count": 1, "reason": text})
    return JSONResponse({"ok": True, "id": row["id"]}, headers={"Cache-Control": "no-store"})


async def restore_node(request: Request, node_id: str = Form(""), csrf_token: str = Form("")):
    _guard_write(request, csrf_token)
    with _node_write_lock:
        raw = store.get_meta('proxy.deleted.' + _plain(node_id), strict=True)
        if not raw:
            raise HTTPException(404, '没有可恢复的节点记录')
        saved = json.loads(raw)
        config = deepcopy(routing.get_routing_config() or {})
        for entry in config.get('proxies', []):
            if stable_id_of(*_existing_identity(entry)) == node_id or entry.get('name') == saved['entry'].get('name'):
                raise HTTPException(409, '当前已存在同身份或同名节点，恢复不会覆盖后来变更')
        config.setdefault('proxies', []).append(saved['entry'])
        meta = load_meta()
        meta[node_id] = {**saved['meta'], 'admission_required_at': time.time()}
        _save_node_state(config, meta=meta)
        with store._WRITE_LOCK, store._connect() as conn:
            conn.execute('DELETE FROM meta WHERE key=?', ('proxy.deleted.' + node_id,))
    audit.record('node.restored', detail={'count':1,'status':node_id})
    return JSONResponse({'ok':True,'id':node_id})


# ----------------------------------------------------------------------- 导出

EXPORT_COLUMNS: Tuple[str, ...] = ("ID", "别名", "类型", "协议", "入口", "国家", "状态",
                                   "延迟", "成功率", "绑定账号数", "最后检测", "备注",
                                   "供应商")


def _export_rows(rows: Sequence[Dict[str, Any]]) -> List[List[str]]:
    """脱敏档（默认）：入口列只给 ``user:••••@host:port`` 或 ``host:port``。"""
    out = [list(EXPORT_COLUMNS)]
    for row in rows:
        out.append([
            row["id"], row["alias"], row["proxy_type"], row["scheme"], row["entry"],
            row["country"], row["state"], row["latency_display"],
            row["success_rate_display"], str(row["bound_account_count"]),
            row["last_checked_display"], row["note"], row["provider"],
        ])
    return out


def _export_rows_full(rows: Sequence[Dict[str, Any]], lookup: Dict[str, str]) -> List[List[str]]:
    """含凭据档：入口列写成完整连接串。凭据只在这一条路径上出现，且必须先过 step-up。"""
    out = [list(EXPORT_COLUMNS)]
    for row in rows:
        out.append([
            row["id"], row["alias"], row["proxy_type"], row["scheme"],
            lookup.get(row["id"], row["entry"]), row["country"], row["state"],
            row["latency_display"], row["success_rate_display"],
            str(row["bound_account_count"]), row["last_checked_display"],
            row["note"], row["provider"],
        ])
    return out


def _url_lookup() -> Dict[str, str]:
    lookup: Dict[str, str] = {}
    config = routing.get_routing_config() or {}
    for entry in (config.get("proxies") or []):
        if not isinstance(entry, dict):
            continue
        parsed, url = _existing_identity(entry)
        lookup[stable_id_of(parsed, url)] = url
    return lookup


def _render_export(rows: Sequence[Dict[str, Any]], *, fmt: str, mode: str,
                   with_credentials: bool, scope: str) -> Response:
    stamp = time.strftime("%Y%m%d-%H%M%S")
    lookup = _url_lookup() if with_credentials else {}
    if fmt == "json":
        payload = {
            "exported_at": int(time.time()),
            "mode": mode,
            "scope": scope,
            "includes_credentials": with_credentials,
            "count": len(rows),
            "nodes": [{
                "id": row["id"], "alias": row["alias"], "type": row["proxy_type"],
                "scheme": row["scheme"],
                "entry": lookup.get(row["id"], row["entry"]),
                "country": row["country"], "state": row["state"],
                "latency": row["latency_display"], "success_rate": row["success_rate_display"],
                "bound_account_count": row["bound_account_count"],
                "last_checked": row["last_checked_display"], "note": row["note"],
                "provider": row["provider"],
            } for row in rows],
        }
        body = json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")
        media = "application/json; charset=utf-8"
    else:
        rows_out = (_export_rows_full(rows, lookup) if with_credentials else _export_rows(rows))
        body = _csv_bytes(rows_out)
        media = "text/csv; charset=utf-8"
    name = f"nodes-{'full' if with_credentials else mode}-{stamp}.{fmt}"
    return Response(body, media_type=media, headers={
        "Content-Disposition": f'attachment; filename="{name}"',
        "Cache-Control": "no-store",
    })


async def export_masked(request: Request, mode: str = "masked", fmt: str = "csv",
                        state: str = "", ptype: str = "", country: str = "", group: str = "",
                        tag: str = "", bindings: str = "", q: str = "", sort: str = "",
                        direction: str = "") -> Response:
    """脱敏导出（§5.4 的「全量脱敏」与「当前筛选结果」两档，默认档）。"""
    admin_gate.require_admin_auth(request)
    mode = (mode or "masked").strip().lower()
    fmt = (fmt or "csv").strip().lower()
    if mode not in ("masked", "filtered"):
        raise HTTPException(status_code=400, detail="mode 只支持 masked / filtered")
    if fmt not in ("csv", "json"):
        raise HTTPException(status_code=400, detail="fmt 只支持 csv / json")
    result = await collect_nodes({"state": state, "type": ptype, "country": country,
                                  "group": group, "tag": tag, "bindings": bindings, "q": q},
                                 {"key": sort, "dir": direction})
    rows = result["rows"]
    audit.record("node.exported", detail={"count": len(rows), "source": mode,
                                          "status": "masked"})
    return _render_export(rows, fmt=fmt, mode=mode, with_credentials=False, scope=mode)


async def export_credentials(request: Request, password: str = Form(""), count: str = Form(""),
                             fmt: str = Form("csv"), mode: str = Form("full"),
                             state: str = Form(""), ptype: str = Form(""),
                             country: str = Form(""), group: str = Form(""),
                             tag: str = Form(""), bindings: str = Form(""), q: str = Form(""),
                             csrf_token: str = Form("")) -> Response:
    """含凭据导出（§4.2.4 / §5.4）：**二次验证 + 输入式强确认 + 必写审计**。

    两道闸门都不能省：重新验证管理员身份（step-up，判据是「存在一次额外的身份再
    验证」），以及输入式强确认（§4.2.5：导出含凭据要求输入数量才能提交）。
    """
    _guard_write(request, csrf_token)
    secrets_list = admin_gate.get_admin_secrets()
    supplied = _plain(password)
    if not secrets_list or not any(
            hmac.compare_digest(supplied.encode("utf-8"), secret.encode("utf-8"))
            for secret in secrets_list):
        audit.record("node.exported_credentials", ok=False, detail={"count": 0,
                                                                   "status": "refused"})
        raise HTTPException(status_code=403, detail="二次验证失败：需要重新输入管理口令")

    fmt = _plain(fmt, "csv").strip().lower()
    mode = _plain(mode, "full").strip().lower()
    if fmt not in ("csv", "json"):
        raise HTTPException(status_code=400, detail="fmt 只支持 csv / json")
    if mode not in ("full", "filtered"):
        raise HTTPException(status_code=400, detail="mode 只支持 full / filtered")
    result = await collect_nodes({"state": state, "type": ptype, "country": country,
                                  "group": group, "tag": tag, "bindings": bindings, "q": q},
                                 {"key": "", "dir": ""})
    rows = result["rows"]
    expected = str(len(rows))
    if _plain(count).strip() != expected:
        raise HTTPException(
            status_code=400,
            detail=f"输入式强确认未通过：本次导出共 {expected} 条，请输入 {expected} 才能提交",
        )
    audit.record("node.exported_credentials", detail={"count": len(rows),
                                                      "source": mode, "status": "granted"})
    logger.info(f"[admin][nodes] credentials export granted: {len(rows)} row(s), mode={mode}")
    return _render_export(rows, fmt=fmt, mode=mode, with_credentials=True, scope=mode)


# ----------------------------------------------------------------------- 页面

def _base_path() -> str:
    return f"/{api_prefix}/admin/nodes" if api_prefix else "/admin/nodes"


def _guard_write(request: Request, csrf_token: str) -> None:
    """写操作的统一闸门：管理鉴权（含 IP 白名单）+ CSRF（§4.0）。"""
    admin_gate.require_admin_auth(request)
    user_csrf.verify(request, _plain(csrf_token))


async def page(request: Request, state: str = "", ptype: str = "", country: str = "",
               group: str = "", tag: str = "", bindings: str = "", q: str = "",
               sort: str = "", direction: str = "") -> HTMLResponse:
    """代理管理页。与其余后台页同一道闸门、同一套布局、不缓存。"""
    admin_gate.require_ip_whitelist(request)
    admin_gate.check_rate_limit(f"admin-page:{admin_gate.get_client_key(request)}", 60, 60)
    if not admin_gate.get_admin_secrets():
        raise HTTPException(
            status_code=503,
            detail="Admin backend disabled: ADMIN_PASSWORD is not configured.",
        )
    if not admin_gate.is_admin_authorized(request):
        return RedirectResponse(url=admin_gate.admin_login_path(), status_code=302)

    result = await collect_nodes(
        {"state": state, "type": ptype, "country": country, "group": group, "tag": tag,
         "bindings": bindings, "q": q},
        {"key": sort, "dir": direction},
    )
    return templates.TemplateResponse(
        "admin_nodes.html" if request.query_params.get('legacy') == '1' else "admin_proxy_workspace.html",
        {
            "request": request,
            "api_prefix": api_prefix,
            "nav_active": "nodes",
            "admin_root": f"/{api_prefix}/admin" if api_prefix else "/admin",
            "nodes_path": _base_path(),
            "result": result,
            "rows": result["rows"],
            "filters": result["filters"],
            "options": result["filter_options"],
            "sort": result["sort"],
            "sources": result["sources"],
            "pending": result["pending"],
            "schemes": SUPPORTED_SCHEMES,
            "default_scheme": DEFAULT_SCHEME,
            "limits": {"paste_lines": PASTE_MAX_LINES, "file_bytes": UPLOAD_MAX_BYTES,
                       "file_lines": FILE_MAX_LINES},
            "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "probe_interval_s": int(getattr(configs, "node_probe_interval_s", 0) or 0),
            "migrate_dwell_s": int(getattr(configs, "node_migrate_dwell_s", 0) or 0),
            "migrations": node_migrations.list_migrations(50),
        },
        headers={"Cache-Control": "no-store"},
    )


async def data(request: Request, state: str = "", ptype: str = "", country: str = "",
               group: str = "", tag: str = "", bindings: str = "", q: str = "",
               sort: str = "", direction: str = "") -> JSONResponse:
    """§6.2 ``GET /admin/api/nodes``：lite DTO，只给打码值与不可逆摘要。"""
    admin_gate.require_admin_auth(request)
    result = await collect_nodes(
        {"state": state, "type": ptype, "country": country, "group": group, "tag": tag,
         "bindings": bindings, "q": q},
        {"key": sort, "dir": direction},
    )
    return JSONResponse({
        "rows": [_public_row(row) for row in result["rows"]],
        "total": result["total"],
        "in_fleet": result["in_fleet"],
        "columns": result["columns"],
        "sortable": result["sortable"],
        "filters": result["filters"],
        "sort": result["sort"],
        "sources": result["sources"],
        "filter_options": result["filter_options"],
    }, headers={"Cache-Control": "no-store"})




# ------------------------------------------------------------- W6-G 测速 / 分配 / 迁移 / 凭据

def _split_ids(raw: str) -> List[str]:
    text = _plain(raw)
    return [part.strip() for part in re.split(r"[,;\s]+", text) if part.strip()]


def _entry_by_id(node_id: str) -> Tuple[Dict[str, Any], Optional[ParsedProxy], str]:
    wanted = _plain(node_id).strip()
    if not wanted:
        raise HTTPException(status_code=400, detail="缺少 node_id")
    config = routing.get_routing_config() or {}
    for entry in (config.get("proxies") or []):
        if not isinstance(entry, dict):
            continue
        parsed, url = _existing_identity(entry)
        if stable_id_of(parsed, url) == wanted:
            return entry, parsed, url
    raise HTTPException(status_code=404, detail="找不到该代理")


def _url_by_id(node_id: str) -> str:
    return _entry_by_id(node_id)[2]


def _name_by_id(node_id: str) -> str:
    entry, parsed, _url = _entry_by_id(node_id)
    return str(entry.get("name") or "").strip() or (parsed.hostport if parsed else node_id)


def _pool_href(anon: str) -> str:
    root = f"/{api_prefix}/admin/pool" if api_prefix else "/admin/pool"
    return f"{root}?account={anon}"


def _bound_tokens_for_url(url: str) -> List[str]:
    config = routing.get_routing_config() or {}
    tokens: List[str] = []
    for token, binding in (config.get("bindings") or {}).items():
        if not token or not isinstance(binding, dict):
            continue
        if str(binding.get("proxy_url") or "").strip() == url:
            tokens.append(str(token))
    return tokens


def _resolve_token(account: str) -> str:
    text = _plain(account).strip()
    if not text:
        raise HTTPException(status_code=400, detail="缺少 account")
    config = routing.get_routing_config() or {}
    bindings = config.get("bindings") or {}
    if text in bindings:
        return text
    for token in bindings:
        if anon_id(str(token)) == text:
            return str(token)
    from contextlib import closing
    with closing(store._connect()) as conn:
        for (token,) in conn.execute('SELECT token FROM accounts'):
            if anon_id(token) == text:
                return token
    raise HTTPException(status_code=404, detail="找不到该账号")


def _candidate_urls(*, healthy_only: bool = True) -> List[str]:
    urls: List[str] = []
    for row in _all_rows_sync():
        if healthy_only and not row.get("assignable"):
            continue
        try:
            urls.append(_url_by_id(row["id"]))
        except HTTPException:
            continue
    return urls


def _bind_token_to_url(token: str, dest_url: str, dest_name: str) -> None:
    from contextlib import closing
    from utils.antiban import state as protection_state, concurrency, protection
    with _node_write_lock:
        config = deepcopy(routing.get_routing_config() or {})
        with closing(store._connect()) as conn:
            tokens = {r[0] for r in conn.execute('SELECT token FROM accounts')}
        tokens.update(config.get('bindings', {}))
        tokens.add(token)
        identity = protection_state.key(token)
        siblings = [t for t in tokens if protection_state.key(t) == identity]
        if any(concurrency.in_flight(t) or protection.background_research(t, concurrency.active_executions) for t in siblings):
            raise HTTPException(409, '账号仍有进行中的请求或研究，请结束后重新分配')
        old = config.get('bindings', {}).get(token, {}).get('proxy_url', '')
        for sibling in siblings:
            previous = config.setdefault('bindings', {}).setdefault(sibling, {})
            previous.update(proxy_url=dest_url, proxy_name=dest_name,
                            group=previous.get('group') or routing.resolve_group_name(config,dest_name,dest_url),
                            updated_at=routing.utc_now())
        migration = None
        if old and old != dest_url:
            migration = {'at':time.time(),'actor':'operator','accounts':[anon_id(t) for t in siblings],
                         'from_id':stable_id_of(parse_proxy_line(old)[0],old),
                         'to_id':stable_id_of(parse_proxy_line(dest_url)[0],dest_url),'reason':'管理员分配'}
        _save_node_state(config,changed_bindings=siblings,migration=migration)


def _result_item(node_id: str) -> Dict[str, Any]:
    try:
        row = _row_by_id(node_id)
    except HTTPException:
        return {"id": node_id, "latency_display": TIMEOUT_LABEL, "latency_state": "timeout"}
    return {
        "id": row["id"],
        "digest": row["digest"],
        "latency_display": row["latency_display"],
        "latency_state": row["latency_state"],
        "latency_grade": row["latency_grade"],
        "state": row["state"],
    }


def _public_task(task: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "task_id": task["id"],
        "status": task["status"],
        "total": task["total"],
        "done": task["done"],
        "results": list(task.get("results") or []),
        "node_ids": list(task.get("node_ids") or []),
        "created_at": task.get("created_at"),
    }


def _persist_task(task):
    from contextlib import closing
    value = {**_public_task(task), 'id': task['id']}
    with store._WRITE_LOCK, closing(store._connect()) as conn, conn:
        conn.execute('INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                     ('proxy.task.' + task['id'], json.dumps(value)))
        conn.execute("DELETE FROM meta WHERE key LIKE 'proxy.task.%' AND key NOT IN (SELECT key FROM meta WHERE key LIKE 'proxy.task.%' ORDER BY json_extract(value,'$.created_at') DESC LIMIT ?)", (MAX_TASKS,))


def _evict_tasks(now: Optional[float] = None) -> None:
    ts = time.time() if now is None else float(now)
    stale = [key for key, value in _tasks.items()
             if ts - float(value.get("created_at") or 0) > TASK_TTL_S]
    for key in stale:
        _tasks.pop(key, None)
    while len(_tasks) > MAX_TASKS:
        _tasks.popitem(last=False)


def _task_or_404(task_id: str) -> Dict[str, Any]:
    wanted = _plain(task_id).strip()
    task = _tasks.get(wanted)
    if task is None:
        raw = store.get_meta('proxy.task.' + wanted, strict=True)
        if not raw:
            raise HTTPException(status_code=404, detail="找不到该任务")
        task = json.loads(raw)
        task['cancel'] = threading.Event()
        if task['status'] in ('queued', 'running'):
            task['status'] = 'interrupted'
            _persist_task(task)
        _tasks[wanted] = task
    return task


async def _probe_one(url: str) -> None:
    evacuate = None
    try:
        from utils.antiban import bucket as antiban_bucket
        evacuate = antiban_bucket.evacuate_node
    except Exception:  # noqa: BLE001 - antiban 未启用时没有迁出回调
        evacuate = None
    await proxy_probe.probe_all([url], node_probe.probe_node, evacuate=evacuate)


async def _run_batch_test(task_id: str, jobs: List[Tuple[str, str]]) -> None:
    task = _tasks.get(task_id)
    if task is None:
        return
    with _tasks_lock:
        if not task["cancel"].is_set():
            task["status"] = "running"
    limit = max(1, int(BATCH_TEST_CONCURRENCY))
    semaphore = asyncio.Semaphore(limit)

    async def one(node_id: str, url: str) -> None:
        if task["cancel"].is_set():
            return
        async with semaphore:
            if task["cancel"].is_set():
                return
            try:
                await _probe_one(url)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 单条失败记 timeout，不毁整批
                logger.warning(f"[admin][nodes] batch probe failed: {type(exc).__name__}")
            if task["cancel"].is_set():
                # 进行中的这一条已经跑完，仍记入结果，但不继续排队。
                pass
            item = _result_item(node_id)
            with _tasks_lock:
                task["results"].append(item)
                task["done"] = len(task["results"])
                _persist_task(task)

    try:
        await asyncio.gather(*(one(node_id, url) for node_id, url in jobs))
        with _tasks_lock:
            task["status"] = "cancelled" if task["cancel"].is_set() else "done"
    except Exception as exc:  # noqa: BLE001 - 工作线程失败不回主请求
        logger.error(f"[admin][nodes] batch test crashed: {type(exc).__name__}")
        with _tasks_lock:
            task["status"] = "cancelled" if task["cancel"].is_set() else "failed"
    finally:
        _persist_task(task)


def _spawn_batch_test(task_id: str, jobs: List[Tuple[str, str]]) -> None:
    def runner() -> None:
        try:
            asyncio.run(_run_batch_test(task_id, jobs))
        except Exception as exc:  # noqa: BLE001 - 线程顶层兜底
            logger.error(f"[admin][nodes] batch test thread failed: {type(exc).__name__}")
            task = _tasks.get(task_id)
            if task is not None:
                with _tasks_lock:
                    if task["status"] in ("queued", "running"):
                        task["status"] = "failed"

    threading.Thread(target=runner, name=f"nodes-test-{task_id}", daemon=True).start()


async def batch_test_nodes(request: Request, node_ids: str = Form(""),
                           csrf_token: str = Form("")) -> JSONResponse:
    """批量测速（§4.3.4 / B10）：排队、进度、可取消、刷新不丢。"""
    _guard_write(request, csrf_token)
    ids = list(dict.fromkeys(_split_ids(node_ids)))
    if not ids:
        raise HTTPException(status_code=400, detail="缺少 node_ids")
    jobs: List[Tuple[str, str]] = []
    for node_id in ids:
        _entry, _parsed, url = _entry_by_id(node_id)
        jobs.append((node_id, url))
    with _tasks_lock:
        _evict_tasks()
        task_id = "tk-" + secrets.token_hex(8)
        _tasks[task_id] = {
            "id": task_id,
            "status": "queued",
            "total": len(jobs),
            "done": 0,
            "results": [],
            "cancel": threading.Event(),
            "created_at": time.time(),
            "node_ids": ids,
        }
        task = _tasks[task_id]
        _persist_task(task)
    _spawn_batch_test(task_id, jobs)
    audit.record("node.batch_tested", detail={"count": len(jobs), "source": "batch"})
    return JSONResponse({"ok": True, **_public_task(task)},
                        headers={"Cache-Control": "no-store"})


async def get_task(request: Request, task_id: str) -> JSONResponse:
    """§5.6 长任务进度：第二次 GET 仍能拿到同一份。"""
    if task_id.startswith("pt-"):
        from gateway import admin_pool
        return await admin_pool.get_task(request, task_id)
    admin_gate.require_admin_auth(request)
    task = _task_or_404(task_id)
    return JSONResponse(_public_task(task), headers={"Cache-Control": "no-store"})


async def cancel_task(request: Request, task_id: str, csrf_token: str = Form("")
                      ) -> JSONResponse:
    """B10：点取消 → 任务状态变为已取消。"""
    if task_id.startswith("pt-"):
        from gateway import admin_pool
        return await admin_pool.cancel_task(request, task_id, csrf_token)
    _guard_write(request, csrf_token)
    task = _task_or_404(task_id)
    task["cancel"].set()
    with _tasks_lock:
        if task["status"] in ("queued", "running"):
            task["status"] = "cancelled"
        _persist_task(task)
    audit.record("node.batch_cancelled", detail={"count": task["done"], "status": "cancelled"})
    return JSONResponse(_public_task(task), headers={"Cache-Control": "no-store"})


async def node_bindings(request: Request, node_id: str = "") -> JSONResponse:
    """§4.3.5 反向可查：详情列出绑定账号，跳转用 anon_id。"""
    admin_gate.require_admin_auth(request)
    row = _row_by_id(node_id)
    url = _url_by_id(row["id"])
    accounts = []
    for token in _bound_tokens_for_url(url):
        anon = anon_id(token)
        accounts.append({"anon_id": anon, "href": _pool_href(anon)})
    return JSONResponse({
        "id": row["id"],
        "bound_account_count": len(accounts),
        "accounts": accounts,
    }, headers={"Cache-Control": "no-store"})


def _pick_auto(candidates: Sequence[str]) -> Optional[str]:
    return proxy_probe.select_assignable(candidates)


def _pick_min_latency(candidates: Sequence[str]) -> Optional[str]:
    ranked: List[Tuple[float, int, str]] = []
    for index, url in enumerate(candidates):
        if proxy_probe.node_state(url) != proxy_probe.STATE_HEALTHY:
            continue
        measurement = _measurement(url)
        if measurement is not None and measurement.get("ok"):
            try:
                latency = float(measurement.get("latency_ms"))
            except (TypeError, ValueError):
                latency = float("inf")
        else:
            latency = float("inf")
        ranked.append((latency, index, url))
    if not ranked:
        return _pick_auto(candidates)
    ranked.sort()
    return ranked[0][2]


async def assign_node(request: Request, account: str = Form(""), mode: str = Form(""),
                      node_id: str = Form(""), rule: str = Form(""),
                      csrf_token: str = Form("")) -> JSONResponse:
    """§4.3.5 手动 / 自动 / 按规则分配。routing 与 proxy_probe.bind_account 一起写。"""
    _guard_write(request, csrf_token)
    token = _resolve_token(account)
    kind = _plain(mode).strip().lower() or "auto"
    dest_id = ""
    dest_url = ""
    dest_name = ""
    if kind == "manual":
        dest_id = _plain(node_id).strip()
        _entry, parsed, dest_url = _entry_by_id(dest_id)
        if not _row_by_id(dest_id)['assignable']:
            raise HTTPException(409, '目标节点暂停接新或尚未通过检测')
        dest_name = str(_entry.get("name") or "").strip() or (parsed.hostport if parsed else dest_id)
    else:
        candidates = _candidate_urls(healthy_only=True)
        if kind == "rule" and _plain(rule).strip().lower() == "min_latency":
            dest_url = _pick_min_latency(candidates) or ""
        else:
            dest_url = _pick_auto(candidates) or ""
        if not dest_url:
            raise HTTPException(status_code=409, detail="没有可分配的健康节点")
        parsed, _ = parse_proxy_line(dest_url, DEFAULT_SCHEME)
        dest_id = stable_id_of(parsed, dest_url)
        dest_name = _name_by_id(dest_id)
    _bind_token_to_url(token, dest_url, dest_name)
    audit.record("node.assigned", subject=audit.subject_id(anon_id(token)),
                 detail={"count": 1, "source": kind, "status": dest_id})
    return JSONResponse({"ok": True, "node_id": dest_id, "mode": kind},
                        headers={"Cache-Control": "no-store"})


def _migration_preview(from_id: str, to_id: str, selected: str = "") -> Dict[str, Any]:
    src_entry, _src_parsed, src_url = _entry_by_id(from_id)
    dst_entry, _dst_parsed, dst_url = _entry_by_id(to_id)
    if src_url == dst_url:
        raise HTTPException(status_code=400, detail="源节点与目标节点不能相同")
    tokens = _bound_tokens_for_url(src_url)
    if selected:
        wanted = set(_split_ids(selected))
        from utils.antiban import state as protection_state
        identities = {protection_state.key(t) for t in tokens if anon_id(t) in wanted}
        if not wanted.issubset({anon_id(t) for t in tokens}):
            raise HTTPException(409, '账号绑定已变化，请重新预览')
        tokens = [t for t in tokens if protection_state.key(t) in identities]
    dst_tokens = _bound_tokens_for_url(dst_url)
    accounts = [{"anon_id": anon_id(token), "href": _pool_href(anon_id(token))}
                for token in tokens]
    return {
        "phase": "preview",
        "from_id": from_id,
        "to_id": to_id,
        "from_alias": mask_credentials(str(src_entry.get("name") or "")),
        "to_alias": mask_credentials(str(dst_entry.get("name") or "")),
        "unbind_count": len(tokens),
        "target_will_carry": len(tokens) + len(dst_tokens),
        "accounts": accounts,
        "_tokens": tokens,
        "_src_url": src_url,
        "_dst_url": dst_url,
        "_dst_name": str(dst_entry.get("name") or "").strip(),
    }


async def migrate_nodes(request: Request, phase: str = Form("preview"),
                        from_id: str = Form(""), to_id: str = Form(""),
                        reason: str = Form(""), csrf_token: str = Form(""),
                        selected: str = Form(""), preview_token: str = Form("")
                        ) -> JSONResponse:
    """迁移：先预览影响面，再提交；最短停留时间内拒绝二次迁移。"""
    _guard_write(request, csrf_token)
    kind = _plain(phase, "preview").strip().lower() or "preview"
    src_id = _plain(from_id).strip()
    dst_id = _plain(to_id).strip()
    if not src_id or not dst_id:
        raise HTTPException(status_code=400, detail="缺少 from_id / to_id")
    selected = _plain(selected)
    preview = _migration_preview(src_id, dst_id, selected)
    def signature(p):
        return hashlib.sha256(json.dumps([p['_tokens'], p['_src_url'], p['_dst_url'], p['target_will_carry']], sort_keys=True).encode()).hexdigest()
    if kind != "commit":
        preview['preview_token'] = signature(preview)
        return JSONResponse({key: value for key, value in preview.items()
                             if not key.startswith("_")},
                            headers={"Cache-Control": "no-store"})

    with _node_write_lock:
        # Re-read while holding the writer lock: a previous preview is not a lease.
        preview = _migration_preview(src_id, dst_id, selected)
        if _plain(preview_token) and not hmac.compare_digest(_plain(preview_token), signature(preview)):
            raise HTTPException(409, '迁移范围已变化，请重新预览')
        if not _row_by_id(dst_id)['assignable']:
            raise HTTPException(409, '目标节点当前不接新账号，请先检测或启用')
        from utils.antiban import concurrency, protection
        if any(concurrency.in_flight(t) or protection.background_research(t, concurrency.active_executions)
               for t in preview['_tokens']):
            raise HTTPException(409, '账号仍有进行中的请求或研究，请结束后重新预览迁移')
        from utils.antiban import bucket, state as protection_state
        target_tokens = _bound_tokens_for_url(preview['_dst_url'])
        target_tiers = {bucket._plan_family(bucket._account_plan_type(t)) for t in target_tokens if bucket._account_plan_type(t)}
        for token in preview['_tokens']:
            if not bucket.geo_compatible(token, preview['_dst_url']):
                raise HTTPException(409, '目标出口地区与账号指纹不兼容')
            tier = bucket._account_plan_type(token)
            if tier and bucket._plan_family(tier) != 'free' and target_tiers and bucket._plan_family(tier) not in target_tiers:
                raise HTTPException(409, '目标节点已有不同档位账号，请选择兼容节点')
        if bucket._ip_blocked(preview['_dst_url']):
            raise HTTPException(409, '目标节点的 IP 信誉不符合分配条件')
        identities = {protection_state.key(t) for t in target_tokens + preview['_tokens']}
        if len(identities) > configs.bucket_max_accounts_per_ip:
            raise HTTPException(409, '迁移后将超过节点账号上限，请分批选择其他目标')
        anons = [item["anon_id"] for item in preview["accounts"]]
        config = deepcopy(routing.get_routing_config() or {})
        dest_name = preview["_dst_name"] or _name_by_id(dst_id)
        for token in preview["_tokens"]:
            binding = config.setdefault("bindings", {}).setdefault(token, {})
            binding.update(proxy_url=preview["_dst_url"], proxy_name=dest_name,
                           group=binding.get("group") or routing.resolve_group_name(config, dest_name, preview["_dst_url"]),
                           updated_at=routing.utc_now())
        event = {"at": time.time(), "actor": "operator", "accounts": anons,
                 "from_id": src_id, "to_id": dst_id, "reason": _plain(reason).strip()}
        _save_node_state(config, changed_bindings=preview["_tokens"], migration=event)
    audit.record("node.migrated", detail={"count": len(anons), "reason": event["reason"],
                                          "source": src_id, "status": dst_id})
    return JSONResponse({
        "ok": True,
        "phase": "commit",
        "moved": len(anons),
        "from_id": src_id,
        "to_id": dst_id,
    }, headers={"Cache-Control": "no-store"})


async def list_migrations_api(request: Request, limit: int = 50) -> JSONResponse:
    """迁移记录表：谁 / 何时 / 哪些账号 / 从哪到哪 / 原因。时间倒序。"""
    admin_gate.require_admin_auth(request)
    try:
        cap = int(limit)
    except (TypeError, ValueError):
        cap = 50
    rows = []
    for event in node_migrations.list_migrations(cap):
        rows.append({
            "at": event["at"],
            "actor": event["actor"],
            "accounts": list(event["accounts"]),
            "from_id": event["from_id"],
            "to_id": event["to_id"],
            "reason": event["reason"],
        })
    return JSONResponse({"rows": rows, "total": len(rows)},
                        headers={"Cache-Control": "no-store"})


def _replace_password(url: str, password: str) -> str:
    parsed, error = parse_proxy_line(url, DEFAULT_SCHEME)
    if parsed is None:
        raise HTTPException(status_code=400, detail=error or "连接串无法解析")
    parsed.password = password
    return parsed.url


async def replace_credentials(request: Request, node_ids: str = Form(""),
                              username: str = Form(""), password: str = Form(""),
                              csrf_token: str = Form("")) -> JSONResponse:
    """凭据批量替换（§4.3.6）：绑定关系零改动；含 username 的 id 只许改密码。"""
    _guard_write(request, csrf_token)
    ids = list(dict.fromkeys(_split_ids(node_ids)))
    if not ids:
        raise HTTPException(status_code=400, detail="缺少 node_ids")
    new_password = _plain(password)
    new_username = _plain(username).strip()
    with _node_write_lock:
        config = deepcopy(routing.get_routing_config() or {})
        replacements = []
        for node_id in ids:
            original, parsed, old_url = _entry_by_id(node_id)
            if parsed is None:
                raise HTTPException(400, "连接串无法解析，无法替换凭据")
            if new_username and new_username != parsed.username:
                raise HTTPException(400, "用户名不可改：stable_id 含 username，改用户名会换 id")
            new_url = _replace_password(old_url, new_password)
            new_parsed, _ = parse_proxy_line(new_url, DEFAULT_SCHEME)
            if stable_id_of(new_parsed, new_url) != node_id:
                raise HTTPException(400, "替换后标识发生变化，已拒绝")
            replacements.append((node_id, old_url, new_url))
        changed = set()
        for node_id, old_url, new_url in replacements:
            for entry in config.get("proxies") or []:
                if entry.get("proxy_url") == old_url:
                    entry["proxy_url"] = new_url
            for token, binding in (config.get("bindings") or {}).items():
                if isinstance(binding, dict) and binding.get("proxy_url") == old_url:
                    binding["proxy_url"] = new_url
                    changed.add(token)
        _save_node_state(config, changed_bindings=changed)
        for node_id, old_url, new_url in replacements:
            for anon in list(proxy_probe.node_accounts(old_url)):
                proxy_probe.unbind_account(old_url, anon)
                proxy_probe.bind_account(new_url, anon)
    passed = failed = 0
    for node_id, old_url, new_url in replacements:
        try:
            await _probe_one(new_url)
            item = _result_item(node_id)
            if item.get("latency_state") == "ok":
                passed += 1
            else:
                failed += 1
        except Exception:  # noqa: BLE001 - 复测失败计入 failed
            failed += 1
    audit.record("node.credentials_replaced",
                 detail={"count": len(ids), "outcome": f"passed:{passed}", "status": f"failed:{failed}"})
    return JSONResponse({
        "ok": True,
        "count": len(ids),
        "passed": passed,
        "failed": failed,
    }, headers={"Cache-Control": "no-store"})


# ------------------------------------------------------------------ 进程内状态

#: 预览（两阶段导入的第 3 阶段）与幂等键记录。有界 + TTL：见模块常量。
_previews: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_idempotency: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_tasks: "OrderedDict[str, Dict[str, Any]]" = OrderedDict()
_tasks_lock = threading.Lock()



# ----------------------------------------------------------------------- 路由

def _mount(paths: Sequence[str], handler, methods) -> None:
    for path in paths:
        app.add_api_route(path, handler, methods=list(methods))
    if api_prefix:
        for path in paths:
            app.add_api_route(f"/{api_prefix}{path}", handler, methods=list(methods))


_ROUTES_REGISTERED: List[str] = []


def _register_routes() -> None:
    if _ROUTES_REGISTERED:
        return
    _ROUTES_REGISTERED.append("done")
    _mount([NODES_PATH], page, ["GET"])
    _mount([NODES_DATA_PATH], data, ["GET"])
    from gateway.proxy_workspace import data as workspace_data, history as workspace_history
    _mount(["/admin/api/nodes/workspace"], workspace_data, ["GET"])
    _mount(["/admin/api/nodes/{node_id}/history"], workspace_history, ["GET"])
    _mount(["/admin/nodes/import", "/admin/api/nodes/import"], import_nodes, ["POST"])
    _mount(["/admin/nodes/import/report"], import_report, ["GET"])
    _mount(["/admin/nodes/subscription/fetch"], subscription_fetch, ["POST"])
    _mount(["/admin/nodes/test"], test_node, ["POST"])
    _mount(["/admin/api/nodes/test"], batch_test_nodes, ["POST"])
    _mount(["/admin/tasks/{task_id}"], get_task, ["GET"])
    _mount(["/admin/tasks/{task_id}/cancel"], cancel_task, ["POST"])
    _mount(["/admin/api/nodes/assign"], assign_node, ["POST"])
    _mount(["/admin/api/nodes/migrate"], migrate_nodes, ["POST"])
    _mount(["/admin/api/nodes/migrations"], list_migrations_api, ["GET"])
    _mount(["/admin/api/nodes/credentials"], replace_credentials, ["POST"])
    _mount(["/admin/api/nodes/{node_id}/bindings"], node_bindings, ["GET"])
    _mount(["/admin/nodes/reveal"], reveal_node, ["POST"])
    _mount(["/admin/nodes/edit"], edit_node, ["POST"])
    _mount(["/admin/nodes/disable"], set_disabled, ["POST"])
    _mount(["/admin/nodes/delete"], delete_node, ["POST"])
    _mount(["/admin/nodes/restore"], restore_node, ["POST"])
    _mount(["/admin/nodes/export", "/admin/api/nodes/export"], export_masked, ["GET"])
    _mount(["/admin/nodes/export/credentials"], export_credentials, ["POST"])


_register_routes()
