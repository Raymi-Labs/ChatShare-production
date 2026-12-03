"""Leased jobs with atomic per-row version checks; never reimplement slot leases."""

from __future__ import annotations

import asyncio
import json
import secrets
import sqlite3

from .. import clock, heartbeat, slots
from ..logging import event, log_safe, write_on
from . import health2, settings

ACTIONS = {
    "pause": "暂停",
    "enable": "启用",
    "probe": "现在探活",
    "export": "导出会话",
    "egress": "换出口",
    "tier": "改档位",
    "purpose": "改用途",
    "maintenance": "标记维护",
    "tag_add": "加标签",
    "tag_remove": "删标签",
}
KINDS = ("fleet.batch", "log.rollup", "log.purge")


def validate(action, value):
    if action not in ACTIONS:
        raise ValueError("不支持的动作")
    if action in ("pause", "enable", "probe", "export") and value:
        raise ValueError("此动作不接受参数")
    if log_safe(value) != value:
        raise ValueError("参数包含敏感值")
    if action == "tier" and value not in ("free", "plus", "pro"):
        raise ValueError("档位无效")
    if action == "purpose" and value not in ("paid", "free", "off"):
        raise ValueError("用途无效")
    if action == "maintenance" and (not str(value).isdigit() or int(value) > 2**53):
        raise ValueError("维护时间无效")
    if action in ("tag_add", "tag_remove") and (
        not value or len(value) > 40 or log_safe(value) != value
    ):
        raise ValueError("标签无效")
    if action == "egress" and (not value or len(value) > 64):
        raise ValueError("出口无效")


def enqueue_on(conn, actor, action, rows, value, at, *, admin_id="", retry_of=""):
    validate(action, value)
    if (
        not rows
        or len(rows) > 5000
        or len({r["account_id"] for r in rows}) != len(rows)
    ):
        raise ValueError("必须选择 1–5000 个不重复账号")
    if any(
        set(r) != {"account_id", "revision"}
        or type(r.get("account_id")) is not str
        or not r["account_id"]
        or len(r["account_id"]) > 64
        or log_safe(r["account_id"]) != r["account_id"]
        or type(r.get("revision")) is not int
        or r["revision"] < 0
        for r in rows
    ):
        raise ValueError("缺少行版本")
    pref = settings.get_on(conn, admin_id)
    if action == "pause" and not pref["allow_batch_pause"]:
        raise ValueError("批量暂停已关闭")
    if (
        pref["batch_cooldown"]
        and conn.execute(
            "SELECT 1 FROM jobs WHERE created_by=? AND kind='fleet.batch' AND created_at>?",
            (actor, at - pref["batch_cooldown"]),
        ).fetchone()
    ):
        raise ValueError("批量动作冷却中")
    job = "job_" + secrets.token_hex(10)
    payload = {"action": action, "value": value, "rows": rows}
    conn.execute(
        """INSERT INTO jobs(job_id,kind,created_by,created_at,total,payload_json,retry_of,detail)
        VALUES (?,'fleet.batch',?,?,?,?,?,?)""",
        (job, actor, at, len(rows), json.dumps(payload), retry_of, ACTIONS[action]),
    )
    conn.executemany(
        "INSERT INTO job_items(job_id,idx,ref) VALUES (?,?,?)",
        [(job, i, r["account_id"]) for i, r in enumerate(rows)],
    )
    settings.audit_on(
        conn, actor, "fleet.batch", job, f"{action} count={len(rows)}", at
    )
    write_on(conn, [event("job", "job.enqueue", source="worker", detail=job, at=at)])
    return job


def claim_on(conn, owner, at):
    marks = ",".join("?" for _ in KINDS)
    row = conn.execute(
        f"""SELECT job_id FROM jobs WHERE kind IN ({marks}) AND attempts<3
       AND (state='queued' OR (state='running' AND lease_until<?)) ORDER BY created_at,job_id LIMIT 1""",
        (*KINDS, at),
    ).fetchone()
    if not row:
        return None
    cur = conn.execute(
        """UPDATE jobs SET state='running',lease_owner=?,lease_until=?,attempts=attempts+1,
       started_at=CASE WHEN started_at=0 THEN ? ELSE started_at END WHERE job_id=?
       AND (state='queued' OR (state='running' AND lease_until<?))""",
        (owner, at + 60, at, row[0], at),
    )
    if cur.rowcount != 1:
        return None
    write_on(conn, [event("job", "job.claim", source="worker", detail=row[0], at=at)])
    return dict(conn.execute("SELECT * FROM jobs WHERE job_id=?", (row[0],)).fetchone())


def renew_on(conn, job, owner, at):
    return (
        conn.execute(
            "UPDATE jobs SET lease_until=? WHERE job_id=? AND state='running' AND lease_owner=? AND lease_until>?",
            (at + 60, job, owner, at),
        ).rowcount
        == 1
    )


