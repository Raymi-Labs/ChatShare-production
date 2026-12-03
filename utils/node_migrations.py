"""Proxy-account migration log (W6-G).

INTERFACE_DESIGN.md §4.3.5 wants an observable migration table: who, when,
which accounts, from where to where, and why. ALGORITHM_PROXY.md §6 forbids a
second move inside `node_migrate_dwell_s`.

Persisted in `utils.store` generic KV (same channel as node meta) so a restart
does not wipe the table. Capped at :data:`MAX_EVENTS` newest rows — this is an
operations log, not an archive.
"""
from __future__ import annotations

import json
import time
from typing import Any, Dict, Iterable, List, Optional

import utils.store as store
from utils.Logger import logger

META_KEY = "proxy_node_migrations"
MAX_EVENTS = 200


def _as_event(raw: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(raw, dict):
        return None
    accounts = raw.get("accounts") or []
    if isinstance(accounts, str):
        accounts = [accounts]
    cleaned_accounts = [str(item) for item in accounts if str(item).strip()]
    try:
        at = float(raw.get("at") or 0)
    except (TypeError, ValueError):
        at = 0.0
    return {
        "at": at,
        "actor": str(raw.get("actor") or "operator"),
        "accounts": cleaned_accounts,
        "from_id": str(raw.get("from_id") or ""),
        "to_id": str(raw.get("to_id") or ""),
        "reason": str(raw.get("reason") or ""),
    }


def load_migrations(*, conn=None, strict=False) -> List[Dict[str, Any]]:
    try:
        if conn is None:
            raw = store.get_meta(META_KEY, strict=strict)
        else:
            result = conn.execute("SELECT value FROM meta WHERE key=?", (META_KEY,)).fetchone()
            raw = result[0] if result else None
    except Exception as exc:  # noqa: BLE001 - log is a side channel
        if strict:
            raise
        logger.warning(f"[admin][nodes] migration log read failed: {type(exc).__name__}")
        return []
    if not raw:
        return []
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        if strict:
            raise
        logger.warning("[admin][nodes] migration log is not valid JSON; treating as empty")
        return []
    if not isinstance(data, list):
        if strict:
            raise ValueError("Invalid migration metadata")
        return []
    events = [event for event in (_as_event(item) for item in data) if event]
    events.sort(key=lambda item: float(item.get("at") or 0), reverse=True)
    return events


def save_migrations(events: List[Dict[str, Any]], *, conn=None) -> None:
    """Strict persistence; callers may join the binding transaction."""
    cleaned = [event for event in (_as_event(item) for item in events) if event]
    cleaned.sort(key=lambda item: float(item.get("at") or 0), reverse=True)
    if conn is None:
        with store._WRITE_LOCK, store._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            save_migrations(cleaned, conn=connection)
        return
    conn.execute("INSERT INTO meta(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (META_KEY, json.dumps(cleaned[:MAX_EVENTS], ensure_ascii=False)))


def append_migration(event: Dict[str, Any], *, conn=None) -> Dict[str, Any]:
    """Append without a lost-update window, optionally in the binding transaction."""
    if conn is None:
        with store._WRITE_LOCK, store._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            return append_migration(event, conn=connection)
    row = _as_event(event)
    if row is None:
        raise ValueError("Invalid migration event")
    if not row["at"]:
        row["at"] = time.time()
    events = load_migrations(conn=conn, strict=True)
    events.insert(0, row)
    save_migrations(events, conn=conn)
    return row


def list_migrations(limit: int = 50) -> List[Dict[str, Any]]:
    try:
        cap = int(limit)
    except (TypeError, ValueError):
        cap = 50
    cap = max(1, min(cap, MAX_EVENTS))
    return load_migrations()[:cap]


def last_migrated_at(account_id: str) -> float:
    """Most recent migrate timestamp for one anon_id, or 0 if never moved."""
    wanted = str(account_id or "").strip()
    if not wanted:
        return 0.0
    latest = 0.0
    for event in load_migrations():
        if wanted in event["accounts"]:
            latest = max(latest, float(event["at"] or 0))
    return latest


def dwell_blocked(account_ids: Iterable[str], dwell_s: float, now: Optional[float] = None
                  ) -> List[str]:
    """Anon ids that still sit inside the shortest-stay window."""
    window = float(dwell_s or 0)
    if window <= 0:
        return []
    ts = time.time() if now is None else float(now)
    blocked: List[str] = []
    seen = set()
    for account_id in account_ids:
        anon = str(account_id or "").strip()
        if not anon or anon in seen:
            continue
        seen.add(anon)
        last = last_migrated_at(anon)
        if last and (ts - last) < window:
            blocked.append(anon)
    return blocked
