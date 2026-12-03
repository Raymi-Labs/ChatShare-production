"""Chrome-pool slot state machine: idle → warming → active → cooling → idle.

A proxy is borrowed from proxy_pool on entry to warming and returned when the
slot returns to idle.  All five public functions are pure database operations
that must run inside a write transaction (pass conn from db.write_now or the
write() context manager).
"""
from __future__ import annotations

import sqlite3

from .db import one


def _require_account(conn: sqlite3.Connection, account_id: str) -> str:
    row = one(conn, "SELECT slot_id FROM accounts WHERE account_id=?", account_id)
    if row is None:
        raise ValueError(f"account_not_found:{account_id}")
    slot_id = str(row["slot_id"] or "")
    if not slot_id:
        raise ValueError(f"account_has_no_slot:{account_id}")
    return slot_id


def _require_slot_state(
    conn: sqlite3.Connection, slot_id: str, expected: str
) -> None:
    row = one(conn, "SELECT state FROM public_slots WHERE slot_id=?", slot_id)
    if row is None:
        raise ValueError(f"slot_not_found:{slot_id}")
    actual = row["state"]
    if actual != expected:
        raise ValueError(f"wrong_slot_state:expected={expected},got={actual}")


def request_slot_on(conn: sqlite3.Connection, account_id: str, at: int) -> str:
    """Transition account's slot idle→warming, borrow a proxy from proxy_pool.

    Returns 'warming' on success or 'queue' when no proxy is available.
    Raises ValueError if the account is not found or has no slot.
    """
    slot_id = _require_account(conn, account_id)
    _require_slot_state(conn, slot_id, "idle")

    proxy = one(
        conn,
        "SELECT proxy_id FROM proxy_pool WHERE state='available'"
        " ORDER BY proxy_id LIMIT 1",
    )
    if proxy is None:
        return "queue"

    proxy_id = proxy["proxy_id"]
    conn.execute(
        "UPDATE proxy_pool SET state='in_use', account_id=?, updated_at=?"
        " WHERE proxy_id=? AND state='available'",
        (account_id, at, proxy_id),
    )
    # SQLite is single-writer so changes() == 0 only if another writer
    # already claimed this proxy between our SELECT and UPDATE, which cannot
    # happen here, but the explicit guard keeps the invariant self-documenting.
    if conn.execute("SELECT changes()").fetchone()[0] == 0:
        return "queue"

    conn.execute(
        "UPDATE public_slots SET state='warming', updated_at=? WHERE slot_id=?",
        (at, slot_id),
    )
    return "warming"


def confirm_slot_on(conn: sqlite3.Connection, account_id: str, at: int) -> None:
    """Transition warming→active once the Chrome runtime confirms it is ready."""
    slot_id = _require_account(conn, account_id)
    _require_slot_state(conn, slot_id, "warming")
    conn.execute(
        "UPDATE public_slots SET state='active', updated_at=? WHERE slot_id=?",
        (at, slot_id),
    )


def release_slot_on(conn: sqlite3.Connection, account_id: str, at: int) -> None:
    """Transition active→cooling.  The proxy remains bound during cooling."""
    slot_id = _require_account(conn, account_id)
    _require_slot_state(conn, slot_id, "active")
    conn.execute(
        "UPDATE public_slots SET state='cooling', updated_at=? WHERE slot_id=?",
        (at, slot_id),
    )


def evict_cooling_on(conn: sqlite3.Connection, account_id: str, at: int) -> None:
    """Transition cooling→idle and return the proxy to proxy_pool."""
    slot_id = _require_account(conn, account_id)
    _require_slot_state(conn, slot_id, "cooling")
    conn.execute(
        "UPDATE proxy_pool SET state='available', account_id='', updated_at=?"
        " WHERE account_id=? AND state='in_use'",
        (at, account_id),
    )
    conn.execute(
        "UPDATE public_slots SET state='idle', updated_at=? WHERE slot_id=?",
        (at, slot_id),
    )


def evict_oldest_cooling_on(conn: sqlite3.Connection, at: int) -> str | None:
    """Find and evict the slot that has been cooling the longest.

    Returns the account_id that was evicted, or None if no cooling slots exist.
    """
    row = conn.execute(
        """
        SELECT a.account_id
          FROM accounts a
          JOIN public_slots s ON s.slot_id = a.slot_id
         WHERE s.state = 'cooling'
         ORDER BY s.updated_at ASC
         LIMIT 1
        """
    ).fetchone()
    if row is None:
        return None
    account_id = row["account_id"]
    evict_cooling_on(conn, account_id, at)
    return account_id
