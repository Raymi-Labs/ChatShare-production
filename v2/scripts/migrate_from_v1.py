#!/usr/bin/env python3
"""把 v1（旧系统）的业务数据搬进 v2（ChatShare 重建版）。

规格：`docs/design-v2/02-data-migration.md`（第 2.5 / 2.6 节）、
      `docs/prd-v2/11-cutover-acceptance.md`（Q85–Q92）、`chatshare/schema.sql`。

三条硬要求（2.6），三条都在这里落实：

  一  **到期时间不重算。** 老库的 `user_entitlements` 没有 `ends_at` 列，到期时间
      由订单推出来，而有一位付费用户的 30 天实际是 40 天（新人 7 天 + 首购加赠 3 天），
      那 10 天只记在配置项和一张加赠表里。所以这里**直接调老系统自己的
      `utils.entitlements.tier_expiry`**（见 `V1Probe`），把结果原样写成
      `entitlements.ends_at`，一天都不自己推。

  二  **换过号的人，本属号从迁移那一刻开始记。** 老系统换号时原地覆写席位，
      没有保存原号。`home_account_id` 取迁移时实际坐的号，换号之前的历史不重建。

  三  **对不上号的对话标为不可用。** `conversations.account` 里有些记的是已经轮换掉的
      旧凭据。对得上的照搬，对不上的写 `mode='unavailable'`。

另外两条工程约束：**幂等**（同一份老库跑两次结果一样，不产生重复行）和
**可中断重跑**（检查点见 `Checkpoint`）。

用法：

    .venv/bin/python scripts/migrate_from_v1.py \\
        --source ../work/quota-discovery/production-copy.db \\
        --target work/migration-drill/chatshare.db \\
        --at 1790500000

不改 `chatshare/**` 下任何文件。发现的 schema 缺项写进检查点摘要的 `notes`，
由 `work/migration-report.md` 呈现。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import pathlib
import shutil
import sqlite3
import sys
import tempfile
import time
import types
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any, Callable, Iterable, Protocol

V2_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(V2_ROOT) not in sys.path:
    sys.path.insert(0, str(V2_ROOT))

from chatshare import config  # noqa: E402
from chatshare.commerce import credits, offers  # noqa: E402
from chatshare.db import Db  # noqa: E402

REPO_ROOT = V2_ROOT.parent

# 迁移记账用的固定标记。所有由迁移产生的行都在文本字段里带上它，
# 这样「这行是谁写的」永远能从行本身回答，不用去查检查点。
MIGRATE_TAG = "v1-cutover"

# 非付费用户切换时统一补发的体验次数（PRD Q88 / 06-benefits「对已有用户」）。
CUTOVER_CREDITS = config.settings.trial_credits          # 10
CUTOVER_CREDIT_DAYS = config.settings.trial_credit_days  # 7


# ============================================================
# 1 映射表（老值 → 新值）
# ============================================================

# 用户状态。老库有 4 种，新 schema 的 CHECK 只允许 3 种 —— `unverified` 没有家。
# 这不是可以自己加列的地方（schema 是权威），所以映射成 active 并记一笔：
# 那 7 个人在新系统里会直接可登录，比老系统松。
USER_STATUS_MAP = {
    "active": "active",
    "banned": "banned",
    "pending_deletion": "pending_deletion",
    "unverified": "active",
}

# 订单状态。老库把「服务窗口已结束」记在订单状态上（expired）；新库把这件事记在
# 权益的 ends_at 上，订单状态里没有对应值。
#   * 映射成 paid 会改变「这笔钱收没收」的读数（老库那 7 笔没有支付凭证）；
#   * 映射成 closed（未完成付款关单）与事实相符：它们都没有支付凭证。
# 有支付凭证却不是 paid 的订单属于冲突，**不猜**，记进 conflicts，对账时拦下来。
ORDER_STATUS_MAP = {"paid": "paid", "expired": "closed"}

# 上游凭据类型。老库只写 SessionToken。
CREDENTIAL_KIND_MAP = {"SessionToken": "sess", "AccessToken": "at", "RefreshToken": "rt"}

# 老 entitlement_id 里不属于订单的那几种（`gateway/chat_access.py` 的 entitlement_id）。
# `trial` 的归属键是裸 seed，不走哈希，所以不在这里。真实取值从老项目读，
# 见 `V1Probe.owner_eids`。
FREE_EID = "free"

PHASES = (
    "schema",
    "users",
    "pool",
    "orders",
    "entitlements",
    "conversations",
    "credits",
    "promo",
    "free_mounts",
)


# ============================================================
# 2 老系统计算函数适配（这是本次迁移最关键的一处）
# ============================================================

class ExpirySource(Protocol):
    """到期时间与保留期的来源。生产上用 `V1Probe`；规则层测试注入假的。"""

    def tier_expiry(self, email: str, tier: str, now: int) -> int | None: ...

    def retention_days(self, sub_days: int) -> int: ...

    def owner_eids(self) -> tuple[str, ...]: ...


class V1Probe:
    """把老项目当库调，但把它关在一间只读的屋子里。

    调用的是 `utils.entitlements.tier_expiry(email, tier, now)`：它内部走
    `_order_window`，读物化的 `orders.expires_at`，已经把加赠算进去了 —— 这正是
    我们**不自己重推**的原因。

    隔离做了四件事，每一件都有具体理由，不是防御性编程：

    1. **老库给一份字节副本，不给原件。** `utils.store._connect()` 用
       `sqlite3.connect(path)` 打开（可写），而且 `utils.catalog_store.get()` 在
       `meta.catalog.initialized.v1` 缺失时会 `BEGIN IMMEDIATE` 然后 INSERT。
       直接指原件会写它。所以复制到临时目录，`FLEET_DB_PATH` 指向副本，
       原件从头到尾没被打开过。
    2. **环境变量在 import 之前设。** `utils/configs.fleet_db_path` 是**导入时**
       求值的（`utils/configs.py:305`），`utils/store._DB_PATH` 又是导入时从它取的
       （`utils/store.py:38`）。晚一步设就没用了。
    3. **cwd 切到老项目根目录再切回来。** `utils/configs.py:476` 用相对路径
       读 `version.txt`，不在老项目根目录就 ImportError。切 cwd 是全局副作用，
       所以 try/finally 还原。
    4. **不设 .env。** 老项目根目录下没有 `.env`（已确认）；`load_dotenv()`
       默认不覆盖已存在的环境变量，所以第 2 条的 `FLEET_DB_PATH` 不会被顶掉。
    5. **挡住老项目的日志刷屏。** `utils/Logger.py` 导入时调
       `logging.basicConfig(level=INFO)`，而 `utils/configs.py` 会在导入时打一整屏
       自己的环境变量清单（不是我们的输出，会把迁移进度淹掉）。basicConfig 只在
       root 没有 handler 时才生效，所以先挂一个只放 WARNING 以上的 handler 让它
       整个跳过——WARNING/ERROR 照常看得见，出问题不会被吞。

    副作用实测：导入 `utils.entitlements / seed_lifecycle / promotions /
    test_access / catalog_store` 之后 `threading.enumerate()` 没有新增线程；
    `utils/Logger.py` 只往 root logger 挂了一个内存环形缓冲 handler，不起线程、
    不写文件。`utils/catalog_store.py` 的 `ensure()` 只在 `meta` 里写
    `catalog.initialized.v1` —— 写的是副本。
    """

    def __init__(self, old_root: pathlib.Path, source: pathlib.Path) -> None:
        self.old_root = pathlib.Path(old_root).resolve()
        self._workdir = pathlib.Path(tempfile.mkdtemp(prefix="v1-probe-"))
        self._copy = self._workdir / "chat2api.db"
        shutil.copyfile(source, self._copy)
        self._env_backup = os.environ.get("FLEET_DB_PATH")
        self._dotenv_backup: Any = None
        self._dotenv_present = False
        self._log_level_backup: int | None = None
        self._log_handler: Any = None
        self._modules: dict[str, Any] = {}
        self._entered = False

    # ---------- 生命周期 ----------

    def __enter__(self) -> "V1Probe":
        os.environ["FLEET_DB_PATH"] = str(self._copy)
        # 老 `utils/configs.py` 在 import 时调 `load_dotenv()`。两件事都不许发生：
        # 读老项目的 `.env`（那是密钥文件），以及「这台机器装没装 python-dotenv」
        # 改变迁移结果。所以换成 no-op，退出时还原 sys.modules。
        self._dotenv_present = "dotenv" in sys.modules
        self._dotenv_backup = sys.modules.get("dotenv")
        stub = types.ModuleType("dotenv")
        stub.load_dotenv = lambda *a, **k: False           # type: ignore[attr-defined]
        sys.modules["dotenv"] = stub
        root_logger = logging.getLogger()
        self._log_level_backup = root_logger.level
        # 老 `utils/Logger.py` 导入时调 `logging.basicConfig(level=INFO)`，而那会把
        # root 的级别设成 INFO、把整屏环境变量清单打到 stderr。basicConfig 只在
        # root 没有 handler 时才生效，所以先挂一个只放 WARNING 以上的 handler，
        # 让它整个跳过——WARNING/ERROR 照常能看见，出问题不会被吞。
        if not root_logger.handlers:
            handler = logging.StreamHandler()
            handler.setLevel(logging.WARNING)
            handler.setFormatter(logging.Formatter("%(levelname)s | %(message)s"))
            root_logger.addHandler(handler)
            self._log_handler = handler
        root_logger.setLevel(logging.WARNING)
        previous_cwd = os.getcwd()
        if str(self.old_root) not in sys.path:
            sys.path.insert(0, str(self.old_root))
        try:
            os.chdir(self.old_root)
            from utils import entitlements as _entitlements
            from utils import promotions as _promotions
            from utils import seed_lifecycle as _seed_lifecycle
            from utils import test_access as _test_access
        finally:
            os.chdir(previous_cwd)
        self._modules = {
            "entitlements": _entitlements,
            "seed_lifecycle": _seed_lifecycle,
            "promotions": _promotions,
            "test_access": _test_access,
        }
        self._entered = True
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def close(self) -> None:
        # 第 2 步设的变量要还原：迁移脚本自己也有 `chatshare` 的配置在读环境变量。
        if self._env_backup is None:
            os.environ.pop("FLEET_DB_PATH", None)
        else:
            os.environ["FLEET_DB_PATH"] = self._env_backup
        if self._dotenv_present:
            sys.modules["dotenv"] = self._dotenv_backup
        else:
            sys.modules.pop("dotenv", None)
        if self._log_level_backup is not None:
            logging.getLogger().setLevel(self._log_level_backup)
        if self._log_handler is not None:
            logging.getLogger().removeHandler(self._log_handler)
            self._log_handler = None
        if self._workdir.exists():
            shutil.rmtree(self._workdir, ignore_errors=True)

    # ---------- 被迁移逻辑调用的三个函数 ----------

    def tier_expiry(self, email: str, tier: str, now: int) -> int | None:
        """老系统算出来的到期时间（UTC 秒）。无有效订单返回 None。

        `now` 必须钉在迁移那一刻：这个函数会过滤掉已经过期的订单，
        用真实时钟会让同一次迁移在不同时刻跑出不同的结果。
        """
        self._require()
        return self._modules["entitlements"].tier_expiry(email, tier, now)

    def retention_days(self, sub_days: int) -> int:
        """老系统的席位保留期天数。"""
        self._require()
        return self._modules["seed_lifecycle"].retention_days(sub_days)

    def owner_eids(self) -> tuple[str, ...]:
        """归属键里用到的那几种非订单 entitlement_id。

        `gateway/chat_access.py` 的 `owner` 属性把归属键写成
        `chat:sha256(user_id + ':' + entitlement_id)`，其中 entitlement_id 可以是
        'free'、'promotion-plus'、'promotion-pro'、`test_access.EIDS` 里的四个。
        从老项目读，不硬编码。
        """
        self._require()
        eids = set(self._modules["promotions"].EIDS)
        eids.update(self._modules["test_access"].EIDS)
        eids.add(FREE_EID)
        return tuple(sorted(eids))

    def _require(self) -> None:
        if not self._entered:
            raise RuntimeError("V1Probe 必须作为上下文管理器使用")


# ============================================================
# 3 老库读取（只读）
# ============================================================

def open_source(path: pathlib.Path) -> sqlite3.Connection:
    """只读打开老库。`mode=ro` 让「写原件」在 SQLite 层就不可能发生。"""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def rows(conn: sqlite3.Connection, sql: str, args: Iterable[Any] = ()) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, tuple(args)).fetchall()]


def target_rows(ctx: "Ctx", sql: str, args: Iterable[Any] = ()) -> list[dict]:
    """读新库。用来做「已经写过什么」的判断，不参与写事务。"""
    with ctx.db.read() as conn:
        return rows(conn, sql, args)


def table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def read_optional(conn: sqlite3.Connection, table: str) -> list[dict]:
    """老库各版本表不一样（演练副本缺表是常态），缺表读成空表并记一笔。"""
    return rows(conn, f'SELECT * FROM "{table}"') if table_exists(conn, table) else []


def iso_to_unix(text: str | None) -> int:
    """老库的时间戳是 ISO8601（`2026-09-13T15:23:55.203163Z`）。转 UTC 秒。"""
    from datetime import datetime, timezone

    if not text:
        return 0
    raw = text.strip().replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return 0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def minor_of(order: dict) -> int | None:
    """订单金额（分）。老库多数行有 `amount_minor`，测试行只有 `amount`（元字符串）。"""
    if order.get("amount_minor") is not None:
        return int(order["amount_minor"])
    raw = (order.get("amount") or "").strip()
    if not raw:
        return None
    try:
        return int((Decimal(raw) * 100).to_integral_value())
    except (InvalidOperation, ValueError):
        return None


def vehicle_of(order: dict) -> int | None:
    seat = order.get("snapshot_seat_count")
    return int(seat) if seat else None


def days_of(order: dict) -> int | None:
    duration = order.get("duration_seconds")
    return int(duration) // 86400 if duration else None


def egress_id_for(url: str) -> str:
    """出口编号由 url 推出来，保证重跑拿到同一个编号（幂等）。"""
    return "g_" + hashlib.sha256(url.encode()).hexdigest()[:16]


def mask(email: str) -> str:
    """邮箱摘要。对账输出里不出现明文（PRD 11）。"""
    return hashlib.sha256((email or "").encode()).hexdigest()[:8]


def chat_owner_key(user_id: str, entitlement_id: str) -> str:
    """老系统的归属键算法，逐字复刻 `gateway/chat_access.py:71`。"""
    return "chat:" + hashlib.sha256((user_id + ":" + entitlement_id).encode()).hexdigest()


# ============================================================
# 4 迁移上下文
# ============================================================

@dataclass
class Ctx:
    src: sqlite3.Connection
    db: Db
    at: int
    probe: ExpirySource
    source_path: pathlib.Path
    counts: dict[str, Any] = field(default_factory=dict)
    notes: list[dict] = field(default_factory=list)
    conflicts: list[dict] = field(default_factory=list)
    paid_users: set[str] = field(default_factory=set)
    paid_tiers: dict[str, str] = field(default_factory=dict)

    def note(self, code: str, detail: str, count: int = 1, severity: str = "info") -> None:
        self.notes.append({"code": code, "detail": detail, "count": count,
                           "severity": severity})

    def conflict(self, code: str, detail: str) -> None:
        """对不上的东西。**不吞**：对账脚本读到非空的 conflicts 就直接判失败。"""
        self.conflicts.append({"code": code, "detail": detail})


# ============================================================
# 5 检查点（可中断重跑）
# ============================================================

class Checkpoint:
    """迁移进度。写一次原子的 tmp+rename，崩在中间不会留下半个文件。

    「幂等」和「可中断」是两件事：
      * 幂等靠每行写入自己带确定性主键（见各 phase 的 INSERT OR IGNORE / 唯一约束）；
      * 可中断靠这张表，重跑时跳过已完成的阶段。
    丢了这张表也只是白跑一遍，不会出错 —— 因为幂等不依赖它。

    源指纹（大小 + mtime + `at`）对不上就停：换了一份老库却续跑，会把两批数据
    混成一个谁也说不清的结果，宁可让人显式 `--fresh`。
    """

    def __init__(self, path: pathlib.Path, fingerprint: str) -> None:
        self.path = pathlib.Path(path)
        self.fingerprint = fingerprint
        self.data: dict[str, Any] = {"fingerprint": fingerprint, "phases": {},
                                     "notes": [], "counts": {}}
        if self.path.exists():
            loaded = json.loads(self.path.read_text())
            if loaded.get("fingerprint") != fingerprint:
                raise SystemExit(
                    f"检查点 {self.path} 记的是另一份源数据（指纹不同）。\n"
                    "要么删掉它重跑，要么加 --fresh 明确从头开始。"
                )
            self.data = loaded

    def done(self, phase: str) -> bool:
        return bool(self.data["phases"].get(phase, {}).get("done"))

    def record(self, phase: str, counts: dict[str, Any]) -> None:
        self.data["phases"][phase] = {"done": True, "counts": counts, "at": int(time.time())}
        self.save()

    def merge(self, ctx: Ctx) -> None:
        self.data["notes"] = ctx.notes
        self.data["conflicts"] = ctx.conflicts
        self.data["counts"] = ctx.counts
        self.data["migration_at"] = ctx.at
        self.data["paid_users"] = sorted(ctx.paid_users)
        self.save()

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1))
        os.replace(tmp, self.path)


def source_fingerprint(source: pathlib.Path, at: int) -> str:
    stat = source.stat()
    raw = f"{source.resolve()}|{stat.st_size}|{stat.st_mtime_ns}|{at}"
    return hashlib.sha256(raw.encode()).hexdigest()


# ============================================================
# 6 各阶段
# ============================================================

def phase_schema(ctx: Ctx) -> dict[str, Any]:
    """建表 + 写 18 项商品目录。

    商品不搬老库的 `plan_catalog`：新价目表是权威（PRICING.md 2026-09-20 批准），
    而且两者的商品编号不同（老 `launch-202609-plus-5p-30d` / 新 `plus-5-30d`），
    订单那边做映射。
    """
    version = ctx.db.migrate()
    with ctx.db.write() as conn:
        for offer in offers.catalog():
            conn.execute(
                """INSERT INTO offers(offer_id, tier, vehicle, days, price_minor, listed)
                   VALUES (?,?,?,?,?,1)
                   ON CONFLICT(offer_id) DO UPDATE SET
                     tier=excluded.tier, vehicle=excluded.vehicle, days=excluded.days,
                     price_minor=excluded.price_minor, listed=1""",
                (offer.offer_id, offer.tier, offer.vehicle, offer.days, offer.price_minor),
            )
    ctx.note("catalog", "商品目录按新价目表写入 18 项；老 plan_catalog 18 项未搬（编号与语义都不同）")
    return {"schema_version": version, "offers": len(offers.catalog())}


def phase_users(ctx: Ctx) -> dict[str, Any]:
    """用户主体。

    `user_id` **沿用老库的值**（`user_auth.user_id`，32 位十六进制）。理由有三，
    都不是审美问题：

      1. 它是全部关联键的本体 —— 权益、席位、订单、体验流水、对话归属都认它，
         换新编号就要多一层映射，而这层映射没有任何收益；
      2. 老库的归属键是 `chat:sha256(user_id + ':' + entitlement_id)`，
         两边都沿用原值才能把历史对话算回主人；
      3. 确定性编号让迁移天然幂等（新编号是随机的，重跑会造出第二个用户）。

    偏离了 `ids.user_id()` 的 `u_` 前缀约定，是**有意**的：迁移来的用户和新注册的
    用户因此在编号上可分。
    """
    users = rows(ctx.src, "SELECT * FROM user_auth")
    inserted = skipped = 0
    seen_email: dict[str, str] = {}
    by_status: dict[str, int] = {}

    with ctx.db.write() as conn:
        for user in users:
            email = (user.get("email") or "").strip().lower()
            user_id = (user.get("user_id") or "").strip()
            if not user_id or not email:
                ctx.conflict("user_key_missing",
                             f"user_auth 行缺少 user_id 或 email: user_id={user_id!r}")
                continue
            if email in seen_email and seen_email[email] != user_id:
                ctx.conflict("user_email_duplicate", f"同一邮箱两个 user_id: {mask(email)}")
                continue
            seen_email[email] = user_id

            old_status = (user.get("status") or "").strip()
            new_status = USER_STATUS_MAP.get(old_status)
            if new_status is None:
                ctx.conflict("user_status_unknown",
                             f"未知的用户状态 {old_status!r}: {mask(email)}")
                continue
            by_status[old_status] = by_status.get(old_status, 0) + 1

            cur = conn.execute(
                """INSERT INTO users(user_id, email, password_hash, status, pw_version,
                                     trial_source, created_at, deleted_at)
                   VALUES (?,?,?,?,?,NULL,?,NULL)
                   ON CONFLICT(user_id) DO NOTHING""",
                (user_id, email, user.get("password_hash") or "", new_status,
                 int(user.get("pw_version") or 1), int(user.get("created_at") or 0)),
            )
            inserted += cur.rowcount
            skipped += 1 - cur.rowcount

    if by_status.get("unverified"):
        ctx.note("user_status_unverified",
                 "老库的 unverified 在新 schema 的 users.status（active/pending_deletion/"
                 "banned）里没有对应值，迁成 active —— 这些人切换后可直接登录，比老系统松。"
                 "schema 缺项，按要求写进报告，没有自行加列。",
                 by_status["unverified"], severity="warn")
    ctx.note("users", f"用户 {len(users)} 行：{by_status}")
    return {"users": len(users), "inserted": inserted, "already": skipped, "by_status": by_status}


def phase_pool(ctx: Ctx) -> dict[str, Any]:
    """上游号、出口、状态卡、凭据。

    健康三态怎么落地：老库只有 `healthy / unhealthy` 两态，新系统是三态
    （normal / busy / fault）。这里**不把 unhealthy 直接写成 fault**：
    fault 会立刻触发换号（`pool.swap`），等于拿另一个系统的一次采样判定
    就把一个付了钱的用户从他的号上挪走。新系统自己的判定表里，
    「还没完成完整检查」对应的是**繁忙**（不接新用户，但也不换走），
    所以老库的 unhealthy 落成 busy + 24 小时升级时限，等新系统自己的检查给证据。
    老状态原文写进 `note`，不丢。
    """
    old_accounts = rows(ctx.src, "SELECT * FROM accounts")
    old_proxies = read_optional(ctx.src, "proxies")
    vehicle_sizes = {r["account_id"]: int(r["seat_count"] or 0)
                     for r in read_optional(ctx.src, "vehicle_sizes")}

    # 出口：老库两处有 url（proxies 表 + accounts.proxy_url），取并集。
    egress_urls: dict[str, str] = {}
    for proxy in old_proxies:
        url = (proxy.get("proxy_url") or "").strip()
        if url:
            name = (proxy.get("name") or "").strip()
            egress_urls[url] = "" if name == url else name

    accounts_added = 0
    accounts_skipped: list[str] = []
    cards = {"normal": 0, "busy": 0}
    fingerprints_missing = 0
    credentials = 0

    with ctx.db.write() as conn:
        for row in old_accounts:
            url = (row.get("proxy_url") or "").strip()
            if url and url not in egress_urls:
                egress_urls[url] = ""
        for url, label in sorted(egress_urls.items()):
            conn.execute(
                "INSERT OR IGNORE INTO egress(egress_id, url, label, max_accounts, state)"
                " VALUES (?,?,?,?,'healthy')",
                (egress_id_for(url), url, label, config.settings.max_accounts_per_egress),
            )

        for row in old_accounts:
            account_id = (row.get("account_id") or "").strip()
            plan = (row.get("plan_type") or "").strip()
            if not account_id:
                ctx.conflict("account_id_missing", "accounts 行没有 account_id")
                continue
            if plan not in ("plus", "pro", "free"):
                # 老库有 prolite（Pro 低档），新 schema 的 CHECK 只允许 plus/pro/free。
                # 不自己加取值：跳过并记明，由人决定这个号去哪个池。
                accounts_skipped.append(f"{account_id[:8]}:{plan}")
                continue

            url = (row.get("proxy_url") or "").strip()
            egress_id = egress_id_for(url) if url else None
            raw_fp = (row.get("fingerprint") or "").strip()
            try:
                json.loads(raw_fp)
                fingerprint = raw_fp or "{}"
            except ValueError:
                fingerprint = "{}"
            if fingerprint == "{}":
                fingerprints_missing += 1
            old_status = (row.get("status") or "").strip()
            note = (row.get("note") or "").strip()
            if old_status != "healthy":
                note = f"[v1:{old_status}] {note}".strip()
            conn.execute(
                """INSERT OR IGNORE INTO accounts(account_id, plan_type, status, egress_id,
                                                  fingerprint, note, created_at, disabled_at)
                   VALUES (?,?,'normal',?,?,?,?,NULL)""",
                (account_id, plan, egress_id, fingerprint, note[:500],
                 int(row.get("created_at") or ctx.at)),
            )
            accounts_added += 1

            if old_status == "healthy":
                conn.execute(
                    """INSERT OR IGNORE INTO state_cards(account_id, status, reason,
                        cooldown_until, since, downgrade_at, updated_at)
                       VALUES (?, 'normal', '', 0, ?, 0, ?)""",
                    (account_id, ctx.at, ctx.at),
                )
                cards["normal"] += 1
            else:
                conn.execute(
                    """INSERT OR IGNORE INTO state_cards(account_id, status, reason,
                        cooldown_until, since, downgrade_at, updated_at)
                       VALUES (?, 'busy', ?, 0, ?, ?, ?)""",
                    (account_id, f"v1 迁移：老系统标记为 {old_status}，待新系统完整检查",
                     ctx.at, ctx.at + config.settings.busy_upgrade_hours * 3600, ctx.at),
                )
                cards["busy"] += 1

            kind = CREDENTIAL_KIND_MAP.get((row.get("token_type") or "").strip())
            token = (row.get("token") or "").strip()
            if token and kind:
                conn.execute(
                    """INSERT OR IGNORE INTO account_credentials(
                           account_id, version, kind, secret, created_at, retired_at)
                       VALUES (?,1,?,?,?,NULL)""",
                    (account_id, kind, token, int(row.get("created_at") or ctx.at)),
                )
                credentials += 1
            elif token:
                ctx.note("credential_kind_unknown",
                         f"未知的凭据类型 {(row.get('token_type') or '')!r}，"
                         f"该号凭据未迁（账号 {account_id[:8]}）")

    if accounts_skipped:
        ctx.note("account_plan_unsupported",
                 "老库这些号的 plan_type 不在新 schema 的 CHECK（plus/pro/free）里，"
                 "未迁入：" + ", ".join(accounts_skipped) +
                 "。schema 缺项，按要求写进报告，没有自行加取值。",
                 len(accounts_skipped), severity="warn")
    if vehicle_sizes:
        ctx.note("vehicle_sizes_homeless",
                 "老库 vehicle_sizes 记录每个上游号的车位数（本例 " +
                 ", ".join(f"{k[:8]}={v}" for k, v in sorted(vehicle_sizes.items())) +
                 "），新 schema 的 accounts 没有这一列，也没有别的表承载它。"
                 "新系统按「车上正在生效的付费席位」推车型（pool/allocate.py 的 _VEHICLE），"
                 "空号一律按 1 座算。**这表明空号的车位数丢失**：一个没人在座的 5 人车，"
                 "迁移后在系统眼里是独享车。schema 缺项，按要求写进报告。",
                 len(vehicle_sizes), severity="warn")
    if fingerprints_missing:
        ctx.note("fingerprint_missing",
                 f"{fingerprints_missing} 个号的 fingerprint 不是合法 JSON，写成 '{{}}'",
                 fingerprints_missing, severity="warn")
    ctx.note("pool", f"出口 {len(egress_urls)} 个，上游号 {accounts_added} 个，"
                     f"状态卡 normal/busy = {cards['normal']}/{cards['busy']}，"
                     f"凭据 {credentials} 条")
    return {"egress": len(egress_urls), "accounts": accounts_added,
            "skipped": accounts_skipped, "cards": cards, "credentials": credentials}


def phase_orders(ctx: Ctx) -> dict[str, Any]:
    """订单与支付凭证。

    订单编号沿用老值（`ord_xxx` 本来就不可猜），确定性主键让重跑不会翻倍。
    """
    old_orders = rows(ctx.src, "SELECT * FROM orders")
    old_receipts = {r["order_id"]: r for r in read_optional(ctx.src, "payment_receipts")}
    email_to_uid = {r["email"]: r["user_id"]
                    for r in rows(ctx.src, "SELECT email, user_id FROM user_auth")}
    listed = {o.offer_id for o in offers.catalog()}
    # 老 entitlement_orders 只用来判断「订单挂在哪个权益上」，权益是否迁走由
    # phase_entitlements 决定，这里先留 NULL，后面回填。
    linked: dict[str, str] = {}
    for row in read_optional(ctx.src, "entitlement_orders"):
        if int(row.get("invalidated") or 0) == 0:
            linked[str(row["order_id"])] = str(row["entitlement_id"])

    inserted = 0
    by_status: dict[str, int] = {}
    amount_from_text = 0
    receipts = 0

    with ctx.db.write() as conn:
        for order in old_orders:
            order_id = (order.get("order_id") or "").strip()
            email = (order.get("email") or "").strip().lower()
            user_id = email_to_uid.get(email)
            if not order_id or not user_id:
                ctx.conflict("order_orphan",
                             f"订单找不到用户：order_id={order_id} email={mask(email)}")
                continue

            old_status = (order.get("status") or "").strip()
            new_status = ORDER_STATUS_MAP.get(old_status)
            if new_status is None:
                ctx.conflict("order_status_unknown",
                             f"未知的订单状态 {old_status!r}: {order_id}")
                continue
            if old_status != "paid" and order_id in old_receipts:
                # 有已验证的支付凭证却不是 paid —— 这是两种事实打架。不猜。
                ctx.conflict("order_receipt_status_conflict",
                             f"订单 {order_id} 有支付凭证但状态是 {old_status}，"
                             "需要人工判定后再迁")
                continue
            by_status[old_status] = by_status.get(old_status, 0) + 1

            tier = (order.get("snapshot_tier") or "").strip()
            vehicle = vehicle_of(order)
            days = days_of(order)
            if tier not in ("plus", "pro") or not vehicle or not days:
                ctx.conflict("order_snapshot_incomplete",
                             f"订单 {order_id} 缺少商品快照（tier/车型/天数）")
                continue
            offer_id = offers.make_offer_id(tier, vehicle, days)
            if offer_id not in listed:
                ctx.conflict("order_offer_unmapped",
                             f"订单 {order_id} 的商品 {offer_id} 不在新价目表里")
                continue

            amount_minor = minor_of(order)
            if amount_minor is None:
                ctx.conflict("order_amount_missing", f"订单 {order_id} 金额无法确定")
                continue
            if order.get("amount_minor") is None:
                amount_from_text += 1

            paid_at = order.get("verified_paid_at") or order.get("service_start_at")
            receipt = old_receipts.get(order_id)
            provider = (order.get("payment_provider") or "").strip()
            provider_txn = (receipt or {}).get("transaction_id") or ""

            conn.execute(
                """INSERT OR IGNORE INTO orders(order_id, user_id, offer_id, kind,
                       entitlement_id, tier, vehicle, days, amount_minor, status, provider,
                       provider_txn, created_at, paid_at, closed_at, hold_account_id)
                   VALUES (?,?,?,'purchase',NULL,?,?,?,?,?,?,?,?,?,NULL,NULL)""",
                (order_id, user_id, offer_id, tier, vehicle, days, amount_minor,
                 new_status, provider[:40], str(provider_txn or "")[:200],
                 int(order.get("created_at") or 0),
                 int(paid_at) if (paid_at and new_status == "paid") else None),
            )
            inserted += 1
            if receipt is not None:
                conn.execute(
                    """INSERT OR IGNORE INTO payment_receipts(order_id, provider, provider_txn,
                           amount_minor, paid_at, raw_digest, verified_at)
                       VALUES (?,?,?,?,?,'',?)""",
                    (order_id, str(receipt.get("provider") or "")[:40],
                     str(receipt.get("transaction_id") or "")[:200],
                     int(receipt.get("amount_minor") or 0),
                     int(receipt.get("paid_at") or 0),
                     int(receipt.get("received_at") or receipt.get("paid_at") or 0)),
                )
                receipts += 1

    ctx.counts["order_entitlement_link"] = linked
    if amount_from_text:
        ctx.note("order_amount_from_text",
                 f"{amount_from_text} 笔订单没有 amount_minor，金额由 amount（元字符串）折算成分",
                 amount_from_text)
    time_verifications = read_optional(ctx.src, "payment_receipt_time_verifications")
    if time_verifications:
        ctx.note("receipt_time_verification_homeless",
                 f"{len(time_verifications)} 条支付时间校正证据在新 schema 里没有对应的表，未迁入",
                 len(time_verifications), severity="warn")
    ctx.note("orders", f"订单 {inserted} 笔（状态 {by_status}），支付凭证 {receipts} 条")
    return {"orders": inserted, "receipts": receipts, "by_status": by_status,
            "amount_from_text": amount_from_text}


def classify_paid_users(ctx: Ctx) -> tuple[dict[str, dict], list[dict]]:
    """谁是付费用户（迁移那一刻）。

    判据两条，缺一不可：

      1. **有已验证的支付凭证**（`payment_receipts` 覆盖到这笔订单）——
         PRD 11 说「真实付费用户 2 个，都是支付宝付款……¥31」，两笔凭证正好是那两笔。
         零金额的运营赠送、测试域名下的 e2e 订单都没有凭证，不进这一档。
      2. **这笔订单的服务窗口在迁移那一刻还没结束**（用老系统自己的
         `tier_expiry` 算，不自己推）。

    加上 limit：该订单挂着的权益 `delivery_state != 'invalidated'`。

    返回（{user_id: {...}}, [被排除的权益清单]）。
    """
    receipts = {r["order_id"] for r in read_optional(ctx.src, "payment_receipts")}
    old_orders = {r["order_id"]: r for r in rows(ctx.src, "SELECT * FROM orders")}
    auth = {r["user_id"]: r for r in rows(ctx.src, "SELECT * FROM user_auth")}
    seats = {r["entitlement_id"]: r for r in read_optional(ctx.src, "entitlement_seats")}
    seat_by_eid_order = {}
    for row in read_optional(ctx.src, "entitlement_orders"):
        if int(row.get("invalidated") or 0) == 0:
            seat_by_eid_order[str(row["entitlement_id"])] = str(row["order_id"])

    paid: dict[str, dict] = {}
    excluded: list[dict] = []
    for ent in read_optional(ctx.src, "user_entitlements"):
        eid = str(ent["entitlement_id"])
        uid = str(ent["user_id"])
        tier = str(ent["tier"])
        user = auth.get(uid)
        if user is None:
            excluded.append({"entitlement_id": eid, "reason": "user_auth 里没有这个 user_id"})
            continue
        source_order_id = seat_by_eid_order.get(eid)
        order = old_orders.get(source_order_id or "")
        if order is None or source_order_id not in receipts:
            excluded.append({
                "entitlement_id": eid, "tier": tier, "email_masked": mask(user["email"]),
                "reason": "没有已验证的支付凭证（零金额赠送 / 测试订单）",
            })
            continue
        expiry = ctx.probe.tier_expiry(user["email"], tier, ctx.at)
        if expiry is None:
            excluded.append({
                "entitlement_id": eid, "tier": tier, "email_masked": mask(user["email"]),
                "reason": "服务窗口在迁移时刻已经结束",
            })
            continue
        if str(ent.get("delivery_state") or "") == "invalidated":
            excluded.append({
                "entitlement_id": eid, "tier": tier, "email_masked": mask(user["email"]),
                "reason": "delivery_state=invalidated（已作废的权益身份）",
            })
            continue
        seat = seats.get(eid)
        paid[uid] = {
            "entitlement_id": eid, "tier": tier, "email": user["email"],
            "source_order_id": source_order_id, "order": order, "expiry": int(expiry),
            "seat": seat,
        }
    return paid, excluded


def phase_entitlements(ctx: Ctx) -> dict[str, Any]:
    """权益 + 席位 + 补时。这是 2.6 第一条落地的地方。

    `ends_at` 直接取 `probe.tier_expiry(...)` 的原值，不按订单天数重算。
    但新系统要求 `ends_at` 能从订单流水重算出来（`entitlements.replay_on`），
    否则将来一次退款就会把它算回「订单 30 天」。所以中间差额补一条补时记录：

      * 差值来自**真实发生过**的运营操作时，就搬那条操作本身
        （`admin_entitlement_operations` 的 compensate，带原因和时刻）；
      * 还差的余数写成一条 `v1 结转` 补时，正负都可能 —— 负数表示老系统
        没给的那部分（本例：老系统没给首购加赠，新规则会给，所以扣回 3 天）。

    落完之后 `replay_on(ends_at) == ends_at` 必须成立，不成立就是冲突。
    """
    from chatshare.commerce import entitlements as ent_mod

    paid, excluded = classify_paid_users(ctx)
    ctx.paid_users = set(paid)
    ctx.paid_tiers = {uid: info["tier"] for uid, info in paid.items()}

    accounts = {r["account_id"] for r in target_rows(ctx, "SELECT account_id FROM accounts")}
    tokens_to_account = {r["token"]: r["account_id"]
                         for r in rows(ctx.src, "SELECT token, account_id FROM accounts")}
    ops = read_optional(ctx.src, "admin_entitlement_operations")

    opened = 0
    seats_written = 0
    compensations = 0
    swaps_lost = 0

    with ctx.db.write() as conn:
        for uid, info in sorted(paid.items()):
            eid, tier = info["entitlement_id"], info["tier"]
            order = info["order"]
            vehicle = vehicle_of(order) or 1
            starts_at = int(order.get("service_start_at") or order.get("created_at") or 0)
            ends_at = info["expiry"]

            # 席位：老库换号是原地覆写的，代次 >1 说明换过。**本属号取现在坐的这个**
            # （2.6 第二条），换号之前那个号老库没存，无法重建。
            seat = info["seat"] or {}
            raw_account = str(seat.get("account_id") or "")
            home = raw_account if raw_account in accounts else tokens_to_account.get(raw_account)
            if home is None:
                ctx.conflict("entitlement_seat_unresolved",
                             f"权益 {eid[:8]} 的席位号 {raw_account[:12]!r} 在 accounts 里找不到")
                continue
            if int(seat.get("generation") or 1) > 1:
                swaps_lost += 1

            # 开这张月票的订单必须先在库里：`entitlements.source_order_id` 有外键。
            # 订单那边被拦下（冲突）时这里就进不来 —— 如实记成冲突，不硬塞。
            if conn.execute("SELECT 1 FROM orders WHERE order_id=?",
                            (info["source_order_id"],)).fetchone() is None:
                ctx.conflict("entitlement_source_order_missing",
                             f"权益 {eid[:8]} 的开通订单 {info['source_order_id']} 没有迁入")
                continue

            period_days = days_of(order) or 0
            retention = ctx.probe.retention_days(period_days) * 86400

            conn.execute(
                """INSERT OR IGNORE INTO entitlements(
                       entitlement_id, user_id, tier, vehicle, source_order_id, starts_at,
                       ends_at, retained_until, home_account_id, state, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (eid, uid, tier, vehicle, info["source_order_id"], starts_at, ends_at,
                 ends_at + retention, home,
                 "active" if ends_at > ctx.at else "expired", starts_at),
            )
            opened += 1

            exists = conn.execute("SELECT 1 FROM seats WHERE entitlement_id=?", (eid,)).fetchone()
            if exists is None:
                conn.execute(
                    """INSERT INTO seats(entitlement_id, account_id, state, reason,
                                         prev_seat_id, assigned_at, released_at)
                       VALUES (?,?,'active','migrate',NULL,?,NULL)""",
                    (eid, home, starts_at),
                )
                seats_written += 1

            # 真实发生过的运营补时：原样搬，带原因和时刻。
            for op in ops:
                if str(op.get("order_id") or "") != info["source_order_id"]:
                    continue
                payload = json.loads(op.get("payload") or "{}")
                if payload.get("action") != "compensate":
                    continue
                seconds = int(payload.get("extra_seconds") or 0)
                if seconds == 0:
                    continue
                at = int(op.get("created_at") or ctx.at)
                detail = f"[{MIGRATE_TAG}] {payload.get('reason') or 'v1 运营补时'}"
                if _compensation_exists(conn, eid, at, seconds, detail):
                    continue
                conn.execute(
                    """INSERT INTO compensations(entitlement_id, seconds, reason, detail,
                                                 actor, at)
                       VALUES (?,?, 'manual', ?, 'migration:v1', ?)""",
                    (eid, seconds, detail[:500], at),
                )
                compensations += 1
                ctx.note("compensation_migrated",
                         f"权益 {eid[:8]} 搬入老库的运营补时 {seconds // 86400} 天"
                         f"（{payload.get('operation_id')}）")

            # 回填订单指向的月票。老库用 entitlement_orders 表达，新库用 orders.entitlement_id。
            conn.execute("UPDATE orders SET entitlement_id=?, hold_account_id=?"
                         " WHERE order_id=?",
                         (eid, home, info["source_order_id"]))

            # 余数补时：让 replay 与 ends_at 完全一致。
            residual = ends_at - ent_mod.replay_on(conn, eid).ends_at
            if residual:
                detail = (f"[{MIGRATE_TAG}] 结转：老系统到期时间与订单重算之差 "
                          f"{'-' if residual < 0 else '+'}{abs(residual) // 86400} 天"
                          f"（老系统按订单结算，含新人/首购加赠的口径不同）")
                if not _compensation_exists(conn, eid, starts_at, residual, detail):
                    conn.execute(
                        """INSERT INTO compensations(entitlement_id, seconds, reason, detail,
                                                     actor, at)
                           VALUES (?,?, 'manual', ?, 'migration:v1', ?)""",
                        (eid, residual, detail[:500], starts_at),
                    )
                    compensations += 1
                ctx.note("residual_compensation",
                         f"权益 {eid[:8]}（{mask(info['email'])}）：老值 {ends_at}，"
                         f"按订单重算 {ends_at - residual}，差额 {residual} 秒补了一条结转记录",
                         severity="warn")

            if ent_mod.replay_on(conn, eid).ends_at != ends_at:
                ctx.conflict(
                    "entitlement_replay_mismatch",
                    f"权益 {eid[:8]} 的 ends_at={ends_at} 与订单流水重算结果不一致")

    for item in excluded:
        ctx.note("entitlement_excluded",
                 f"权益 {item['entitlement_id'][:8]}（{item.get('tier', '?')}，"
                 f"{item.get('email_masked', '?')}）未作为付费权益迁入：{item['reason']}",
                 severity="warn")
    ctx.note("entitlements",
             f"付费用户 {len(paid)} 人，权益 {opened} 份，席位 {seats_written} 行，"
             f"补时 {compensations} 条；未迁入的权益 {len(excluded)} 份")
    if swaps_lost:
        ctx.note("swap_history_lost",
                 f"{swaps_lost} 人的席位代次 >1（老系统换过号）。老库换号时原地覆写，"
                 "没存原号，所以新系统的 swap_records 里没有这一段：本属号从迁移这一刻"
                 "开始记，以当时坐的号为准（2.6 第二条，如实接受）。",
                 swaps_lost, severity="warn")
    return {"paid_users": len(paid), "entitlements": opened, "seats": seats_written,
            "compensations": compensations, "excluded": excluded, "swaps_lost": swaps_lost}


