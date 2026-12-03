"""槽位：这个号的会话由哪台 webchat Chrome Pool 供。

## 分工

业务站**不直接连槽位**：webchat 的 API 和 Chrome Pool 面板都只绑宿主回环
（`127.0.0.1:8787` / `8791` / `8792`），容器够不到。所以这里只写库：

  * 后台把「这个号属于哪个槽位」写进 `accounts`，并排一个 `export` 作业；
  * 宿主侧的 `chatshare-slot-worker` 认领作业，调 webchat 的导出接口，
    把拿到的 cookie/UA/出口写成**一版普通凭据**（和命令行导入同一个形状）。

镜像因此完全不用知道槽位的存在：它只认识 jar / ST / UA / 代理。

## 两种应用面，一个号

同一个号以 ST 服务 chatshare、以 RT 服务中转站。所以 `codex_rt` 存在这里，
但它**不是**另一份账号，也不参与会话导出——它是中转站那一面的凭据形态。

## 自动恢复

会话失效（`session_dead`）或连续匿名（`anonymous_credential`）时，后台会给
槽位号排一次导出——这正是「能自动化就自动化」那一条。限速：同一个号
30 分钟内只自动导一次，否则一个真的死掉的槽位会被反复拉起浏览器。
"""
from __future__ import annotations

import re
import secrets
import sqlite3

from . import audit, clock, ids
from .db import one

SLOT_ID = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
WEBCHAT_SCHEMES = ("http", "https")

# 自动恢复的限速。见模块文档。
RECOVERY_GAP = 30 * clock.MINUTE

# 作业种类。`export` 是唯一会产生新凭据的那种。
EXPORT = "export"
KINDS = (EXPORT,)


def set_slot_on(conn: sqlite3.Connection, account_id: str, slot_id: str,
                webchat: str, webchat_id: str, codex_rt: str,
                actor: str, at: int | None = None) -> bool:
    """绑定/更新这个号的槽位。返回是否排了一次导出。

    空 `slot_id` 表示解绑（走 `clear_slot_on`，这里不隐式解绑——一个手滑的
    空框不该把正在服务的号从槽位上摘下来）。

    `codex_rt` **只进库，不进审计**：它是中转站那一面的凭据。
    """
    at = clock.now() if at is None else at
    slot_id = slot_id.strip()
    if not slot_id or not SLOT_ID.match(slot_id):
        raise ValueError("slot_id")
    webchat = webchat.strip().rstrip("/")
    if not webchat.startswith(WEBCHAT_SCHEMES) or "://" not in webchat:
        raise ValueError("slot_webchat")
    webchat_id = webchat_id.strip()
    if not webchat_id or not SLOT_ID.match(webchat_id):
        raise ValueError("slot_webchat_id")

    row = one(conn, "SELECT * FROM accounts WHERE account_id=?", account_id)
    if row is None:
        raise KeyError(account_id)

    from .chrome_imports import require_profile_on
    require_profile_on(conn, slot_id, webchat_id, account_id)
    changed = (row["slot_id"] != slot_id or row["slot_webchat"] != webchat
               or row["slot_webchat_id"] != webchat_id)
    # RT 框留空 = 不改：它是一份凭据，**不回显**，所以不能要求运营每次重贴。
    rt = codex_rt.strip()[:8000] or row["codex_rt"]
    conn.execute(
        """UPDATE accounts SET slot_id=?, slot_webchat=?, slot_webchat_id=?,
                               codex_rt=?, slot_state=CASE WHEN ? THEN 'unverified' ELSE slot_state END,
                               binding_revision=binding_revision+?
           WHERE account_id=?""",
        (slot_id, webchat, webchat_id, rt, changed, int(changed), account_id),
    )
    audit.record_on(conn, actor, audit.ACCOUNT_STATE, account_id,
                    f"槽位 → {slot_id}（webchat {webchat}/{webchat_id}）", at)
    if changed or not row["slot_id"]:
        enqueue_on(conn, account_id, EXPORT, "绑定槽位后刷新会话", at)
        return True
    return False


def clear_slot_on(conn: sqlite3.Connection, account_id: str, actor: str,
                  at: int | None = None) -> None:
    """解绑槽位。**不删凭据**：这个号继续用现在这一版凭据服务，直到有人
    导入新的。解绑只是一个配置动作，不是下线。"""
    at = clock.now() if at is None else at
    conn.execute(
        """UPDATE accounts SET slot_id='', slot_webchat='', slot_webchat_id='',
                               slot_state='', binding_revision=binding_revision+1
           WHERE account_id=?""", (account_id,))
    audit.record_on(conn, actor, audit.ACCOUNT_STATE, account_id, "解绑槽位", at)


