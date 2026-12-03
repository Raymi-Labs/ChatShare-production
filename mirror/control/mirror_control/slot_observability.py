"""Allowlisted VM metadata. Panel credentials and account identities stay upstream."""

from __future__ import annotations

import ipaddress
import json
import re
import secrets
from zoneinfo import ZoneInfo

from . import audit, clock

INTERVAL = 300
# How long between automatic cookie keepalive captures.  Set conservatively so
# cf_clearance is refreshed well before it ages out naturally (~7 days), while
# keeping the Chrome slot occupied for only ~5 seconds every few hours.
KEEPALIVE_INTERVAL = 6 * 3600  # 6 hours in seconds
KINDS = (
    "slot.manage",
    "slot.sync",
    "slot.probe",
    "chrome.st",
    "chrome.staged",
    "chrome.open",
    "chrome.capture",
    "chrome.validate",
    "chrome.close",
    "chrome.keepalive",
)


def label(value, limit=100):
    text = str(value or "")
    return (
        text[:limit]
        if re.fullmatch(r"[\w .:/()+-]*", text) and "@" not in text
        else "[redacted]"
    )


def identifier(value):
    value = str(value or "")
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", value):
        raise ValueError("invalid_id")
    return value


def zone(value):
    if not value:
        return ""
    ZoneInfo(str(value))
    return str(value)


def normalize(vm, *, proxy=None, members=None):
    """Consume panel metadata, never persist whole panel objects or raw errors."""
    proxy = proxy or {}
    policy = vm.get("policy") or {}
    slot = identifier(vm["id"])
    pool = []
    for member in members or []:
        pool.append(
            {
                "id": identifier(member["id"]),
                "concurrency": max(0, int(member.get("concurrency", 0))),
                "weight": max(0, float(member.get("weight", 1))),
            }
        )
    status = vm.get("status", "unknown")
    reason = str(vm.get("schedule_disabled_reason") or "")
    # Reasons are error codes, never arbitrary panel exceptions (which may
    # contain authenticated proxy URLs or upstream account details).
    reason = (
        reason
        if reason
        in (
            "paused",
            "stopped",
            "disabled",
            "unhealthy",
            "capacity",
            "maintenance",
            "not_running",
            "no_proxy",
        )
        else ("panel_disabled" if reason else "")
    )
    ip = proxy.get("exit_ip") or vm.get("exit_ip") or ""
    return dict(
        slot_id=slot,
        vm_id=slot,
        name=label(vm.get("name") or slot),
        status=status
        if status in ("running", "paused", "stopped", "error")
        else "unknown",
        schedulable=int(vm.get("schedulable") is True),
        schedule_disabled_reason=reason,
        region=label(vm.get("region")),
        timezone=zone(vm.get("timezone")),
        timezone_source=label(vm.get("timezone_source")),
        locale=label(vm.get("locale")),
        platform=label(vm.get("platform")),
        family=label(vm.get("family")),
        runtime_type=label(vm.get("runtime_type")),
        proxy_id=label(proxy.get("id")),
        proxy_host=label(proxy.get("host")),
        proxy_port=int(proxy.get("port") or 0),
        proxy_scheme=proxy.get("scheme")
        if proxy.get("scheme") in ("http", "https", "socks5", "socks5h")
        else "",
        exit_ip=str(ipaddress.ip_address(ip)) if ip else "",
        proxy_timezone=zone(proxy.get("timezone")),
        pool_members=json.dumps(pool),
        max_concurrency=max(0, int(policy.get("maxConcurrency", 0))),
        weight=max(0, float(policy.get("weight", 1))),
        inflight=max(0, int(vm.get("inflight", 0))),
    )


def mapped_on(conn, slot):
    return [
        dict(r)
        for r in conn.execute(
            "SELECT account_id,tier,slot_webchat_id FROM accounts WHERE slot_id=? ORDER BY account_id",
            (slot,),
        )
    ]


def guard_on(conn, job=None, slot=None, generation=None):
    if job is not None and not current_on(conn, job, clock.now()):
        raise ValueError("job_expired")
    if generation is not None and slot is not None:
        row = conn.execute("SELECT observation_generation FROM slot_snapshots WHERE slot_id=?", (slot,)).fetchone()
        if row and row[0] > generation:
            raise ValueError("observation_superseded")