def _compensation_exists(conn: sqlite3.Connection, entitlement_id: str, at: int,
                         seconds: int, detail: str) -> bool:
    """补时表没有自然唯一键（自增 id），所以幂等靠「同一条记录在不在」判。"""
    found = conn.execute(
        "SELECT 1 FROM compensations WHERE entitlement_id=? AND at=? AND seconds=? AND detail=?",
        (entitlement_id, at, seconds, detail[:500])).fetchone()
    return found is not None


def phase_conversations(ctx: Ctx) -> dict[str, Any]:
    """对话台账。正文不在老库（也不该在新库），搬的是「编号、标题、时间、归属、在哪个号上」。

    归属键的还原分两步（老库有 3 种写法）：

      1. `chat:sha256(user_id + ':' + entitlement_id)` —— 用老库的 user_id 和
         entitlement_id 重算一遍就能对上（两种非订单权益编号从老项目读，见
         `V1Probe.owner_eids`）；
      2. 裸 seed —— 试用身份的归属键，直接查 `user_auth.seed`。

    号那一列对不上的（老凭据、空值）写 `mode='unavailable'`：历史列表里照常有标题，
    点开说明原因（2.6 第三条）。凭据原文**不写进新库**，只留空。
    """
    from chatshare.mirror import history as hist

    old_conv = rows(ctx.src, "SELECT * FROM conversations")
    accounts = {r["account_id"] for r in rows(ctx.src, "SELECT account_id FROM accounts")}
    tokens_to_account = {r["token"]: r["account_id"]
                         for r in rows(ctx.src, "SELECT token, account_id FROM accounts")}
    auth = {r["user_id"]: r for r in rows(ctx.src, "SELECT * FROM user_auth")}
    by_seed = {r["seed"]: r["user_id"] for r in rows(ctx.src, "SELECT seed, user_id FROM user_auth")}

    keymap: dict[str, str] = {}
    for uid in auth:
        for eid in ctx.probe.owner_eids():
            keymap[chat_owner_key(uid, eid)] = uid
    for ent in rows(ctx.src, "SELECT entitlement_id, user_id FROM user_entitlements"):
        keymap[chat_owner_key(ent["user_id"], ent["entitlement_id"])] = ent["user_id"]

    written = 0
    unavailable = 0
    orphan_owner: list[str] = []
    rotated: list[str] = []
    by_owner_kind = {"chat_key": 0, "seed": 0, "unknown": 0}

    with ctx.db.write() as conn:
        for row in old_conv:
            conv_id = str(row.get("conv_id") or "")
            if not conv_id:
                continue
            key = str(row.get("seed") or "")
            if key in keymap:
                owner_id, kind = keymap[key], "chat_key"
            elif key in by_seed:
                owner_id, kind = by_seed[key], "seed"
            else:
                owner_id, kind = None, "unknown"
            by_owner_kind[kind] += 1

            raw_account = str(row.get("account") or "")
            account_id = raw_account if raw_account in accounts else tokens_to_account.get(raw_account)
            if account_id is None:
                mode = "unavailable"
                unavailable += 1
                rotated.append(conv_id)
                account_id = ""
            else:
                mode = "writable"

            if owner_id is None:
                # 归属键对不上任何人（孤儿 seed），挂不到人名下。不猜。
                orphan_owner.append(conv_id)
                continue

            created = iso_to_unix(row.get("create_time")) or ctx.at
            updated = iso_to_unix(row.get("update_time")) or created
            conn.execute(
                """INSERT OR IGNORE INTO conversations(conv_id, owner_id, account_id, title,
                                                       mode, created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?)""",
                (conv_id, owner_id, account_id, str(row.get("title") or "")[:200],
                 mode, created, updated),
            )
            written += 1

    if orphan_owner:
        ctx.note("conversation_owner_unknown",
                 f"{len(orphan_owner)} 条对话的归属键对不上任何用户（孤儿 seed），未迁入："
                 + ", ".join(c[:8] for c in orphan_owner[:10]),
                 len(orphan_owner), severity="warn")
    if unavailable:
        ctx.note("conversation_unavailable",
                 f"{unavailable} 条对话记的是已经轮换掉的旧凭据（或空值），"
                 "迁成 mode='unavailable'：列表里照常显示标题，点开说明原因。凭据原文没有写进新库。",
                 unavailable, severity="warn")
    visible_only = [r for r in old_conv if int(r.get("is_visible") or 1) != 1]

    if visible_only:
        ctx.note("conversation_visibility_homeless",
                 f"{len(visible_only)} 条对话在列表里不可见（is_visible=0）；新 schema 的 "
                 "conversations 没有这一列，可见性不迁（它们会出现在历史列表里）",
                 len(visible_only), severity="warn")
    archived = [r for r in old_conv if int(r.get("is_archived") or 0) == 1]
    if archived:
        ctx.note("conversation_archive_homeless",
                 f"{len(archived)} 条对话被归档（is_archived=1）；新 schema 没有这一列",
                 len(archived), severity="warn")
    ctx.note("conversations",
             f"对话 {len(old_conv)} 条，迁入 {written} 条（chat 归属键 {by_owner_kind['chat_key']}、"
             f"裸 seed {by_owner_kind['seed']}、对不上 {by_owner_kind['unknown']}）；"
             f"其中号对不上、标为不可用 {unavailable} 条")
    return {"conversations": written, "unavailable": unavailable,
            "orphan_owner": len(orphan_owner), "by_owner_kind": by_owner_kind}