def set_slot_state_on(conn: sqlite3.Connection, account_id: str,
                      state: str) -> None:
    conn.execute("UPDATE accounts SET slot_state=? WHERE account_id=?",
                 (state[:40], account_id))


def ensure_relay_egress_on(conn: sqlite3.Connection, url: str, actor: str,
                           at: int | None = None) -> str:
    """槽位出口的那条 egress 行。同一个中继地址只有一个出口。

    worker 写凭据时把号指到这条出口上：镜像从 `socks5://172.20.0.1:<port>`
    出去，那是宿主转进槽位浏览器同一条隧道的中继——**镜像和浏览器同出口**。
    """
    at = clock.now() if at is None else at
    url = url.strip()
    row = one(conn, "SELECT egress_id FROM egress WHERE url=?", url)
    if row is not None:
        return row["egress_id"]
    egress_id = "g_" + ids.compensation()[2:]
    conn.execute(
        """INSERT INTO egress(egress_id, url, label, max_accounts, state, created_at)
           VALUES (?,?,?,?, 'active', ?)""",
        (egress_id, url, "槽位中继", 50, at))
    audit.record_on(conn, actor, audit.ACCOUNT_STATE, egress_id, "新建槽位出口", at)
    return egress_id


def enqueue_on(conn: sqlite3.Connection, account_id: str, kind: str,
               detail: str = "", at: int | None = None) -> int | None:
    """排一个作业。**同号同种最多一个在队列里**：连点三下只该导一次。"""
    at = clock.now() if at is None else at
    if kind not in KINDS:
        raise ValueError(kind)
    revision = one(conn, "SELECT binding_revision FROM accounts WHERE account_id=?", account_id)["binding_revision"]
    conn.execute("""UPDATE slot_jobs SET state='failed', detail='binding changed', finished_at=?
        WHERE account_id=? AND state IN ('queued','running') AND binding_revision<>?""",
        (at, account_id, revision))
    pending = one(conn, """SELECT id FROM slot_jobs
                           WHERE account_id=? AND kind=? AND state IN ('queued','running')
                           ORDER BY id DESC LIMIT 1""", account_id, kind)
    if pending is not None:
        return None
    cur = conn.execute(
        "INSERT INTO slot_jobs(account_id, kind, detail, created_at, binding_revision) VALUES (?,?,?,?,?)",
        (account_id, kind, detail[:300], at, revision))
    return int(cur.lastrowid)


LEASE_SECONDS = 300


def claim_next_on(conn: sqlite3.Connection, at: int) -> sqlite3.Row | None:
    """Reclaim crashed workers, then atomically issue a fresh fencing token."""
    conn.execute("UPDATE slot_jobs SET state='queued' WHERE kind='export' AND state='running' AND lease_until<=?", (at,))
    conn.execute("""UPDATE slot_jobs SET state='failed', detail='binding changed', finished_at=?
        WHERE kind='export' AND state='queued' AND NOT EXISTS (SELECT 1 FROM accounts a
        WHERE a.account_id=slot_jobs.account_id AND a.binding_revision=slot_jobs.binding_revision)""", (at,))
    conn.execute("UPDATE slot_jobs SET state='failed',detail='busy_deadline',finished_at=? "
                 "WHERE kind='export' AND state='queued' AND (created_at+1800<=? OR attempt>=60)", (at, at))
    row = one(conn, """SELECT j.* FROM slot_jobs j JOIN accounts a USING(account_id)
        WHERE j.kind='export' AND j.state='queued' AND j.available_at<=? AND NOT EXISTS (
          SELECT 1 FROM chrome_imports d WHERE d.slot_id=a.slot_id AND d.expires_at>?
          AND d.state IN ('opening','browser','validating')
        ) ORDER BY j.id LIMIT 1""", at, at)
    if row is None:
        return None
    token = secrets.token_hex(16)
    cur = conn.execute("""UPDATE slot_jobs SET state='running', started_at=?, lease_until=?,
        attempt=attempt+1, worker_token=? WHERE id=? AND state='queued'""",
        (at, at + LEASE_SECONDS, token, row["id"]))
    return one(conn, "SELECT * FROM slot_jobs WHERE id=?", row["id"]) if cur.rowcount == 1 else None