def begin_on(conn, slot, job=None):
    guard_on(conn, job)
    # Imported snapshots may have a generation but no local sequence yet.
    conn.execute("""INSERT INTO slot_observation_sequence(id,generation)
        VALUES (1,(SELECT COALESCE(MAX(observation_generation),0)+1 FROM slot_snapshots))
        ON CONFLICT(id) DO UPDATE SET generation=MAX(
            slot_observation_sequence.generation, excluded.generation-1)+1""")
    generation = conn.execute("SELECT generation FROM slot_observation_sequence WHERE id=1").fetchone()[0]
    if slot != "all":
        conn.execute("INSERT OR IGNORE INTO slot_snapshots(slot_id,vm_id,sync_interval) VALUES (?,?,300)", (slot, slot))
    conn.execute("UPDATE slot_snapshots SET observation_generation=?" +
                 (" WHERE slot_id=?" if slot != "all" else ""),
                 (generation, slot) if slot != "all" else (generation,))
    return generation


def save_on(conn, data, at, *, egress_id="", tiers=(), chrome_ready=False,
            egress_drift=False, job=None, generation=None):
    guard_on(conn, job, data["slot_id"], generation)
    members = json.loads(data['pool_members'])
    known = {m['id'] for m in members}
    for row in conn.execute('SELECT profile_id FROM public_chrome_profiles WHERE slot_id=? ORDER BY profile_id', (data['slot_id'],)):
        if row[0] not in known:
            members.append({'id': row[0], 'concurrency': 1, 'weight': 1})
    data = {**data, 'pool_members': json.dumps(sorted(members, key=lambda m: m['id']))}
    policy=conn.execute('SELECT name,tiers,state FROM public_slots WHERE slot_id=?',(data['slot_id'],)).fetchone()
    if policy:
        data={**data,'name':policy['name'],'schedulable':int(bool(data['schedulable']) and policy['state']=='ready')}
        tiers=json.loads(policy['tiers'])
    data = dict(
        data,
        mapped_accounts=json.dumps(mapped_on(conn, data["slot_id"])),
        egress_id=egress_id,
        tiers=json.dumps(list(tiers)),
        chrome_ready=int(chrome_ready),
        sync_interval=INTERVAL,
        last_synced_at=at,
        last_attempt_at=at,
        last_error="egress_drift" if egress_drift else "",
    )
    if generation is not None:
        data["observation_generation"] = generation
    old = conn.execute(
        "SELECT * FROM slot_snapshots WHERE slot_id=?", (data["slot_id"],)
    ).fetchone()
    # Operational changes invalidate pending previews; a routine successful sync does not.
    relevant = (
        "exit_ip",
        "proxy_timezone",
        "timezone",
        "proxy_id",
        "proxy_host", "proxy_port", "proxy_scheme", "tiers", "pool_members",
        "egress_id",
        "schedulable",
        "status",
        "chrome_ready",
    )
    data["revision"] = (
        (old["revision"] + int(any(old[k] != data[k] for k in relevant))) if old else 1
    )
    keys = list(data)
    conn.execute(
        f"INSERT INTO slot_snapshots({','.join(keys)}) VALUES ({','.join('?' for _ in keys)}) "
        + "ON CONFLICT(slot_id) DO UPDATE SET "
        + ",".join(f"{k}=excluded.{k}" for k in keys if k != "slot_id"),
        tuple(data.values()),
    )


def fail_on(conn, slot, code, at, *, job=None, generation=None):
    guard_on(conn, job, slot, generation)
    # Callers pass only controlled error codes, not str(exception).
    if not re.fullmatch(r"[a-z_]+(?:_[0-9]{3})?", code):
        code = "sync_failed"
    slot = identifier(slot)
    conn.execute(
        "INSERT OR IGNORE INTO slot_snapshots(slot_id,vm_id,sync_interval) VALUES (?,?,300)", (slot, slot)
    )
    conn.execute(
        "UPDATE slot_snapshots SET last_error=?,last_attempt_at=? WHERE slot_id=?",
        (code, at, slot),
    )


