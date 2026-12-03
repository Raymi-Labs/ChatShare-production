"""上游账号：增删查与导入（方案 4.2 / PRD 08）。

两个状态字段各管一件事，不互相重复：

* ``accounts.status``    —— 生命周期：``probing``（还没通过完整检查，不可分配）/ ``normal`` / ``disabled``
* ``state_cards.status`` —— 健康三态：``normal`` / ``busy`` / ``fault``

健康三态的唯一来源是状态卡（闸口与 health 在写，本模块只读，不重算一遍）。
分配要求两者都正常：通过完整检查，并且健康。

「删」用下线（``disable``）表达，不真删行：席位、换号台账、健康证据都引用账号，
账本是永久的（schema.sql 开头三条原则）。
"""
from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Mapping

from chatshare import clock, config, ids
from chatshare.db import Db
from chatshare.errors import Conflict, NotFound
from chatshare.pool import egress
from chatshare.upstream.credentials import read_credentials
from chatshare.upstream.gate import enter_busy, enter_fault

PLAN_PLUS = "plus"
PLAN_PRO = "pro"
PLAN_PRO_LITE = "prolite"
PLAN_FREE = "free"
# 上游的四档。**没有「Pro Lite 折算成 Pro」这一步**：它是上游真实存在的一档，
# 折算会让「这个号能提供什么」变成一句猜的话。它现在不参与售卖
#（`pick_paid` 按订单的档位精确匹配），要用它得先决定按哪一档卖。
PLAN_TYPES = (PLAN_PLUS, PLAN_PRO, PLAN_PRO_LITE, PLAN_FREE)

LIFECYCLE_PROBING = "probing"
LIFECYCLE_NORMAL = "normal"
LIFECYCLE_DISABLED = "disabled"

# 新导入的号写这条理由：它同时说明「为什么是繁忙」和「怎么才能转正常」。
IMPORT_REASON = "新导入，待完整检查"

# 凭据的种类。`jar` 是**上游下发的那一整包 cookie**（设备身份、Cloudflare 放行票据…），
# 由 `pool/session_jar` 定期从出网会话快照回来——它跟 `sess` 一样是账号身份的一部分，
# 少了它一部分请求会被回挑战页（见 `upstream/credentials.cookies_of`）。
CREDENTIAL_KINDS = ("sess", "at", "rt", "jar")


@dataclass(frozen=True)
class Account:
    account_id: str
    plan_type: str
    status: str
    egress_id: str | None
    fingerprint: dict
    note: str
    created_at: int
    disabled_at: int | None


@dataclass(frozen=True)
class Health:
    """状态卡。账号健康的唯一来源（方案 1.4）。"""

    status: str
    reason: str
    cooldown_until: int
    since: int
    downgrade_at: int


@dataclass(frozen=True)
class ImportItem:
    """从旧系统搬一个号过来的材料。凭据只是访问材料，不进日志。"""

    plan_type: str
    egress_id: str | None = None
    fingerprint: dict = field(default_factory=dict)
    credentials: Mapping[str, str] = field(default_factory=dict)
    note: str = ""


def _account(row: sqlite3.Row) -> Account:
    return Account(
        account_id=row["account_id"],
        plan_type=row["plan_type"],
        status=row["status"],
        egress_id=row["egress_id"],
        fingerprint=json.loads(row["fingerprint"] or "{}"),
        note=row["note"],
        created_at=row["created_at"],
        disabled_at=row["disabled_at"],
    )


def _health(row: sqlite3.Row) -> Health:
    return Health(
        status=row["status"],
        reason=row["reason"],
        cooldown_until=row["cooldown_until"],
        since=row["since"],
        downgrade_at=row["downgrade_at"],
    )


def _require_plan(plan_type: str) -> None:
    if plan_type not in PLAN_TYPES:
        raise ValueError(f"未知档位: {plan_type}")


def _insert_account(
    conn: sqlite3.Connection,
    account_id: str,
    plan_type: str,
    egress_id: str | None,
    fingerprint: dict,
    note: str,
    now: int,
) -> None:
    """造一个不能分配的新号：生命周期是 probing，状态卡是繁忙。

    PRD 判定表：新导入、还没完成完整检查 → 繁忙（不是故障），所以它不接新用户，
    但也不会被当成坏号换走。繁忙有时限，24 小时没查通就升级为故障，进管理员待办。
    """
    conn.execute(
        "INSERT INTO accounts(account_id, plan_type, status, egress_id, fingerprint, note, created_at)"
        " VALUES (?,?,?,?,?,?,?)",
        (account_id, plan_type, LIFECYCLE_PROBING, egress_id,
         json.dumps(fingerprint, ensure_ascii=False), note, now),
    )
    # 新号一律先记「繁忙（未完成检查）」，检查通过才变正常。
    # 走闸口那一个写入点，不在这里另写一份 SQL——状态卡是账号健康的唯一来源。
    enter_busy(conn, account_id, now, 0, IMPORT_REASON,
               config.settings.busy_upgrade_hours * 3600)


