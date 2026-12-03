"""Typed console preferences and session-bound CSRF, isolated for rolling rollout."""

from __future__ import annotations

import hmac
import json
import secrets

from .. import admins, audit, ids
from ..logging import event, log_safe, write_on

IDLE = 12 * 3600
ABSOLUTE = 7 * 86400
DEFAULTS = {
    "log_window": "15m",
    "tail": True,
    "page_size": 50,
    "density": "compact",
    "columns": [],
    "default_view": "active",
    "timezone": "Asia/Shanghai",
    "layout": "table",
    "allow_batch_pause": True,
    "batch_cooldown": 0,
    "silences": [],
    "candy_enabled": True,
}


def validate(key, value):
    if key not in DEFAULTS or type(value) is not type(DEFAULTS[key]):
        raise ValueError("未知设置或类型错误")
    enums = {
        "log_window": ("15m", "1h", "24h", "7d"),
        "density": ("compact", "comfortable"),
        "default_view": ("attention", "active", "capacity", "incomplete"),
        "layout": ("table", "cards"),
    }
    if key in enums and value not in enums[key]:
        raise ValueError("无效选项")
    if key == "page_size" and value not in (25, 50, 100):
        raise ValueError("每页只允许 25 / 50 / 100")
    if key == "batch_cooldown" and not 0 <= value <= 86400:
        raise ValueError("冷却时间超出范围")
    if key == "timezone":
        from zoneinfo import ZoneInfo

        ZoneInfo(value)
    if key == "columns" and (
        len(value) > 20
        or any(
            v
            not in (
                "account_id",
                "tier",
                "purpose",
                "status",
                "impact",
                "egress",
                "slot",
                "credentials",
                "profile",
                "health",
                "candy",
                "tags",
            )
            for v in value
        )
    ):
        raise ValueError("无效列")
    if key == "silences":
        if len(value) > 100:
            raise ValueError("最多 100 条静默规则")
        for rule in value:
            if (
                not isinstance(rule, dict)
                or set(rule) - {"account_id", "tag", "until"}
                or type(rule.get("until")) is not int
                or rule["until"] < 0
                or not (rule.get("account_id") or rule.get("tag"))
            ):
                raise ValueError("无效静默规则")
            if any(
                type(v) is not str or len(v) > 64
                for k, v in rule.items()
                if k != "until"
            ):
                raise ValueError("无效静默对象")
    return value


def get_on(conn, admin_id):
    return {
        **DEFAULTS,
        **{
            r["key"]: json.loads(r["value_json"])
            for r in conn.execute(
                "SELECT key,value_json FROM admin_settings WHERE admin_id=?",
                (admin_id,),
            )
        },
    }


def save_on(conn, admin_id, key, value, actor, at):
    validate(key, value)
    conn.execute(
        """INSERT INTO admin_settings VALUES (?,?,?,?) ON CONFLICT(admin_id,key)
        DO UPDATE SET value_json=excluded.value_json,updated_at=excluded.updated_at""",
        (admin_id, key, json.dumps(value, ensure_ascii=False), at),
    )
    audit_on(conn, actor, "settings.change", key, at=at)


def audit_on(conn, actor, action, target="", detail="", at=None):
    audit.record_on(
        conn, log_safe(actor), log_safe(action), log_safe(target), log_safe(detail), at
    )
    write_on(
        conn,
        [event("admin", "admin.action", detail=f"{action} {log_safe(target)}", at=at)]
        if at is not None
        else [event("admin", "admin.action", detail=f"{action} {log_safe(target)}")],
    )


def create_session_on(conn, admin_id, ua, ip, at):
    sid = ids.session()
    conn.execute(
        """INSERT INTO admin_sessions(sid,admin_id,user_agent,ip_digest,created_at,last_seen,
        expires_at,absolute_expires_at,csrf_secret) VALUES (?,?,?,?,?,?,?,?,?)""",
        (
            sid,
            admin_id,
            log_safe(ua, 200),
            log_safe(ip, 64),
            at,
            at,
            at + IDLE,
            at + ABSOLUTE,
            secrets.token_urlsafe(32),
        ),
    )
    conn.execute("UPDATE admins SET last_login_at=? WHERE admin_id=?", (at, admin_id))
    return sid


def resolve_on(conn, sid, at, *, touch=True):
    row = conn.execute(
        """SELECT s.*,a.username,a.status FROM admin_sessions s JOIN admins a USING(admin_id)
        WHERE sid=? AND revoked_at=0""",
        (sid,),
    ).fetchone()
    if (
        not row
        or row["status"] != "active"
        or row["expires_at"] <= at
        or min(
            row["absolute_expires_at"] or row["created_at"] + ABSOLUTE,
            row["created_at"] + ABSOLUTE,
        )
        <= at
        or row["last_seen"] + IDLE <= at
    ):
        return None
    absolute = min(
        row["absolute_expires_at"] or row["created_at"] + ABSOLUTE,
        row["created_at"] + ABSOLUTE,
    )
    secret = row["csrf_secret"] or secrets.token_urlsafe(32)
    if touch and (at - row["last_seen"] >= 300 or not row["csrf_secret"]):
        conn.execute(
            """UPDATE admin_sessions SET last_seen=?,expires_at=?,absolute_expires_at=?,csrf_secret=?
            WHERE sid=?""",
            (at, min(at + IDLE, absolute), absolute, secret, sid),
        )
    return admins.Admin(row["admin_id"], row["username"]), secret


def csrf_valid(origin, expected, given, secret):
    return bool(
        origin
        and origin == expected
        and given
        and secret
        and hmac.compare_digest(str(given).encode(), secret.encode())
    )