def present(row, at):
    data = dict(row)
    for key in ("pool_members", "mapped_accounts", "tiers"):
        data[key] = json.loads(data[key])
    data["drift"] = bool(data.get("last_error") == "egress_drift" or data.get("egress_ip") and data.get("exit_ip") and data["egress_ip"] != data["exit_ip"]
                        or data.get("egress_timezone") and data.get("proxy_timezone") and data["egress_timezone"] != data["proxy_timezone"])
    data["stale"] = (
        not data["last_synced_at"]
        or at - data["last_synced_at"] >= 3 * data["sync_interval"]
    )
    data["available_capacity"] = max(0, data["max_concurrency"] - data["inflight"])
    reasons = []
    if data["stale"]:
        reasons.append("快照已过期，请刷新同步")
    if data["last_error"]:
        reasons.append(data["last_error"])
    if data["status"] != "running":
        reasons.append("VM 未运行")
    if not data["schedulable"]:
        reasons.append(data["schedule_disabled_reason"] or "调度已暂停")
    if not data["exit_ip"] or not data["proxy_timezone"]:
        reasons.append("出口 IP / 时区未探测")
    if not data["egress_id"]:
        reasons.append("未配置现有槽位中继")
    if data.get("egress_state") != "active":
        reasons.append("出口已暂停或停用")
    elif not data.get("egress_scheme_ok"):
        reasons.append("出口协议必须为 socks5h")
    elif data.get("egress_ip") != data["exit_ip"]:
        reasons.append("出口 IP 漂移")
    elif data.get("egress_timezone") != data["proxy_timezone"]:
        reasons.append("出口时区漂移")
    if not data["chrome_ready"]:
        reasons.append("Linux Chrome runtime 未就绪")
    if not data["available_capacity"]:
        reasons.append("并发容量已满")
    data["blocked_reason"] = "；".join(reasons)
    data["available"] = not reasons
    return data


SELECT = """SELECT s.*, e.state AS egress_state, e.url LIKE 'socks5h://%' AS egress_scheme_ok,
 e.exit_ip AS egress_ip,e.timezone AS egress_timezone FROM slot_snapshots s
 LEFT JOIN egress e ON e.egress_id=s.egress_id"""


def list_on(conn, query, at):
    rows = [
        present(r, at)
        for r in conn.execute(SELECT + " ORDER BY s.slot_id")
    ]
    # Mappings reflect current carpool state, not the last panel sync.
    mapped = {}
    for r in conn.execute(
        "SELECT account_id,tier,slot_id,slot_webchat_id FROM accounts WHERE slot_id<>''"
    ):
        mapped.setdefault(r["slot_id"], []).append(
            {"account_id": r["account_id"], "tier": r["tier"], "slot_webchat_id": r["slot_webchat_id"]}
        )
    for r in rows:
        r["mapped_accounts"] = mapped.get(r["slot_id"], [])
    for key in ("status", "timezone"):
        field = "proxy_timezone" if key == "timezone" else key
        if query.get(key):
            rows = [r for r in rows if r[field] == query[key]]
    if query.get("tier"):
        rows = [r for r in rows if query["tier"] in r["tiers"]]
    if query.get("available") in ("yes", "no"):
        rows = [r for r in rows if r["available"] == (query["available"] == "yes")]
    sort = query.get("sort", "slot_id")
    if sort in ("status", "timezone", "last_synced_at", "available_capacity"):
        rows.sort(
            key=lambda r: ((not r["proxy_timezone"], r["proxy_timezone"], r["slot_id"])
                           if sort == "timezone" else (r[sort], r["slot_id"])),
            reverse=sort in ("last_synced_at", "available_capacity"),
        )
    return rows


def get_on(conn, slot, at):
    row = conn.execute(
        SELECT + " WHERE s.slot_id=?", (slot,)
    ).fetchone()
    if not row:
        raise ValueError("slot_missing")
    data = present(row, at)
    data["mapped_accounts"] = mapped_on(conn, slot)
    return data