def phase_credits(ctx: Ctx) -> dict[str, Any]:
    """非付费用户统一进入新规则：每人 10 次 Plus 体验，7 天有效（Q88）。

    付费用户不发：06-benefits 的「对已有用户」写的是「每个**非付费用户**切换时得到
    10 次」。付费用户按老规则履行，见 phase_entitlements。

    来源写 `migrate`（`routes_account.py` 里有对应的中文标签「迁移补发」），
    `ref` 固定 'v1-cutover' —— 唯一索引 (user_id, source, ref) 让重跑不会发第二次。

    付费用户的判定在这里**重新算一遍**，不靠 `phase_entitlements` 留下的内存状态：
    检查点续跑时那个阶段可能被跳过，而「谁不该拿这 10 次」是一个必须永远正确的
    事实，不能依赖阶段执行顺序。
    """
    paid, _ = classify_paid_users(ctx)
    ctx.paid_users = set(paid)
    all_users = [r["user_id"] for r in target_rows(ctx, "SELECT user_id FROM users")]
    granted = 0
    with ctx.db.write() as conn:
        for user_id in all_users:
            if user_id in ctx.paid_users:
                continue
            credits.grant_on(conn, user_id=user_id, amount=CUTOVER_CREDITS,
                             source=credits.MIGRATE, ref=MIGRATE_TAG, now=ctx.at,
                             expires_at=ctx.at + CUTOVER_CREDIT_DAYS * 86400)
            granted += 1

    skipped = len(all_users) - granted
    ctx.note("credits",
             f"非付费用户 {granted} 人各发 {CUTOVER_CREDITS} 次、{CUTOVER_CREDIT_DAYS} 天有效；"
             f"付费用户 {skipped} 人未发（按老规则履行，见 Q88）")
    old_trial = sum(len(read_optional(ctx.src, t)) for t in
                    ("trial_grants", "trial_windows", "trial_reservations",
                     "newcomer_experience", "promotion_claims", "promotion_rewards",
                     "promotion_signins", "experience_tasks"))
    ctx.note("old_benefits_not_migrated",
             f"老规则的试用/签到/邀请/奖励共 {old_trial} 行一律不搬、不折算（Q88 / PRD 11）",
             old_trial)
    return {"credits_granted": granted, "paid_users_skipped": skipped,
            "old_benefit_rows_not_migrated": old_trial}


