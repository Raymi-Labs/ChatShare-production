"""Fixed-query-count read models. Never select credential values for rendering."""

from __future__ import annotations

import json

from .. import allocate
from .health2 import ADVICE, BUSY, FAULT

TECHNICAL_SQL = """CASE WHEN a.status<>'active' THEN a.status
 WHEN a.purpose='off' THEN 'off' WHEN COALESCE(c.has_credential,0)=0 THEN 'no_credential'
 ELSE COALESCE(h.state,'unchecked') END"""
BUSINESS_SQL = (
    """CASE WHEN {{state}}='ok' THEN 'healthy' WHEN {{state}} IN ({}) THEN 'fault'
    WHEN {{state}} IN ({}) THEN 'busy' ELSE 'unknown' END""".format(
        ",".join(repr(s) for s in sorted(FAULT)),
        ",".join(repr(s) for s in sorted(BUSY)),
    )
).format(state=TECHNICAL_SQL)
BASE = f"""WITH bound AS (
 SELECT account_id,COUNT(*) occupants,MIN(NULLIF(vehicle,0)) cap FROM seat_bindings
 WHERE state IN ('active','retained') GROUP BY account_id
), held AS (
 SELECT hold_account_id account_id,COUNT(*) holds,MIN(NULLIF(seats,0)) cap FROM orders
 WHERE status='pending' AND hold_seat<>'' GROUP BY hold_account_id
), creds AS (
 SELECT c.account_id,c.version cred_version,c.created_at cred_at,
 CASE WHEN c.session_token<>'' OR c.jar NOT IN ('','{{}}') THEN 1 ELSE 0 END has_credential
 FROM account_credentials c JOIN (SELECT account_id,MAX(version) version
 FROM account_credentials GROUP BY account_id) latest USING(account_id,version)
), fleet AS (
 SELECT a.account_id,a.tier,a.purpose,a.status,a.egress_id,a.exclusive_user,a.note,a.revision,
 a.maintenance_until,a.tags,a.updated_at,a.slot_id,a.slot_state,a.serving_revision,
 a.upstream_email,a.upstream_plan,a.upstream_expires_at,a.slot_webchat_id,
 a.client_profile_at,CASE WHEN a.client_profile<>'' THEN 1 ELSE 0 END has_profile,
 e.label egress_label,e.exit_ip,e.timezone,e.state egress_state,
 COALESCE(b.occupants,0) occupants,COALESCE(o.holds,0) holds,
 CASE WHEN a.exclusive_user IS NOT NULL THEN 1
      ELSE MIN(COALESCE(b.cap,{allocate.MAX_SEATS}),COALESCE(o.cap,{allocate.MAX_SEATS})) END seat_cap,
 COALESCE(c.cred_version,0) cred_version,COALESCE(c.cred_at,0) cred_at,
 COALESCE(c.has_credential,0) has_credential,
 s.name vm_name,s.status vm_status,s.exit_ip slot_exit_ip,s.proxy_timezone slot_timezone,
 s.chrome_ready,s.schedulable,s.schedule_disabled_reason,s.max_concurrency,s.inflight,s.last_error slot_error,
 s.last_synced_at slot_synced_at,s.sync_interval slot_sync_interval,
 (SELECT COUNT(*) FROM accounts mapped WHERE mapped.slot_id=a.slot_id AND a.slot_id<>'') slot_accounts,
 {TECHNICAL_SQL} health_state,{BUSINESS_SQL} business_state,
 COALESCE(h.checked_at,0) checked_at,COALESCE(h.next_due_at,0) next_due_at,
 COALESCE(h.candy_state,'') candy_state,COALESCE(h.candy_at,0) candy_at,
 COALESCE(h.consecutive_bad,0) consecutive_bad,COALESCE(h.bad_since,0) bad_since,
 CASE WHEN {BUSINESS_SQL} IN ('fault','busy') THEN COALESCE(b.occupants,0) ELSE 0 END impact
 FROM accounts a LEFT JOIN bound b USING(account_id) LEFT JOIN held o USING(account_id)
 LEFT JOIN creds c USING(account_id) LEFT JOIN account_health h USING(account_id)
 LEFT JOIN egress e ON e.egress_id=a.egress_id
 LEFT JOIN slot_snapshots s ON s.slot_id=a.slot_id
) """
FILTERS = {
    "tier",
    "purpose",
    "status",
    "egress_id",
    "slot_state",
    "business_state",
    "tag",
    "profile",
    "credential",
    "q",
    "view",
    "sort",
    "page",
    "page_size",
    "open",
    "layout",
}
SORTS = {
    "impact": "impact DESC, CASE status WHEN 'active' THEN 1 ELSE 0 END,checked_at,account_id",
    "account": "account_id",
    "checked": "checked_at,account_id",
    "capacity": "seat_cap-occupants-holds DESC,account_id",
    "tier": "tier,account_id",
    "status": "status,account_id",
}