def enqueue_on(conn, kind, ref, actor, at):
    if kind not in KINDS:
        raise ValueError("invalid_job")
    payload = json.dumps({"ref": ref}, sort_keys=True)
    old = conn.execute(
        "SELECT job_id FROM jobs WHERE kind=? AND payload_json=? AND state IN ('queued','running')",
        (kind, payload),
    ).fetchone()
    if old:
        return old[0]
    job = "j_" + secrets.token_hex(16)
    conn.execute(
        "INSERT INTO jobs(job_id,kind,created_by,created_at,total,payload_json) VALUES (?,?,?,?,1,?)",
        (job, kind, actor, at, payload),
    )
    conn.execute(
        "INSERT INTO job_items(job_id,idx,ref,updated_at) VALUES (?,0,?,?)",
        (job, ref, at),
    )
    if kind in ("slot.sync", "slot.probe"):
        conn.execute("INSERT INTO slot_jobs(account_id,kind,slot_id,host_job_id,created_at) VALUES ('',?,?,?,?)",
                     (kind, ref, job, at))
    audit.record_on(conn, actor, kind, ref, "queued", at)
    return job


def recover_on(conn, at):
    """Finish cancelled/exhausted host jobs and release their private previews."""
    marks = ",".join("?" for _ in KINDS)
    rows = conn.execute(
        f"SELECT * FROM jobs WHERE kind IN ({marks}) AND state IN ('queued','running') "
        "AND (cancel_requested=1 OR (attempts>=3 AND lease_until<=?))",
        (*KINDS, at),
    ).fetchall()
    for job in rows:
        cancelled = bool(job["cancel_requested"])
        state = "cancelled" if cancelled else "failed"
        reason = "job_cancelled" if cancelled else "job_lease_exhausted"
        ref = json.loads(job["payload_json"])["ref"]
        conn.execute(
            "UPDATE jobs SET state=?,finished_at=?,detail=?,failed=?,lease_until=0 WHERE job_id=?",
            (state, at, reason, int(not cancelled), job["job_id"]),
        )
        conn.execute(
            "UPDATE job_items SET state=?,detail=?,updated_at=? WHERE job_id=?",
            (state, reason, at, job["job_id"]),
        )
        if job['kind']=='slot.manage':
            conn.execute("UPDATE public_slot_operations SET state='failed',error=?,payload='{}',finished_at=? WHERE id=? AND state IN ('queued','running')",(reason,at,ref))
            conn.execute("UPDATE public_slots SET state='failed',error=? WHERE slot_id=(SELECT slot_id FROM public_slot_operations WHERE id=?) AND state IN ('provisioning','maintenance')",(reason,ref))
        if job["kind"] in ("chrome.open", "chrome.capture", "chrome.validate", "chrome.st", "chrome.staged"):
            conn.execute(
                "UPDATE chrome_imports SET state=?,error=?,bundle_json='',verified_json='',"
                "summary_json='{}',vnc_token_hash='',vnc_connected=0 WHERE id=? "
                "AND state NOT IN ('committed','cancelled','expired')",
                (state, reason, ref),
            )
            staged_or_st = job['kind'] in ('chrome.st', 'chrome.staged')
            if (cancelled or staged_or_st) and (staged_or_st or conn.execute(
                "SELECT 1 FROM chrome_imports WHERE id=? AND chrome_session<>''", (ref,)
            ).fetchone()):
                enqueue_on(conn, "chrome.close", ref, job["created_by"], at)
        conn.execute("UPDATE slot_jobs SET state=?,detail=?,finished_at=?,lease_until=0 WHERE host_job_id=?",
                     (state, reason, at, job["job_id"]))
        audit.record_on(conn, job["created_by"], job["kind"], ref, reason, at)


