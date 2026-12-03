"""Idempotent UTC buckets and retention. Run only in Db's background thread."""

import asyncio
import json
import time
from collections import defaultdict
from datetime import datetime

from .. import clock, heartbeat

BOUNDS = (50, 100, 200, 500, 1000, 2000, 5000, 10000, 30000)
RETENTION = {
    "log_spans": 14,
    "log_rollup_1m": 14,
    "log_rollup_1h": 90,
    "audit_events": 365,
}


def aggregate_on(conn, bucket, width):
    if width not in (60, 3600):
        raise ValueError("bucket width")
    table = "log_rollup_1m" if width == 60 else "log_rollup_1h"
    rows = conn.execute(
        "SELECT source,category,error_class,ok,duration_ms,event FROM log_events WHERE at>=? AND at<?",
        (bucket, bucket + width),
    )
    groups = {}
    for r in rows:
        if r["category"] == "send" and r["event"] not in (
            "send.complete",
            "send.fail",
            "send.cancel",
        ):
            continue
        key = tuple(r[:3])
        g = groups.setdefault(key, [0, 0, 0, 0, defaultdict(int)])
        ms = r["duration_ms"]
        g[0] += 1
        g[1] += not r["ok"]
        g[2] += ms
        g[3] = max(g[3], ms)
        g[4][str(next((n for n in BOUNDS if ms <= n), "+inf"))] += 1
    for key, g in groups.items():
        conn.execute(
            f"""INSERT INTO {table} VALUES (?,?,?,?,?,?,?,?,?) ON CONFLICT(bucket,source,category,error_class)
          DO UPDATE SET n=excluded.n,fail_n=excluded.fail_n,total_ms=excluded.total_ms,max_ms=excluded.max_ms,histogram=excluded.histogram""",
            (bucket, *key, *g[:4], json.dumps(g[4])),
        )


def percentile(hist, fraction=0.95):
    total = sum(hist.values())
    count = 0
    if not total:
        return 0
    for edge in [*BOUNDS, "+inf"]:
        count += hist.get(str(edge), 0)
        if count >= total * fraction:
            return edge


def purge_on(conn, at):
    conn.execute(
        "DELETE FROM log_events WHERE at<? AND category NOT IN ('order','security','admin','auth')",
        (at - 14 * 86400,),
    )
    conn.execute("DELETE FROM log_events WHERE at<?", (at - 365 * 86400,))
    for table, days in RETENTION.items():
        if not conn.execute('SELECT 1 FROM sqlite_master WHERE name=?', (table,)).fetchone():
            continue
        col = (
            "bucket"
            if "rollup" in table
            else "created_at"
            if table == "audit_events"
            else "at"
        )
        conn.execute(f"DELETE FROM {table} WHERE {col}<?", (at - days * 86400,))
    conn.execute('DELETE FROM request_log WHERE at<?', (at - 14 * 86400,))
    if conn.execute("SELECT 1 FROM sqlite_master WHERE name='receipts'").fetchone():
        conn.execute('DELETE FROM receipts WHERE at<?', (at - 365*86400,))


async def execute(db, job, owner, at):
    """Scanning/cleanup never runs under a business write transaction."""
    from .storage import export_on, store_for
    writer = store_for(db)
    await db.read(lambda c: export_on(c, writer))
    await asyncio.to_thread(writer.flush)

    def maintenance(c):
        # Aggregates commit with each deduplicated batch, so late arrivals do
        # not need to rescan already-expired detail or catch up missed ticks.
        if job['kind'] == 'log.purge':
            purge_on(c, at)
    await writer.db.run(maintenance)
    await db.run(lambda c: heartbeat.beat_on(c, at, '聚合与保留检查完成', name='logs'))


def schedule_on(conn, at):
    tasks = [
        ("log.rollup", at // 60 * 60 - 60, 60),
        ("log.rollup", at // 3600 * 3600 - 3600, 3600),
    ]
    now = datetime.fromtimestamp(at, clock.BEIJING)
    if now.hour == 3 and now.minute >= 10:
        tasks.append(("log.purge", at // 86400 * 86400, 0))
    for kind, bucket, width in tasks:
        job = f"{kind}:{width}:{bucket}"
        conn.execute(
            """INSERT OR IGNORE INTO jobs(job_id,kind,created_by,created_at,payload_json)
            VALUES (?,?,'system',?,?)""",
            (job, kind, at, json.dumps({"bucket": bucket, "width": width})),
        )


def execute_on(conn, job, owner, at):
    start = time.monotonic()
    payload = json.loads(job["payload_json"])
    if job["kind"] == "log.rollup":
        aggregate_on(conn, payload["bucket"], payload["width"])
    else:
        purge_on(conn, at)
    slow = time.monotonic() - start > 5
    if slow:
        conn.execute(
            "UPDATE jobs SET failed=1,detail=? WHERE job_id=?",
            ("日志任务超过 5 秒", job["job_id"]),
        )
    heartbeat.beat_on(
        conn, at, "日志任务超时" if slow else "聚合与保留检查完成", name="logs"
    )
