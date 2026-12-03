"""Indexed forward-only event reads, filter-preserving tail and streaming CSV."""

import csv
import io
import json

from ..observability.rollup import percentile

WINDOWS = {"15m": 900, "1h": 3600, "24h": 86400, "7d": 604800}
FILTER_KEYS = {
    "window",
    "since",
    "until",
    "source",
    "category",
    "error_class",
    "ok",
    "email",
    "ip",
    "account_id",
    "seat",
    "slot_id",
    "trace_id",
    "request_id",
    "path",
    "status",
    "upstream_status",
    "slow",
    "before",
    "after",
    "view",
    "tab",
}


def where(q, at):
    clauses = ["at>=?"]
    args = [
        int(
            q.get("since")
            or at
            - WINDOWS.get(q.get("window"), 3600 if q.get("view") == "slow" else 900)
        )
    ]
    if q.get("until"):
        clauses.append("at<=?")
        args.append(int(q["until"]))
    for key in (
        "source",
        "category",
        "error_class",
        "ok",
        "email",
        "ip",
        "account_id",
        "seat",
        "slot_id",
        "trace_id",
        "request_id",
        "status",
        "upstream_status",
    ):
        if q.get(key, "") != "":
            clauses.append(key + "=?")
            args.append(q[key])
    if q.get("path"):
        clauses.append("instr(path,?)>0")
        args.append(q["path"][:240])
    if q.get("slow"):
        clauses.append("duration_ms>=?")
        args.append(max(0, int(q["slow"])))
    if q.get("before"):
        clauses.append("id<?")
        args.append(int(q["before"]))
    if q.get("after"):
        clauses.append("id>?")
        args.append(int(q["after"]))
    if q.get("view", "errors") == "errors" and q.get("ok", "") == "":
        clauses.append("ok=0")
    if q.get("view") == "slow" and not q.get("slow"):
        clauses.append("duration_ms>=2000")
    if q.get("view") == "send":
        clauses.append("category IN ('send','upstream')")
    return " WHERE " + " AND ".join(clauses), args


def events_on(conn, q, at, limit=100, ascending=False):
    from ..observability.storage import query_connection
    conn = query_connection(conn)
    condition, args = where(q, at)
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM log_events"
            + condition
            + (" ORDER BY id" if ascending else " ORDER BY id DESC")
            + " LIMIT ?",
            (*args, min(limit, 200)),
        )
    ]


def trace_on(conn, trace):
    from ..observability.storage import query_connection
    conn = query_connection(conn)
    return {
        "events": [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM log_events WHERE trace_id=? ORDER BY seq,id", (trace,)
            )
        ],
        "spans": [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM log_spans WHERE trace_id=? ORDER BY seq,id", (trace,)
            )
        ],
    }


def audits_on(conn, q, at):
    clauses = ["created_at>=?"]
    args = [int(q.get("since") or at - 365 * 86400)]
    for key in ("actor", "action", "target"):
        if q.get(key):
            clauses.append(key + "=?")
            args.append(str(q[key])[:120])
    for key, column, op in (("before", "id", "<"), ("until", "created_at", "<=")):
        if q.get(key):
            clauses.append(column + op + "?")
            args.append(int(q[key]))
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM audit_events WHERE "
            + " AND ".join(clauses)
            + " ORDER BY id DESC LIMIT 100",
            args,
        )
    ]


def chart_on(conn, at, window):
    from ..observability.storage import query_connection
    conn = query_connection(conn)
    table = "log_rollup_1h" if window == "7d" else "log_rollup_1m"
    since = at - (7 * 86400 if window == "7d" else 86400)
    buckets = {}
    for r in conn.execute(
        f"SELECT * FROM {table} WHERE bucket>=? ORDER BY bucket", (since,)
    ):
        d = buckets.setdefault(
            r["bucket"],
            {
                "bucket": r["bucket"],
                "errors": 0,
                "n": 0,
                "send_n": 0,
                "send_ok": 0,
                "hist": {},
            },
        )
        d["errors"] += r["fail_n"]
        d["n"] += r["n"]
        if r["category"] == "send":
            d["send_n"] += r["n"]
            d["send_ok"] += r["n"] - r["fail_n"]
        for k, v in json.loads(r["histogram"]).items():
            d["hist"][k] = d["hist"].get(k, 0) + v
    for d in buckets.values():
        d["p95"] = percentile(d.pop("hist"))
        d["send_rate"] = d["send_ok"] / d["send_n"] if d["send_n"] else None
    rows = list(buckets.values())
    max_errors = max((r["errors"] for r in rows), default=1) or 1
    max_p95 = (
        max((30000 if r["p95"] == "+inf" else r["p95"] for r in rows), default=1) or 1
    )
    for r in rows:
        r["errors_height"] = r["errors"] / max_errors * 95
        r["p95_height"] = (30000 if r["p95"] == "+inf" else r["p95"]) / max_p95 * 95
        r["send_rate_height"] = (r["send_rate"] or 0) * 95
    return rows


def csv_line(values):
    # Formula injection is possible in labels and email addresses too.
    clean = [
        "'" + str(v)
        if str(v).lstrip().startswith(("=", "+", "-", "@", "\t", "\r"))
        else str(v)
        for v in values
    ]
    buffer = io.StringIO()
    csv.writer(buffer).writerow(clean)
    return buffer.getvalue()
