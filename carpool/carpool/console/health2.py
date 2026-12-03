"""Health v2 policy. No automatic changes to sale, routing or account identity."""

from __future__ import annotations

import json
import re

from .. import health as legacy
from ..logging import event, log_safe, write_on

BUSY = {"soft_limited", "rate_limited", "upstream_error", "probe_failed"}
FAULT = {
    "session_dead",
    "anonymous_credential",
    "cf_challenge",
    "api_mismatch",
    "egress_drift",
    "unreachable",
    "no_credential",
    "degraded",
    "slot_down",
    "plan_mismatch",
    "identity_mismatch",
}
LABELS = {"healthy": "正常", "busy": "繁忙", "fault": "故障", "unknown": "未知"}
ADVICE = {
    **legacy.ADVICE,
    "degraded": "糖果检测降智，人工确认并安排补偿；不自动停售",
    "plan_mismatch": "页面档位与配置不符，人工核对订阅",
    "identity_mismatch": "检查 UA、指纹、屏幕、设备号和出口时区的一致性",
    "slot_down": "检查槽位进程与出口，必要时手动重启",
    "probe_failed": "探针未完成，检查镜像连接后重试",
}


def business(state: str) -> str:
    return (
        "healthy"
        if state == "ok"
        else "busy"
        if state in BUSY
        else "fault"
        if state in FAULT
        else "unknown"
    )


def classify(probe: dict, previous_bad: int = 0):
    if probe.get("state") == "probe_failed":
        return "probe_failed", "镜像探针未完成"
    state, detail = legacy.classify(probe, previous_bad)
    if state == "ok" and (probe.get("page") != 200 or probe.get("api") != 200):
        return "unknown", "页面或 API 未返回已定义的成功状态"
    return state, log_safe(detail)


def identity(profile: dict, fingerprint: str, timezone: str, device: str = ""):
    if not profile:
        return "unknown", "尚未生成档案"
    ua = profile.get("user_agent", "")
    match = re.search(r"(Chrome|Firefox)/(\d+)", ua)
    fp = re.fullmatch(
        r"(chrome|firefox)(\d+)", profile.get("fingerprint", "") or fingerprint
    )
    screen = profile.get("screen", [profile.get('screen_width'), profile.get('screen_height')])
    viewport = profile.get("viewport", [profile.get('viewport_width'), profile.get('viewport_height')])
    reasons = []
    if not match or not fp or match[1].lower() != fp[1] or match[2] != fp[2]:
        reasons.append("UA 与 TLS 指纹版本不符")
    if (
        len(screen) != 2
        or len(viewport) != 2
        or any(type(x) is not int or x <= 0 for x in [*screen, *viewport])
        or any(v > s for v, s in zip(viewport, screen, strict=False))
    ):
        reasons.append("屏幕与视口不自洽")
    platform = profile.get("platform", "")
    if platform and (
        ("Mac" in ua and "mac" not in platform.lower())
        or ("Windows" in ua and "win" not in platform.lower())
    ):
        reasons.append("UA 与平台不符")
    if timezone and profile.get("timezone") != timezone:
        reasons.append("档案与出口时区不符")
    if device and profile.get("device_id") != device:
        reasons.append("设备号与 cookie 身份不符")
    if reasons:
        return "mismatch", "；".join(reasons)
    if not timezone:
        return "unknown", "出口时区尚未核验"
    return "ok", "身份一致"


def impact_on(conn, account_id):
    return conn.execute(
        """SELECT COUNT(*) FROM seat_bindings b JOIN entitlements e USING(entitlement_id)
       WHERE b.account_id=? AND b.state IN ('active','retained')""",
        (account_id,),
    ).fetchone()[0]