def phase_promo(ctx: Ctx) -> dict[str, Any]:
    """活动码。

    老码送的是「N 小时 Plus 体验 + 签到规则」，新 `promo_codes` 送的是固定次数 ——
    两者语义不同，直接激活会改变赠送内容。所以**以停用状态迁入**（`active=0`）：
    渠道与编号留档，由人复核后决定是否启用。这一条连同 Q88 的公告一起说。
    """
    campaigns = read_optional(ctx.src, "promotion_campaigns")
    inserted = 0
    with ctx.db.write() as conn:
        for camp in campaigns:
            code = str(camp.get("code") or camp.get("id") or "").strip()
            if not code:
                continue
            channel = str(camp.get("source_label") or camp.get("source") or "v1")[:80]
            conn.execute(
                """INSERT OR IGNORE INTO promo_codes(code, channel, credit_amount,
                                                     valid_days, active, created_at)
                   VALUES (?,?,?,?,0,?)""",
                (code[:80], channel, config.settings.trial_credits,
                 30, int(camp.get("created_at") or ctx.at)),
            )
            inserted += 1

    if campaigns:
        active = [str(c.get("code")) for c in campaigns if c.get("status") == "active"]
        ctx.note("promo_codes",
                 f"老活动码 {inserted} 个以**停用**状态迁入；老码的旧语义（Plus 时长礼包 + 签到规则）"
                 f"在新系统里没有对应，未迁入。其中老库里 active 的有 {len(active)} 个"
                 f"（{', '.join(active) or '无'}），切换后需按公告处理。",
                 inserted, severity="warn")
    pool = read_optional(ctx.src, "promotion_pool")
    if pool:
        ctx.note("promotion_pool_homeless",
                 f"老库福利池 {len(pool)} 个号在新 schema 里没有对应表（新规则改为动态调度），未迁入",
                 len(pool), severity="warn")
    return {"promo_codes": inserted, "campaigns": len(campaigns)}