def cancel_on(conn, job, actor, at):
    conn.execute(
        "UPDATE jobs SET cancel_requested=1 WHERE job_id=? AND state IN ('queued','running')",
        (job,),
    )
    settings.audit_on(conn, actor, "job.cancel", job, at=at)


def retry_on(conn, job, actor, admin_id, at):
    old = conn.execute(
        "SELECT * FROM jobs WHERE job_id=? AND state IN ('failed','done','cancelled')",
        (job,),
    ).fetchone()
    if not old or old["kind"] != "fleet.batch":
        raise ValueError("仅已完成的批量任务可重试失败项")
    payload = json.loads(old["payload_json"])
    refs = {
        r[0]
        for r in conn.execute(
            "SELECT ref FROM job_items WHERE job_id=? AND state='failed'", (job,)
        )
    }
    # A conflict is not permission to overwrite a newer revision. Keep original expected versions.
    return enqueue_on(
        conn,
        actor,
        payload["action"],
        [r for r in payload["rows"] if r["account_id"] in refs],
        payload["value"],
        at,
        admin_id=admin_id,
        retry_of=job,
    )


def require_classification(account, tier, purpose):
    if tier != account["tier"]:
        raise ValueError("档位变更请通过统一导入向导重新验证")
    if purpose in ("paid", "free") and ((tier == "free") != (purpose == "free")):
        raise ValueError("用途与已验证档位不一致")


def _mutate_on(conn, row, action, value, actor, at):
    acc = row["account_id"]
    if action == "export":
        cols = {r[1] for r in conn.execute("PRAGMA table_info(slot_jobs)")}
        if "lease_until" not in cols:
            raise ValueError("等待 review-fix 槽位租约基础设施合并")
        if not conn.execute(
            "SELECT 1 FROM accounts WHERE account_id=? AND slot_id<>''", (acc,)
        ).fetchone():
            raise ValueError("账号未绑定槽位")
        slots.enqueue_on(conn, acc, slots.EXPORT, "console job", at)
    elif action in ("pause", "enable"):
        conn.execute(
            "UPDATE accounts SET status=?,serving_revision=serving_revision+1 WHERE account_id=?",
            ("paused" if action == "pause" else "active", acc),
        )
    elif action == "egress":
        account = conn.execute("SELECT * FROM accounts WHERE account_id=?", (acc,)).fetchone()
        if account["slot_id"] or account["client_profile"]:
            raise ValueError("换出口请通过统一导入向导重新验证")
        if not conn.execute(
            "SELECT 1 FROM egress WHERE egress_id=? AND state='active'", (value,)
        ).fetchone():
            raise ValueError("出口不存在或未启用")
        conn.execute(
            "UPDATE accounts SET egress_id=?,client_egress_id=?,serving_revision=serving_revision+1 WHERE account_id=?",
            (value, value, acc),
        )
    elif action in ("tier", "purpose"):
        account = conn.execute("SELECT * FROM accounts WHERE account_id=?", (acc,)).fetchone()
        require_classification(account, value if action == "tier" else account["tier"],
                               value if action == "purpose" else account["purpose"])
        conn.execute(
            f"UPDATE accounts SET {action}=?,serving_revision=serving_revision+1 WHERE account_id=?",
            (value, acc),
        )
    elif action == "maintenance":
        conn.execute(
            "UPDATE accounts SET maintenance_until=? WHERE account_id=?",
            (int(value), acc),
        )
    elif action in ("tag_add", "tag_remove"):
        tags = json.loads(
            conn.execute(
                "SELECT tags FROM accounts WHERE account_id=?", (acc,)
            ).fetchone()[0]
        )
        tags = (
            sorted(set(tags + [value]))
            if action == "tag_add"
            else [t for t in tags if t != value]
        )
        conn.execute(
            "UPDATE accounts SET tags=? WHERE account_id=?",
            (json.dumps(tags, ensure_ascii=False), acc),
        )
    settings.audit_on(conn, actor, "fleet." + action, acc, at=at)