def todo_on(conn, key, kind, ref, detail, impact, weight, at):
    if conn.execute(
        "SELECT 1 FROM ops_queue WHERE dedupe_key=? AND ignored_until>?", (key, at)
    ).fetchone():
        return
    conn.execute(
        """INSERT INTO ops_queue(kind,ref,detail,state,created_at,dedupe_key,impact_seats,
        priority,first_seen_at,last_seen_at) VALUES (?,?,?,'open',?,?,?,?,?,?)
        ON CONFLICT(dedupe_key) WHERE state='open' AND dedupe_key<>'' DO UPDATE SET
        last_seen_at=excluded.last_seen_at,occurrences=occurrences+1,detail=excluded.detail,
        impact_seats=excluded.impact_seats,priority=excluded.priority""",
        (kind, ref, log_safe(detail), at, key, impact, impact * weight, at, at),
    )


def muted_on(conn, account: dict, at):
    if account["maintenance_until"] > at:
        return True
    for row in conn.execute(
        "SELECT value_json FROM admin_settings WHERE key='silences'"
    ):
        for rule in json.loads(row[0]):
            if rule["until"] > at and (
                rule.get("account_id") == account["account_id"]
                or rule.get("tag") in json.loads(account["tags"])
            ):
                return True
    return False


def record_on(conn, account_id: str, probe: dict, at: int):
    previous = conn.execute(
        "SELECT * FROM account_health WHERE account_id=?", (account_id,)
    ).fetchone()
    state, detail = classify(probe, previous["consecutive_bad"] if previous else 0)
    account = dict(
        conn.execute(
            """SELECT a.*,e.exit_ip expected_ip,e.timezone FROM accounts a
        LEFT JOIN egress e USING(egress_id) WHERE account_id=?""",
            (account_id,),
        ).fetchone()
    )
    profile = json.loads(account["client_profile"] or "{}")
    ident, ident_detail = identity(
        profile,
        account["fingerprint"],
        account["timezone"] or "",
        str(probe.get("device_id", "")),
    )
    if probe.get("device_match") is False:
        ident, ident_detail = "mismatch", "设备号与 cookie 身份不符"
    plan = str(probe.get("plan_type", "")).lower()
    tier = (
        "unknown"
        if plan not in ("free", "plus", "pro")
        else "ok"
        if plan == account["tier"]
        else "mismatch"
    )
    if state == "ok":
        if account["slot_id"] and account["slot_state"] in ("down", "failed", "off"):
            state = "slot_down"
        elif (
            account["expected_ip"]
            and probe.get("exit_ip")
            and account["expected_ip"] != probe["exit_ip"]
        ):
            state = "egress_drift"
        elif ident == "mismatch":
            state = "identity_mismatch"
        elif tier == "mismatch":
            state = "plan_mismatch"
        elif (
            previous
            and previous["candy_state"] == "degraded"
            and at - previous["candy_at"] < 6 * 3600
        ):
            state = "degraded"
    b = business(state)
    bad = (
        0
        if b in ("healthy", "unknown")
        else (
            previous["consecutive_bad"]
            if previous and previous["state"] == state
            else 0
        )
        + 1
    )
    since = (
        (previous["bad_since"] if previous and previous["state"] == state else at)
        if bad
        else 0
    )
    affected = impact_on(conn, account_id)
    conn.execute(
        """INSERT INTO account_health(account_id,state) VALUES (?,?) ON CONFLICT(account_id)
        DO UPDATE SET state=excluded.state""",
        (account_id, state),
    )
    conn.execute(
        """UPDATE account_health SET business_state=?,page_status=?,api_status=?,signed_in=?,exit_ip=?,
        detail=?,consecutive_bad=?,bad_since=?,checked_at=?,next_due_at=?,last_ok_at=?,identity_state=?,
        identity_detail=?,tier_state=?,plan_seen=?,impact_seats=? WHERE account_id=?""",
        (
            b,
            int(probe.get("page", 0)),
            int(probe.get("api", 0)),
            int(bool(probe.get("signed_in"))),
            log_safe(probe.get("exit_ip", ""), 64),
            detail,
            bad,
            since,
            at,
            at + legacy.interval_at(at) + legacy._jitter(account_id),
            at if state == "ok" else previous["last_ok_at"] if previous else 0,
            ident,
            ident_detail,
            tier,
            plan if tier != "unknown" else "",
            affected,
            account_id,
        ),
    )
    conn.execute(
        """INSERT INTO account_health_events(account_id,state,page_status,api_status,detail,created_at,
         business_state,impact_seats) VALUES (?,?,?,?,?,?,?,?)""",
        (
            account_id,
            state,
            int(probe.get("page", 0)),
            int(probe.get("api", 0)),
            detail,
            at,
            b,
            affected,
        ),
    )
    if (
        affected > 0
        and bad
        and (bad >= 3 or at - since >= 6 * 3600)
        and not muted_on(conn, account, at)
    ):
        todo_on(
            conn,
            f"health:{account_id}:{state}",
            "health",
            account_id,
            ADVICE.get(state, detail),
            affected,
            3 if b == "fault" else 1,
            at,
        )
    write_on(
        conn,
        [
            event(
                "health",
                "health.classify",
                account_id=account_id,
                ok=int(b == "healthy"),
                detail=state,
                at=at,
            )
        ],
    )
    return state