def where(query):
    clauses, args = [], []
    for key in (
        "tier",
        "purpose",
        "status",
        "egress_id",
        "slot_state",
        "business_state",
    ):
        if query.get(key):
            clauses.append(f"{key}=?")
            args.append(query[key])
    if query.get("tag"):
        clauses.append("EXISTS(SELECT 1 FROM json_each(fleet.tags) WHERE value=?)")
        args.append(query["tag"])
    for key, col in (("profile", "has_profile"), ("credential", "has_credential")):
        if query.get(key) in ("yes", "no"):
            clauses.append(f"{col}" + (">0" if query[key] == "yes" else "=0"))
    if query.get("q"):
        clauses.append("(instr(account_id,?)>0 OR instr(note,?)>0)")
        args.extend([query["q"][:120]] * 2)
    view = query.get("view", "")
    if view == "attention":
        clauses.append(
            "(business_state IN ('fault','busy') OR has_credential=0 OR has_profile=0)"
        )
    if view == "active":
        clauses.append("status='active' AND purpose<>'off'")
    if view == "incomplete":
        clauses.append("(has_credential=0 OR has_profile=0 OR egress_id IS NULL)")
    return (" WHERE " + " AND ".join(clauses) if clauses else ""), args


def display_state(row, at):
    if (not row['checked_at'] or row['next_due_at'] < at or not row['slot_id']
            or not row['slot_synced_at'] or not 0 <= at-row['slot_synced_at'] < 900
            or row['slot_error'] or row['vm_status'] != 'running'
            or not row['schedulable'] or not row['chrome_ready']
            or row['slot_state'] != 'ready'):
        return 'unknown'
    return row['business_state']


def fleet_on(conn, query, at, *, all_ids=False, unpaginated=False):
    condition, args = where(query)
    if all_ids:
        return [
            dict(r)
            for r in conn.execute(
                BASE
                + "SELECT account_id,revision FROM fleet"
                + condition
                + " ORDER BY account_id",
                args,
            )
        ]
    page = max(1, min(int(query.get("page", 1)), 10000))
    size = max(1, min(int(query.get("page_size", 50)), 100))
    total = conn.execute(
        BASE + "SELECT COUNT(*) FROM fleet" + condition, args
    ).fetchone()[0]
    rows = [
        dict(r)
        for r in conn.execute(
            BASE
            + "SELECT * FROM fleet"
            + condition
            + " ORDER BY "
            + SORTS.get(query.get("sort"), SORTS["impact"])
            + ("" if unpaginated else " LIMIT ? OFFSET ?"),
            args if unpaginated else (*args, size, (page - 1) * size),
        )
    ]
    for r in rows:
        r['slot_stale'] = not r['slot_synced_at'] or at-r['slot_synced_at'] >= 3*(r['slot_sync_interval'] or 300)
        r["display_state"] = display_state(r, at)
        r["tags"] = json.loads(r["tags"])
        r["stale"] = not r["checked_at"] or r["next_due_at"] < at
        r["advice"] = ADVICE.get(
            r["health_state"], "还没检查过" if not r["checked_at"] else "查看详情"
        )
    return {"rows": rows, "total": total, "page": page, "size": size}


def overview_on(conn, at, *, all_todos=False):
    totals = dict(
        conn.execute(
            BASE
            + """SELECT SUM(impact) impact,
      SUM(CASE WHEN status='active' AND purpose<>'off' THEN 1 ELSE 0 END) active,
      SUM(CASE WHEN status='active' AND purpose<>'off' AND health_state='ok' THEN 1 ELSE 0 END) healthy,
      SUM(occupants) sold,SUM(CASE WHEN status='active' AND purpose='paid' AND has_credential>0 THEN seat_cap ELSE 0 END) cap,
      SUM(holds) holds FROM fleet"""
        ).fetchone()
    )
    totals = {k: v or 0 for k, v in totals.items()}
    totals["tiers"] = [
        dict(r)
        for r in conn.execute(
            BASE
            + """SELECT tier,SUM(occupants) sold,SUM(holds) holds,
       SUM(CASE WHEN status='active' AND purpose='paid' AND has_credential>0 THEN seat_cap ELSE 0 END) cap
       FROM fleet GROUP BY tier"""
        )
    ]
    totals["todos"] = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM ops_queue WHERE state='open' ORDER BY priority DESC,first_seen_at LIMIT ?",
            (5000 if all_todos else 20,),
        )
    ]
    totals["trend"] = health_trend_on(conn, at)
    return totals