def _put_credential(conn: sqlite3.Connection, account_id: str, kind: str, secret: str, now: int) -> None:
    """写凭据。轮换即新增一行，旧行标退休，不覆盖历史（方案 2.4）。"""
    if kind not in CREDENTIAL_KINDS:
        raise ValueError(f"未知凭据类型: {kind}")
    row = conn.execute(
        "SELECT MAX(version) FROM account_credentials WHERE account_id=?", (account_id,)
    ).fetchone()
    version = (row[0] or 0) + 1
    conn.execute(
        "INSERT INTO account_credentials(account_id, version, kind, secret, created_at) VALUES (?,?,?,?,?)",
        (account_id, version, kind, secret, now),
    )
    conn.execute(
        "UPDATE account_credentials SET retired_at=? WHERE account_id=? AND kind=? AND version<?",
        (now, account_id, kind, version),
    )


# ---------------------------------------------------------------- 增 / 导入


async def add(
    db: Db,
    *,
    plan_type: str,
    egress_id: str | None = None,
    fingerprint: Mapping[str, object] | None = None,
    note: str = "",
    at: int | None = None,
) -> str:
    """新建一个号。先为 probing，完整检查通过后才 normal。"""
    _require_plan(plan_type)
    now = clock.now() if at is None else at
    account_id = ids.account_id()

    def job(conn: sqlite3.Connection) -> str:
        if egress_id is not None:
            egress.require_room(conn, egress_id)
        _insert_account(conn, account_id, plan_type, egress_id, dict(fingerprint or {}), note, now)
        return account_id

    return await db.run_write(job)


async def import_many(db: Db, items: list[ImportItem], *, at: int | None = None) -> list[str]:
    """批量导入。每个号建完是 probing，检查通过才转 normal。

    导入是运营动作，一次事务：搬一半失败比不搬更难收拾。
    """
    now = clock.now() if at is None else at
    created: list[str] = []

    def job(conn: sqlite3.Connection) -> list[str]:
        for item in items:
            _require_plan(item.plan_type)
            if item.egress_id is not None:
                egress.require_room(conn, item.egress_id)
            account_id = ids.account_id()
            _insert_account(conn, account_id, item.plan_type, item.egress_id,
                            dict(item.fingerprint), item.note, now)
            for kind, secret in item.credentials.items():
                _put_credential(conn, account_id, kind, secret, now)
            created.append(account_id)
        return created

    return await db.run_write(job)


async def put_credential(db: Db, account_id: str, kind: str, secret: str, *, at: int | None = None) -> None:
    """写一份新凭据（轮换）或补一份缺的。"""
    now = clock.now() if at is None else at

    def job(conn: sqlite3.Connection) -> None:
        _exists(conn, account_id)
        _put_credential(conn, account_id, kind, secret, now)

    await db.run_write(job)


async def mark_checked(db: Db, account_id: str, *, at: int | None = None) -> None:
    """完整检查通过：这个号可以分配了。

    只动生命周期。健康三态由健康检查那一步自己写状态卡（闸口或 health）。
    """
    now = clock.now() if at is None else at

    def job(conn: sqlite3.Connection) -> None:
        cur = conn.execute(
            "UPDATE accounts SET status=? WHERE account_id=? AND status=?",
            (LIFECYCLE_NORMAL, account_id, LIFECYCLE_PROBING),
        )
        if cur.rowcount == 0:
            _exists(conn, account_id)

    await db.run_write(job)


# ---------------------------------------------------------------- 下线 / 恢复


async def disable(db: Db, account_id: str, reason: str, *, at: int | None = None) -> None:
    """管理员手动下线。

    按 PRD 走故障流程：状态卡写成故障，用户被换走（由 swap 做，原因记为人工），
    并且不再自动复查（恢复条件是「管理员恢复」）。
    """
    now = clock.now() if at is None else at

    def job(conn: sqlite3.Connection) -> None:
        _exists(conn, account_id)
        conn.execute(
            "UPDATE accounts SET status=?, disabled_at=? WHERE account_id=?",
            (LIFECYCLE_DISABLED, now, account_id),
        )
        enter_fault(conn, account_id, now, f"人工下线：{reason}")

    await db.run_write(job)