def record_candy_on(conn, account_id, result, at):
    previous = conn.execute(
        "SELECT * FROM account_health WHERE account_id=?", (account_id,)
    ).fetchone()
    if previous is None:
        raise ValueError("page/API check required")
    conn.execute(
        """UPDATE account_health SET candy_state=?,candy_answer=?,candy_detail=?,candy_at=?
        WHERE account_id=?""",
        (result.state, result.answer, log_safe(result.detail), at, account_id),
    )
    affected = impact_on(conn, account_id)
    state = previous["state"]
    if result.state == "degraded":
        state = "degraded"
        bad = previous["consecutive_bad"] + 1 if previous["state"] == "degraded" else 1
        since = (
            previous["bad_since"]
            if previous["state"] == "degraded" and previous["bad_since"]
            else at
        )
        conn.execute(
            "UPDATE account_health SET state='degraded',business_state='fault',consecutive_bad=?,bad_since=?,impact_seats=? WHERE account_id=?",
            (bad, since, affected, account_id),
        )
        account = dict(
            conn.execute(
                "SELECT account_id,maintenance_until,tags FROM accounts WHERE account_id=?",
                (account_id,),
            ).fetchone()
        )
        if (
            affected > 0
            and (bad >= 3 or at - since >= 6 * 3600)
            and not muted_on(conn, account, at)
        ):
            todo_on(
                conn,
                "health:" + account_id + ":degraded",
                "health",
                account_id,
                ADVICE["degraded"],
                affected,
                3,
                at,
            )
    elif (
        result.state == "healthy"
        and state == "degraded"
        and previous["page_status"] == 200
        and previous["api_status"] == 200
        and previous["identity_state"] != "mismatch"
        and previous["tier_state"] != "mismatch"
    ):
        state = "ok"
        conn.execute(
            "UPDATE account_health SET state='ok',business_state='healthy',consecutive_bad=0,bad_since=0 WHERE account_id=?",
            (account_id,),
        )
    conn.execute(
        """INSERT INTO account_health_events(account_id,state,created_at,business_state,candy_state,candy_answer,impact_seats)
       VALUES (?,?,?,?,?,?,?)""",
        (account_id, state, at, business(state), result.state, result.answer, affected),
    )
    # Only fixed verdicts and duration; the transient answer is never persisted.
    write_on(
        conn,
        [
            event(
                "candy",
                "candy.answer",
                account_id=account_id,
                ok=int(result.state == "healthy"),
                duration_ms=result.duration_ms,
                detail=result.state,
                at=at,
            )
        ],
    )


def record_probe_failed(conn, account_id, why, at):
    record_on(
        conn,
        account_id,
        {"state": "probe_failed", "page": 0, "api": 0, "error": "probe_failed"},
        at,
    )


# Existing timing and retention contract; coordinator can switch its health import.
HEALTH = "health"
due_on = legacy.due_on
purge_events_on = legacy.purge_events_on