def item_on(conn, job, owner, idx, at, *, probe=None):
    current = conn.execute(
        "SELECT * FROM jobs WHERE job_id=? AND state='running' AND lease_owner=? AND lease_until>?",
        (job, owner, at),
    ).fetchone()
    if not current:
        return False
    item = conn.execute(
        "SELECT * FROM job_items WHERE job_id=? AND idx=?", (job, idx)
    ).fetchone()
    if not item or item["state"] in ("done", "failed", "cancelled"):
        return False
    if current["cancel_requested"]:
        conn.execute(
            "UPDATE job_items SET state='cancelled',updated_at=? WHERE job_id=? AND state='pending'",
            (at, job),
        )
        return False
    payload = json.loads(current["payload_json"])
    row = payload["rows"][idx]
    conn.execute("SAVEPOINT item")
    try:
        changed = conn.execute(
            "UPDATE accounts SET revision=revision+1,updated_at=? WHERE account_id=? AND revision=?",
            (at, row["account_id"], row["revision"]),
        )
        if changed.rowcount != 1:
            raise ValueError("revision 冲突：账号已被其他操作修改")
        if payload["action"] == "probe":
            if probe is None:
                raise ValueError("探针未完成")
            health2.record_on(conn, row["account_id"], probe, at)
        _mutate_on(
            conn, row, payload["action"], payload["value"], current["created_by"], at
        )
        state, detail = "done", ""
        conn.execute("RELEASE item")
    except (ValueError, sqlite3.IntegrityError) as exc:
        conn.execute("ROLLBACK TO item")
        conn.execute("RELEASE item")
        state, detail = "failed", log_safe(str(exc))
    conn.execute(
        "UPDATE job_items SET state=?,detail=?,attempts=attempts+1,updated_at=? WHERE job_id=? AND idx=?",
        (state, detail, at, job, idx),
    )
    conn.execute(
        "UPDATE jobs SET done=done+1,failed=failed+?,lease_until=? WHERE job_id=?",
        (int(state == "failed"), at + 60, job),
    )
    return True


def finish_on(conn, job, owner, at):
    row = conn.execute(
        "SELECT * FROM jobs WHERE job_id=? AND lease_owner=? AND state='running' AND lease_until>?",
        (job, owner, at),
    ).fetchone()
    if not row:
        return
    if conn.execute(
        "SELECT 1 FROM job_items WHERE job_id=? AND state IN ('pending','running')",
        (job,),
    ).fetchone():
        if not row["cancel_requested"]:
            return
        conn.execute(
            "UPDATE job_items SET state='cancelled',updated_at=? WHERE job_id=? AND state='pending'",
            (at, job),
        )
    state = (
        "cancelled"
        if row["cancel_requested"]
        else "failed"
        if row["failed"]
        else "done"
    )
    conn.execute(
        "UPDATE jobs SET state=?,finished_at=?,lease_until=0 WHERE job_id=?",
        (state, at, job),
    )
    if state == "failed":
        health2.todo_on(
            conn, "job:" + job + ":failed", "job", job, "任务存在失败项", 0, 2, at
        )
    write_on(
        conn,
        [
            event(
                "job",
                "job.fail"
                if state == "failed"
                else "job.cancel"
                if state == "cancelled"
                else "job.done",
                source="worker",
                ok=int(state == "done"),
                detail=job,
                at=at,
            )
        ],
    )


async def once(db, owner):
    now = clock.now()

    # Exhausted crashed jobs become visible failures, never permanently running.
    def recover(c):
        marks = ",".join("?" for _ in KINDS)
        rows = c.execute(
            f"SELECT job_id FROM jobs WHERE kind IN ({marks}) AND state='running' AND lease_until<? AND attempts>=3",
            (*KINDS, now),
        ).fetchall()
        for r in rows:
            c.execute(
                "UPDATE jobs SET state='failed',finished_at=?,detail='租约重试耗尽' WHERE job_id=?",
                (now, r[0]),
            )
            health2.todo_on(
                c, "job:" + r[0] + ":failed", "job", r[0], "租约重试耗尽", 0, 2, now
            )
        heartbeat.beat_on(c, now, name="jobs")
        return claim_on(c, owner, now)

    job = await db.run(recover)
    if not job:
        return False
    if job["kind"] in ("log.rollup", "log.purge"):
        from ..observability.rollup import execute

        await execute(db, job, owner, clock.now())
    elif job["kind"] == "fleet.batch":
        payload = json.loads(job["payload_json"])
        for i, row in enumerate(payload["rows"]):
            current = await db.read(
                lambda c: c.execute(
                    "SELECT cancel_requested FROM jobs WHERE job_id=?", (job["job_id"],)
                ).fetchone()[0]
            )
            probe = None
            if payload["action"] == "probe" and not current:
                from .. import mirror

                # Existing probe transport only; renew around bounded 40s call.
                await db.run(lambda c: renew_on(c, job["job_id"], owner, clock.now()))
                probe = await mirror.probe(row["account_id"]) or {
                    "page": 0,
                    "api": 0,
                    "error": "unreachable",
                }
            await db.run(
                lambda c: item_on(c, job["job_id"], owner, i, clock.now(), probe=probe)
            )
    await db.run(lambda c: finish_on(c, job["job_id"], owner, clock.now()))
    return True


async def loop(db):
    owner = secrets.token_hex(16)
    while True:
        try:
            if not await once(db, owner):
                await asyncio.sleep(1)
        except asyncio.CancelledError:
            raise
        except Exception:
            # Never stringify exception payloads: they may include credentials.
            await asyncio.sleep(1)