async def enable(db: Db, account_id: str) -> None:
    """管理员恢复：只清掉「下线」这个标记。

    状态卡不动——能不能用要由下一次完整检查给证据，不靠管理员一句话。
    """

    def job(conn: sqlite3.Connection) -> None:
        row = require(conn, account_id)
        if row["status"] != LIFECYCLE_DISABLED:
            raise Conflict(f"账号不在下线状态: {account_id} ({row['status']})")
        conn.execute(
            "UPDATE accounts SET status=?, disabled_at=NULL WHERE account_id=?",
            (LIFECYCLE_NORMAL, account_id),
        )

    await db.run_write(job)


# ---------------------------------------------------------------- 查


async def get(db: Db, account_id: str) -> Account:
    def job(conn: sqlite3.Connection) -> Account:
        return _account(require(conn, account_id))

    return await db.run_read(job)


async def list_accounts(
    db: Db,
    *,
    plan_type: str | None = None,
    egress_id: str | None = None,
    lifecycle: str | None = None,
) -> list[Account]:
    def job(conn: sqlite3.Connection) -> list[Account]:
        where, args = [], []
        if plan_type is not None:
            where.append("plan_type = ?")
            args.append(plan_type)
        if egress_id is not None:
            where.append("egress_id = ?")
            args.append(egress_id)
        if lifecycle is not None:
            where.append("status = ?")
            args.append(lifecycle)
        sql = "SELECT * FROM accounts"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at, account_id"
        return [_account(r) for r in conn.execute(sql, args).fetchall()]

    return await db.run_read(job)


async def health_of(db: Db, account_id: str) -> Health:
    """读状态卡。不重算：这里读到的就是闸口和 health 写下的结论。"""

    def job(conn: sqlite3.Connection) -> Health:
        row = conn.execute("SELECT * FROM state_cards WHERE account_id=?", (account_id,)).fetchone()
        if row is None:
            raise NotFound(f"账号没有状态卡: {account_id}")
        return _health(row)

    return await db.run_read(job)


async def plan_of(db: Db, account_id: str) -> str:
    def job(conn: sqlite3.Connection) -> str:
        return require(conn, account_id)["plan_type"]

    return await db.run_read(job)


async def egress_of(db: Db, account_id: str) -> str | None:
    def job(conn: sqlite3.Connection) -> str | None:
        return require(conn, account_id)["egress_id"]

    return await db.run_read(job)


async def credentials_of(db: Db, account_id: str) -> dict[str, str]:
    """当前有效的凭据，已按上游口径剥掉存储前缀（轮换后旧版本退休，只取没退休的那份）。

    剥前缀这件事在 :mod:`chatshare.upstream.credentials` 里做——闸口放行读的是同一份，
    口径写两遍一定有一份先漂移。
    """
    return await db.run_read(lambda conn: read_credentials(conn, account_id))


async def set_plan(db: Db, account_id: str, plan_type: str, *, at: int | None = None) -> None:
    """改档位。管理员把订阅失效的号转去 Free 车队时用（PRD 判定表「订阅」行）。"""
    _require_plan(plan_type)

    def job(conn: sqlite3.Connection) -> None:
        _exists(conn, account_id)
        conn.execute("UPDATE accounts SET plan_type=? WHERE account_id=?", (plan_type, account_id))

    await db.run_write(job)


# ---------------------------------------------------------------- 同步小工具（供池内其他模块在事务里调用）


def require(conn: sqlite3.Connection, account_id: str) -> sqlite3.Row:
    """取账号行；不存在就抛 NotFound。池内模块在事务里也用这个。"""
    row = conn.execute("SELECT * FROM accounts WHERE account_id=?", (account_id,)).fetchone()
    if row is None:
        raise NotFound(f"账号不存在: {account_id}")
    return row


def _exists(conn: sqlite3.Connection, account_id: str) -> None:
    require(conn, account_id)


def assignable(conn: sqlite3.Connection, account_id: str) -> bool:
    """能不能分给用户：通过完整检查（accounts）且健康（state_cards）。

    两件事各有各的家，所以这里要同时满足；不是把健康算两遍。
    """
    row = conn.execute(
        """SELECT a.status AS lifecycle, c.status AS health
           FROM accounts a JOIN state_cards c ON c.account_id = a.account_id
           WHERE a.account_id = ?""",
        (account_id,),
    ).fetchone()
    return row is not None and row["lifecycle"] == LIFECYCLE_NORMAL and row["health"] == "normal"