def health_trend_on(conn, at):
    """Past observations of the current active fleet; missing history stays unknown."""
    end = at // 900 * 900
    start = end - 95 * 900
    population = {
        r["account_id"]
        for r in conn.execute(
            BASE
            + "SELECT account_id FROM fleet WHERE status='active' AND purpose<>'off' AND has_credential=1"
        )
    }
    observations = conn.execute(
        """SELECT account_id,state,created_at FROM account_health_events
        WHERE created_at BETWEEN ? AND ? OR id IN (
          SELECT MAX(id) FROM account_health_events WHERE created_at<? GROUP BY account_id
        ) ORDER BY created_at,id""",
        (start, end, start),
    ).fetchall()
    states, points, index = {}, [], 0
    for bucket in range(start, end + 1, 900):
        while index < len(observations) and observations[index]["created_at"] <= bucket:
            row = observations[index]
            if row["account_id"] in population:
                states[row["account_id"]] = row["state"]
            index += 1
        known = len(states)
        points.append(
            {
                "at": bucket,
                "healthy": sum(v == "ok" for v in states.values()),
                "known": known,
                "active": len(population),
            }
        )
    return points


def automation_on(conn, at):
    beats = {r["name"]: dict(r) for r in conn.execute("SELECT * FROM heartbeat")}
    counts = dict(
        conn.execute(
            """SELECT SUM(state='queued') queued,SUM(state='failed') failed,
        SUM(state='running' AND lease_until<?) stale FROM jobs""",
            (at,),
        ).fetchone()
    )
    counts["beats"] = [
        {"name": name, "age": at - beats[name]["at"] if name in beats else None}
        for name in ("sweep", "health", "candy", "jobs", "logs")
    ]
    return counts


def account_on(conn, account_id, at):
    row = conn.execute(
        BASE + "SELECT * FROM fleet WHERE account_id=?", (account_id,)
    ).fetchone()
    if not row:
        raise KeyError(account_id)
    data = dict(row)
    data["display_state"] = display_state(data, at)
    from .. import slot_observability
    data['slot_snapshot'] = (slot_observability.get_on(conn,data['slot_id'],at)
        if data['vm_status'] is not None else None)
    data["health"] = dict(
        conn.execute(
            "SELECT * FROM account_health WHERE account_id=?", (account_id,)
        ).fetchone()
        or {}
    )
    data["timeline"] = [
        dict(r)
        for r in conn.execute(
            """SELECT created_at at,'health' kind,state detail,'' trace_id
      FROM account_health_events WHERE account_id=? UNION ALL
      SELECT created_at,'audit',action||' '||detail,'' FROM audit_events WHERE target=? UNION ALL
      SELECT created_at,'credential','凭据版本 '||version,'' FROM account_credentials WHERE account_id=? UNION ALL
      SELECT updated_at,'job',state||' '||detail,'' FROM job_items WHERE ref=?
      ORDER BY at DESC LIMIT 50""",
            (account_id,) * 4,
        )
    ]
    from ..observability.storage import query_connection
    telemetry = query_connection(conn)
    data['timeline'].extend(dict(r) for r in telemetry.execute(
        "SELECT at,category kind,event||' '||error_class detail,trace_id FROM log_events WHERE account_id=? ORDER BY at DESC LIMIT 50", (account_id,)))
    data['timeline'] = sorted(data['timeline'], key=lambda r: r['at'], reverse=True)[:50]
    return data


def search_on(conn, q):
    from ..observability.storage import query_connection
    telemetry = query_connection(conn)
    q = q[:120]
    sources = {
        "账号": (
            "SELECT account_id id,note label FROM accounts WHERE instr(account_id,?) OR instr(note,?)",
            2,
        ),
        "用户": ("SELECT user_id id,email label FROM users WHERE instr(email,?)", 1),
        "订单": (
            "SELECT order_id id,status label FROM orders WHERE instr(order_id,?)",
            1,
        ),
        "会话": (
            "SELECT conv_id id,account_id label FROM conversations WHERE conv_id=?",
            1,
        ),
        "trace": (
            "SELECT DISTINCT trace_id id,error_class label FROM log_events WHERE trace_id=? OR request_id=?",
            2,
        ),
    }
    return (
        {
            name: [dict(r) for r in (telemetry if name == 'trace' else conn).execute(sql + " LIMIT 10", (q,) * n)]
            for name, (sql, n) in sources.items()
        }
        if q
        else {}
    )


