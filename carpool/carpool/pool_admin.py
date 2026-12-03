"""Phase-4 observability and dynamic-parameter layer for the per-account Chrome pool.

Owns: pool_settings, proxy_pool.
Reads: accounts (proc_state, proxy_pool_id columns added in migration 0050).
"""
from __future__ import annotations

import sqlite3
from . import clock, ids

SETTING_BOUNDS: dict[str, tuple[int, int]] = {
    "cooling_ttl_seconds": (60, 3600),
    "max_active_processes": (1, 64),
}


def get_settings_on(conn: sqlite3.Connection) -> dict[str, str]:
    return {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM pool_settings")}


def set_setting_on(conn: sqlite3.Connection, key: str, value: str, at: int) -> None:
    if key not in SETTING_BOUNDS:
        raise ValueError("unknown_key")
    lo, hi = SETTING_BOUNDS[key]
    try:
        n = int(value)
    except (ValueError, TypeError):
        raise ValueError("value_not_integer")
    if not (lo <= n <= hi):
        raise ValueError(f"value_out_of_range:{lo}:{hi}")
    conn.execute(
        "UPDATE pool_settings SET value=?, updated_at=? WHERE key=?",
        (str(n), at, key),
    )


def pool_status_on(conn: sqlite3.Connection) -> dict:
    accounts = [
        dict(r)
        for r in conn.execute(
            "SELECT account_id, proc_state, proxy_pool_id FROM accounts ORDER BY account_id"
        )
    ]
    proxies = [
        dict(r)
        for r in conn.execute(
            "SELECT proxy_id, url, exit_ip, state FROM proxy_pool ORDER BY created_at"
        )
    ]

    proxy_by_id = {p["proxy_id"]: p for p in proxies}
    for acc in accounts:
        pid = acc.get("proxy_pool_id")
        acc["bound_proxy"] = proxy_by_id.get(pid) if pid else None

    proxy_counts = {"available": 0, "in_use": 0, "dead": 0}
    for p in proxies:
        proxy_counts[p["state"]] = proxy_counts.get(p["state"], 0) + 1

    proc_counts = {"idle": 0, "warming": 0, "active": 0, "cooling": 0}
    for acc in accounts:
        s = acc.get("proc_state", "idle")
        proc_counts[s] = proc_counts.get(s, 0) + 1

    return {
        "accounts": accounts,
        "proxy_totals": proxy_counts,
        "process_totals": proc_counts,
    }


def add_proxy_on(conn: sqlite3.Connection, url: str, exit_ip: str, at: int) -> dict:
    url = url.strip()
    if not url:
        raise ValueError("url_required")
    proxy_id = "px_" + ids.token()[:20]
    conn.execute(
        "INSERT INTO proxy_pool(proxy_id, url, exit_ip, state, created_at) VALUES (?,?,?,'available',?)",
        (proxy_id, url, exit_ip.strip(), at),
    )
    return {"proxy_id": proxy_id, "url": url, "exit_ip": exit_ip.strip(), "state": "available"}


def mark_dead_on(conn: sqlite3.Connection, proxy_id: str, at: int) -> None:
    row = conn.execute("SELECT state FROM proxy_pool WHERE proxy_id=?", (proxy_id,)).fetchone()
    if row is None:
        raise ValueError("proxy_not_found")
    conn.execute("UPDATE proxy_pool SET state='dead' WHERE proxy_id=?", (proxy_id,))
    conn.execute(
        "UPDATE accounts SET proxy_pool_id=NULL WHERE proxy_pool_id=?",
        (proxy_id,),
    )


def list_proxies_on(conn: sqlite3.Connection) -> list[dict]:
    rows = []
    for r in conn.execute(
        "SELECT p.proxy_id, p.url, p.exit_ip, p.state, p.created_at,"
        " (SELECT account_id FROM accounts WHERE proxy_pool_id=p.proxy_id LIMIT 1) holder"
        " FROM proxy_pool p ORDER BY p.created_at"
    ):
        rows.append(dict(r))
    return rows
