"""Console mutations reuse domain operations and refuse missing review-fix contracts."""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .. import admin, entry, orders, sessions, slots
from ..logging import log_safe
from .settings import audit_on


def require_reviewfix(conn):
    if (
        not callable(getattr(entry, "validate_on", None))
        or not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='mirror_outbox' AND type='table'"
        ).fetchone()
    ):
        raise ValueError("此操作需要先合并 review-fix 的绑定与 outbox 基础设施")


def egress_on(conn, actor, data, at):
    state = data.get("state", "active")
    if state not in ("active", "paused", "off"):
        raise ValueError("state")
    ip = str(ipaddress.ip_address(data.get("exit_ip", "")))
    timezone = str(data.get("timezone", ""))
    ZoneInfo(timezone)
    label = log_safe(str(data.get("label", "")).strip(), 80)
    key = str(data.get("egress_id", ""))
    if not key:
        url = str(data.get("url", "")).strip()
        parsed = urlsplit(url)
        if (
            parsed.scheme not in ("http", "https", "socks5", "socks5h")
            or not parsed.hostname
        ):
            raise ValueError("proxy url")
        # Proxy credentials remain server-only; audit receives no URL.
        key = admin.add_egress_on(
            conn, url, label, int(data.get("max_accounts", 3)), actor, at
        )
    elif not conn.execute("SELECT 1 FROM egress WHERE egress_id=?", (key,)).fetchone():
        raise ValueError("egress_id")
    old = conn.execute("SELECT state FROM egress WHERE egress_id=?", (key,)).fetchone()[
        0
    ]
    if old != state:
        require_reviewfix(conn)
        admin.set_egress_state_on(conn, key, state, actor, at)
    conn.execute(
        "UPDATE egress SET label=?,exit_ip=?,timezone=?,probed_at=? WHERE egress_id=?",
        (label, ip, timezone, at, key),
    )
    conn.execute(
        "UPDATE accounts SET revision=revision+1,updated_at=? WHERE egress_id=?",
        (at, key),
    )
    audit_on(conn, actor, "egress.configure", key, at=at)
    return key


def bind_slot_on(conn, account_id, data, actor, at):
    require_reviewfix(conn)
    endpoint = urlsplit(str(data["slot_webchat"]))
    if (
        endpoint.scheme not in ("http", "https")
        or not endpoint.hostname
        or endpoint.username
        or endpoint.password
        or endpoint.query
        or endpoint.fragment
        or endpoint.path not in ("", "/")
        or any(
            log_safe(data[k]) != data[k]
            for k in ("slot_id", "slot_webchat_id", "slot_webchat")
        )
    ):
        raise ValueError("槽位地址必须是不含凭据、查询参数或路径的 HTTP(S) origin")
    # The domain function owns binding_revision, lease and export invalidation.
    slots.set_slot_on(
        conn,
        account_id,
        str(data["slot_id"]),
        str(data["slot_webchat"]),
        str(data["slot_webchat_id"]),
        "",
        actor,
        at,
    )


def user_action_on(conn, user_id, action, actor, at):
    require_reviewfix(conn)
    if action in ("ban", "unban"):
        admin.ban_on(conn, user_id, actor, banned=action == "ban", at=at)
    elif action == "kick":
        sessions.revoke_all_on(conn, user_id, at, "admin-kick")
        audit_on(conn, actor, "user.kick", user_id, at=at)
    else:
        raise ValueError("action")


def compensate_on(conn, entitlement_id, seconds, reason, actor, at):
    # Replay semantics of the shared domain module remain authoritative.
    if not reason or log_safe(reason) != reason or not 0 < seconds <= 90 * 86400:
        raise ValueError("补时需理由，时长为 1 秒至 90 天")
    admin.compensate_on(conn, entitlement_id, seconds, reason, actor, at)


def refund_on(conn, order_id, actor, at):
    require_reviewfix(conn)
    order, seat = orders.refund_on(conn, order_id, at)
    audit_on(conn, actor, "order.refund", order_id, "渠道后台已手动退款", at)
    # review-fix stores releases in mirror_outbox in the same transaction.
    return order