def phase_free_mounts(ctx: Ctx) -> dict[str, Any]:
    """Free 挂载（老库放在 `meta` 的 `chat.free-access.v1:<user_id>` 里）。

    这不是「旧试用/奖励」，是「这个人现在坐在哪个 Free 号上」。搬它，Free 用户
    切换后仍然能进聊天域（`entry.resolve_seat` 没有挂载会直接 Denied），旧对话
    也还能在原号上继续。
    """
    meta = rows(ctx.src, "SELECT key, value FROM meta WHERE key LIKE 'chat.free-access.v1:%'")
    accounts = {r["account_id"] for r in target_rows(ctx, "SELECT account_id FROM accounts")}
    users = {r["user_id"] for r in target_rows(ctx, "SELECT user_id FROM users")}
    written = skipped = 0
    with ctx.db.write() as conn:
        for row in meta:
            user_id = str(row["key"]).split(":", 1)[1]
            try:
                payload = json.loads(row["value"] or "{}")
            except ValueError:
                continue
            account_id = str(payload.get("account_id") or "")
            if user_id not in users or account_id not in accounts:
                skipped += 1
                continue
            conn.execute(
                "INSERT OR IGNORE INTO free_mounts(user_id, account_id, mounted_at)"
                " VALUES (?,?,?)",
                (user_id, account_id, ctx.at),
            )
            written += 1

    test_grants = rows(ctx.src, "SELECT key FROM meta WHERE key LIKE 'chat.test-access.v1:%'")
    if test_grants:
        ctx.note("test_access_homeless",
                 f"{len(test_grants)} 条测试授权（chat.test-access.v1:*）在新 schema 里没有对应表，未迁入",
                 len(test_grants), severity="warn")
    ctx.note("free_mounts", f"Free 挂载迁入 {written} 条，跳过 {skipped} 条（用户或号不在新库里）")
    return {"free_mounts": written, "skipped": skipped}