def current_job_on(conn, job, at: int) -> bool:
    return one(conn, """SELECT 1 FROM slot_jobs j JOIN accounts a ON a.account_id=j.account_id
        WHERE j.id=? AND j.state='running' AND j.worker_token=? AND j.lease_until>?
        AND j.binding_revision=? AND a.binding_revision=j.binding_revision""",
        job["id"], job["worker_token"], at, job["binding_revision"]) is not None


def finish_on(conn: sqlite3.Connection, job_id: int, ok: bool, detail: str,
              at: int | None = None, *, worker_token: str) -> bool:
    at = clock.now() if at is None else at
    cur = conn.execute("""UPDATE slot_jobs SET state=?, detail=?, finished_at=?, lease_until=0
        WHERE id=? AND state='running' AND worker_token=? AND lease_until>?
        AND EXISTS (SELECT 1 FROM accounts a WHERE a.account_id=slot_jobs.account_id
                    AND a.binding_revision=slot_jobs.binding_revision)""",
        ("done" if ok else "failed", detail[:300], at, job_id, worker_token, at))
    return cur.rowcount == 1


def jobs_on(conn: sqlite3.Connection, account_id: str,
            limit: int = 3) -> list[sqlite3.Row]:
    return conn.execute(
        """SELECT * FROM slot_jobs WHERE account_id=? ORDER BY id DESC LIMIT ?""",
        (account_id, limit)).fetchall()


def last_export_at_on(conn: sqlite3.Connection, account_id: str) -> int:
    row = one(conn, """SELECT MAX(created_at) AS at FROM slot_jobs
                       WHERE account_id=? AND kind=? AND state='done'""", account_id, EXPORT)
    return int(row["at"] or 0) if row is not None else 0


def recover_on(conn: sqlite3.Connection, at: int | None = None) -> list[str]:
    """给坏掉的槽位号排导出。返回排上的号。见模块文档的限速。"""
    at = clock.now() if at is None else at
    rows = conn.execute(
        """SELECT a.account_id, h.state, h.checked_at FROM accounts a
           JOIN account_health h ON h.account_id = a.account_id
           WHERE a.status='active' AND a.slot_id <> ''
             AND a.slot_state <> 'recovery_migration_required'
             AND h.state IN ('session_dead','anonymous_credential')""").fetchall()
    queued: list[str] = []
    for row in rows:
        latest = conn.execute(
            "SELECT created_at, finished_at, state FROM slot_jobs WHERE account_id=? AND kind=? "
            "ORDER BY created_at DESC, id DESC LIMIT 1",
            (row["account_id"], EXPORT)).fetchone()
        if latest is not None:
            if at - latest["created_at"] < RECOVERY_GAP:
                continue
            # A completed validated export supersedes only an older health
            # observation. Keep the original health evidence unchanged. Use
            # creation, not completion: a failure during export (or in the
            # same second) is new/ambiguous evidence and must remain actionable.
            if (latest["state"] == "done"
                    and latest["finished_at"] >= latest["created_at"]
                    and latest["created_at"] > row["checked_at"]):
                continue
        if enqueue_on(conn, row["account_id"], EXPORT,
                      f"健康 {row['state']}，自动重新导出", at) is not None:
            queued.append(row["account_id"])
    return queued


def quarantine_legacy_exports_on(conn, at):
    """Stop unsupported queued recovery before a new worker acquires it."""
    rows = conn.execute("SELECT j.id,j.account_id FROM slot_jobs j JOIN accounts a "
                        "ON a.account_id=j.account_id WHERE j.kind='export' AND j.state='queued' "
                        "AND a.client_profile_source<>'linux-chrome'").fetchall()
    for row in rows:
        conn.execute("UPDATE slot_jobs SET state='failed',detail='recovery_migration_required',"
                     "finished_at=?,lease_until=0 WHERE id=? AND state='queued'", (at,row['id']))
        conn.execute("UPDATE accounts SET slot_state='recovery_migration_required' WHERE account_id=?", (row['account_id'],))
    return len(rows)


def defer_on(conn, job, at):
    if not current_job_on(conn, job, at):
        return False
    conn.execute("UPDATE slot_jobs SET state='queued',available_at=?,lease_until=0,detail='runtime_busy' WHERE id=?",
                 (at + 15, job["id"]))
    return True