def claim_on(conn, at, *, kinds=KINDS, ref=None):
    recover_on(conn, at)
    if not kinds or not set(kinds) <= set(KINDS):
        raise ValueError("invalid_job")
    marks = ",".join("?" for _ in kinds)
    row = conn.execute(
        f"SELECT * FROM jobs WHERE kind IN ({marks}) AND cancel_requested=0 AND attempts<3 "
        "AND (? IS NULL OR json_extract(payload_json,'$.ref')=?) "
        "AND (state='queued' OR (state='running' AND lease_until<=?)) "
        "AND NOT EXISTS (SELECT 1 FROM jobs busy JOIN chrome_imports active ON active.id=json_extract(busy.payload_json,'$.ref') "
        "JOIN chrome_imports pending ON pending.id=json_extract(jobs.payload_json,'$.ref') "
        "WHERE busy.state='running' AND busy.lease_until>? AND busy.job_id<>jobs.job_id AND active.slot_id=pending.slot_id) "
        "ORDER BY created_at,job_id LIMIT 1",
        (*kinds, ref, ref, at, at),
    ).fetchone()
    if not row:
        return None
    token = secrets.token_hex(24)
    conn.execute(
        "UPDATE jobs SET state='running',lease_owner=?,lease_until=?,started_at=?,attempts=attempts+1 WHERE job_id=?",
        (token, at + 300, at, row["job_id"]),
    )
    conn.execute("UPDATE slot_jobs SET state='running',worker_token=?,lease_until=?,started_at=?,attempt=attempt+1 WHERE host_job_id=?",
                 (token, at + 300, at, row["job_id"]))
    return dict(
        conn.execute("SELECT * FROM jobs WHERE job_id=?", (row["job_id"],)).fetchone()
    )


def current_on(conn, job, at):
    return bool(
        conn.execute(
            "SELECT 1 FROM jobs WHERE job_id=? AND lease_owner=? AND state='running' "
            "AND lease_until>? AND cancel_requested=0",
            (job["job_id"], job["lease_owner"], at),
        ).fetchone()
    )


def finish_on(conn, job, at, error=""):
    if not current_on(conn, job, at):
        raise ValueError("job_expired")
    state = "failed" if error else "done"
    conn.execute("UPDATE slot_jobs SET state=?,detail=?,finished_at=?,lease_until=0 WHERE host_job_id=? AND worker_token=?",
                 (state, error, at, job["job_id"], job["lease_owner"]))
    conn.execute(
        "UPDATE jobs SET state=?,finished_at=?,done=?,failed=?,detail=?,lease_until=0 WHERE job_id=?",
        (state, at, int(not error), int(bool(error)), error, job["job_id"]),
    )
    conn.execute(
        "UPDATE job_items SET state=?,detail=?,updated_at=? WHERE job_id=?",
        (state, error, at, job["job_id"]),
    )
    audit.record_on(
        conn,
        job["created_by"],
        job["kind"],
        json.loads(job["payload_json"])["ref"],
        error or "done",
        at,
    )


def schedule_keepalive_on(conn, at: float, *, actor: str = "keepalive-scheduler") -> int:
    """Enqueue chrome.keepalive jobs for accounts whose credentials are stale.

    An account is eligible when:
      - status='active', purpose<>'off', client_profile_source='linux-chrome'
      - its newest credential row is older than KEEPALIVE_INTERVAL seconds
      - no chrome.* job is already queued or running for the same account

    Returns the number of jobs newly enqueued.
    """
    rows = conn.execute("""
        SELECT a.account_id, a.slot_webchat_id
        FROM accounts a
        LEFT JOIN (
            SELECT account_id, MAX(created_at) AS last_capture
            FROM account_credentials GROUP BY account_id
        ) cred ON cred.account_id = a.account_id
        WHERE a.status = 'active'
          AND a.purpose <> 'off'
          AND a.client_profile_source = 'linux-chrome'
          AND a.slot_webchat_id IS NOT NULL
          AND a.slot_webchat_id <> ''
          AND (cred.last_capture IS NULL OR cred.last_capture < ?)
          AND NOT EXISTS (
              SELECT 1 FROM jobs j
              WHERE j.kind LIKE 'chrome.%'
                AND j.state IN ('queued', 'running')
                AND json_extract(j.payload_json, '$.ref') = a.slot_webchat_id
          )
    """, (at - KEEPALIVE_INTERVAL,)).fetchall()

    count = 0
    for row in rows:
        enqueue_on(conn, "chrome.keepalive", row["slot_webchat_id"], actor, at)
        count += 1
    return count