PHASE_FUNCS = {
    "schema": phase_schema,
    "users": phase_users,
    "pool": phase_pool,
    "orders": phase_orders,
    "entitlements": phase_entitlements,
    "conversations": phase_conversations,
    "credits": phase_credits,
    "promo": phase_promo,
    "free_mounts": phase_free_mounts,
}


# ============================================================
# 7 源数据选择
# ============================================================

def find_newest_source() -> pathlib.Path:
    """在工作目录里找最新的生产快照。找不到就让调用方显式给 --source。"""
    candidates: list[pathlib.Path] = []
    for pattern in ("work/**/*production-copy*.db", "work/**/*production-copy*.sqlite"):
        candidates.extend(p for p in REPO_ROOT.glob(pattern) if p.is_file())
    if not candidates:
        raise SystemExit("没有找到生产快照，请用 --source 指定")
    return max(candidates, key=lambda p: p.stat().st_mtime)


def source_watermark(src: sqlite3.Connection) -> int:
    """老库里最新的一条业务时间。演练时把迁移时刻钉在这里，结果就可复现。"""
    marks = [r["t"] for r in rows(src, "SELECT MAX(updated_at) AS t FROM orders")]
    marks += [r["t"] for r in rows(src, "SELECT MAX(updated_at) AS t FROM accounts")]
    marks += [r["t"] for r in rows(src, "SELECT MAX(updated_at) AS t FROM user_auth")]
    return max(int(m or 0) for m in marks)