def trade_on(conn, query):
    tab = query.get("tab", "orders")
    q = query.get("q", "")[:120]
    if tab == "users":
        return [
            dict(r)
            for r in conn.execute(
                "SELECT user_id,email,status,created_at FROM users WHERE instr(email,?) ORDER BY created_at DESC LIMIT 100",
                (q,),
            )
        ]
    if tab == "entitlements":
        return [
            dict(r)
            for r in conn.execute(
                BASE
                + """SELECT e.entitlement_id,e.user_id,u.email,e.tier,e.state,e.ends_at,
           b.account_id,b.seat,f.seat_cap-f.occupants-f.holds remaining,
           COALESCE(f.business_state,'unknown') business_state
           FROM entitlements e JOIN users u USING(user_id)
           LEFT JOIN seat_bindings b ON b.entitlement_id=e.entitlement_id AND b.state IN ('active','retained')
           LEFT JOIN fleet f ON f.account_id=b.account_id
           WHERE instr(u.email,?) ORDER BY """
                + (
                    "b.account_id,u.email"
                    if query.get("view") == "lanes"
                    else "u.email,e.ends_at"
                )
                + " LIMIT 100",
                (q,),
            )
        ]
    clauses = ["(instr(o.order_id,?) OR instr(u.email,?))"]
    args = [q, q]
    for key in ("status", "tier", "provider"):
        if query.get(key):
            clauses.append("o." + key + "=?")
            args.append(query[key])
    for key, operator in (("since", ">="), ("until", "<=")):
        if query.get(key):
            clauses.append("o.created_at" + operator + "?")
            args.append(int(query[key]))
    if query.get("unhealthy") == "yes":
        clauses.append("f.business_state IN ('fault','busy')")
    return [
        dict(r)
        for r in conn.execute(
            BASE
            + """SELECT o.order_id,o.user_id,u.email,
        o.offer_id,o.amount_minor,o.status,o.provider,o.provider_txn,
        COALESCE(b.account_id,NULLIF(o.hold_account_id,'')) account_id,b.seat,
        o.created_at,o.paid_at,COALESCE(f.business_state,'unknown') business_state
        FROM orders o JOIN users u USING(user_id)
        LEFT JOIN seat_bindings b ON b.entitlement_id=o.entitlement_id
          AND b.state IN ('active','retained')
        LEFT JOIN fleet f ON f.account_id=COALESCE(b.account_id,NULLIF(o.hold_account_id,''))
        WHERE """
            + " AND ".join(clauses)
            + " ORDER BY o.created_at DESC LIMIT 100",
            args,
        )
    ]


def fleet_console_on(conn, query, at):
    """All eight metrics and both views share one SQLite read snapshot."""
    from .. import slot_mapping, slot_observability
    own_transaction = not conn.in_transaction
    if own_transaction:
        conn.execute("BEGIN")
    try:
        slots = slot_observability.list_on(conn, {}, at)
        population = fleet_on(conn, {"status": "active"}, at, unpaginated=True)
        accounts = fleet_on(conn, {**query, "status": query.get("status") or "active"}, at, unpaginated=True)
        sessions = [dict(r) for r in conn.execute(
            "SELECT account_id,slot_id,state,expires_at FROM chrome_imports WHERE chrome_session<>'' "
            "AND expires_at>? AND state NOT IN ('committed','cancelled','expired')", (at,))]
        for row in accounts["rows"]:
            row["chrome_state"] = next((s["state"] for s in sessions if s["account_id"] == row["account_id"]), "未打开")
            row["display_state"] = display_state(row, at)
        active = population["rows"]
        paid = [r for r in active if r['tier'] in ('plus','pro') and r['purpose'] == 'paid']
        fresh = [s for s in slots if not s['stale'] and not s['last_error']]
        healthy = sum(r['business_state'] == 'healthy' and not r['stale'] for r in active)
        metrics = [
            ('VM 运行数', str(sum(s['status'] == 'running' for s in fresh)) if fresh else '—', '仅计新鲜快照'),
            ('可调度槽位数', str(sum(s['schedulable'] and s['status'] == 'running' for s in fresh)) if fresh else '—', '仅计新鲜快照'),
            ('账号健康', f'{healthy} / {len(active)}' if active else '—', '全部 active 账号，过期检查不计健康'),
            ('付费席位', f"{sum(r['occupants'] for r in paid)} / {sum(r['seat_cap'] for r in paid)}" if paid else '—', '已占 / 物理容量；不代表可售库存'),
            ('Free 载客数', str(sum(r['occupants'] for r in active if r['tier'] == 'free')) if active else '—', 'active / retained 席位'),
            ('stale 快照数', str(sum(s['stale'] for s in slots)) if slots else '—', '未同步或超过 15 分钟'),
            ('待处理任务数', str(conn.execute("SELECT (SELECT COUNT(*) FROM jobs WHERE state IN ('queued','running')) + "
                "(SELECT COUNT(*) FROM slot_jobs WHERE kind='export' AND state IN ('queued','running'))").fetchone()[0]), '不重复计入同步任务'),
            ('Chrome 会话数', str(len(sessions)), '未到期会话，关闭标签仍保留'),
        ]
        return {'fleet': accounts, 'slots': slots, 'metrics': metrics, 'mapping': slot_mapping.latest_on(conn), 'snapshot_at': at}
    finally:
        if own_transaction:
            conn.execute("ROLLBACK")