# ============================================================
# 8 CLI
# ============================================================

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="把 v1 数据搬进 v2")
    parser.add_argument("--source", type=pathlib.Path, default=None,
                        help="老库副本（默认取最新的 production-copy*）")
    parser.add_argument("--target", type=pathlib.Path, default=config.settings.db_path,
                        help="新库路径")
    parser.add_argument("--at", type=int, default=None,
                        help="迁移时刻（UTC 秒）。默认取老库最新业务时间")
    parser.add_argument("--old-root", type=pathlib.Path, default=REPO_ROOT,
                        help="老项目根目录（提供 utils/entitlements.py 的那一层）")
    parser.add_argument("--state", type=pathlib.Path, default=None,
                        help="检查点文件（默认 <target>.migration-state.json）")
    parser.add_argument("--summary", type=pathlib.Path, default=None,
                        help="摘要 JSON（默认 <target>.migration-summary.json）")
    parser.add_argument("--fresh", action="store_true", help="忽略已存在的检查点，从头跑")
    parser.add_argument("--quiet", action="store_true", help="不打印每阶段的进度")
    return parser


def run_migration(*, source: pathlib.Path, target: pathlib.Path, at: int, probe: Any,
                  state_path: pathlib.Path | None = None,
                  summary_path: pathlib.Path | None = None, fresh: bool = False,
                  log: Callable[[str], None] = print) -> Ctx:
    """跑一次迁移。`probe` 必须是上下文管理器，见 `ExpirySource`。

    规则层测试直接调这个函数并注入假的 probe —— 测试离线，不碰老项目。
    """
    source = pathlib.Path(source)
    target = pathlib.Path(target)
    target.parent.mkdir(parents=True, exist_ok=True)
    state_path = state_path or target.with_suffix(target.suffix + ".migration-state.json")
    summary_path = summary_path or target.with_suffix(target.suffix + ".migration-summary.json")

    if fresh and state_path.exists():
        state_path.unlink()
    checkpoint = Checkpoint(state_path, source_fingerprint(source, at))

    src = open_source(source)
    db = Db(target)
    ctx = Ctx(src=src, db=db, at=at, probe=_NULL_PROBE, source_path=source)
    try:
        with probe as active_probe:
            ctx.probe = active_probe
            for phase in PHASES:
                if checkpoint.done(phase):
                    log(f"  [skip] {phase}（检查点里已完成）")
                    continue
                counts = PHASE_FUNCS[phase](ctx)
                ctx.counts[phase] = counts
                checkpoint.record(phase, counts)
                log(f"  [done] {phase}: {json.dumps(counts, ensure_ascii=False, default=str)}")
    finally:
        db.close_all()
        src.close()

    checkpoint.merge(ctx)
    summary = {"source": str(source), "target": str(target), "at": at,
               "phases": checkpoint.data["phases"], "counts": ctx.counts,
               "notes": ctx.notes, "conflicts": ctx.conflicts,
               "paid_users": sorted(ctx.paid_users)}
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=1))
    return ctx


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    source = args.source or find_newest_source()
    target = pathlib.Path(args.target)
    state_path = args.state or target.with_suffix(target.suffix + ".migration-state.json")
    summary_path = args.summary or target.with_suffix(target.suffix + ".migration-summary.json")

    with open_source(source) as watermark_conn:
        at = args.at if args.at is not None else source_watermark(watermark_conn)

    print(f"源：{source}")
    print(f"目标：{target}")
    print(f"迁移时刻：{at}（{time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime(at))}）")

    probe = V1Probe(args.old_root, source)
    ctx = run_migration(source=source, target=target, at=at, probe=probe,
                        state_path=state_path, summary_path=summary_path,
                        fresh=args.fresh,
                        log=(lambda _line: None) if args.quiet else print)
    print(f"摘要：{summary_path}")

    if ctx.conflicts:
        print(f"\n冲突 {len(ctx.conflicts)} 条 —— 对账会判失败：")
        for item in ctx.conflicts:
            print(f"  * [{item['code']}] {item['detail']}")
        return 2
    print(f"\n迁移完成，无冲突。备注 {len(ctx.notes)} 条。")
    return 0


class _NullProbe:
    """占位：真正的 probe 在上下文里才装上。任何早于它的调用都是编程错误。"""

    def tier_expiry(self, email: str, tier: str, now: int) -> int | None:
        raise RuntimeError("probe 未安装")

    def retention_days(self, sub_days: int) -> int:
        raise RuntimeError("probe 未安装")

    def owner_eids(self) -> tuple[str, ...]:
        raise RuntimeError("probe 未安装")


_NULL_PROBE = _NullProbe()


if __name__ == "__main__":
    raise SystemExit(main())
