"""Tests for the pool_scheduler slot state machine (Phase 2)."""
from __future__ import annotations

import pytest
from mirror_control.db import Db
from mirror_control import pool_scheduler as sched


AT = 1_700_000_000


@pytest.fixture
def db(tmp_path):
    d = Db(tmp_path / "mirror.sqlite3")
    d.migrate()
    yield d
    d.close()


def _add_proxy(conn, proxy_id: str, at: int = AT) -> None:
    conn.execute(
        "INSERT INTO proxy_pool(proxy_id, url, state, account_id, created_at, updated_at)"
        " VALUES (?, ?, 'available', '', ?, ?)",
        (proxy_id, f"socks5h://proxy-{proxy_id}.test:1080", at, at),
    )


def _add_slot_and_account(conn, slot_id: str, account_id: str, at: int = AT) -> None:
    conn.execute(
        "INSERT INTO public_slots(slot_id, name, tiers, state, created_at, updated_at)"
        " VALUES (?, ?, '[\"plus\"]', 'idle', ?, ?)",
        (slot_id, slot_id, at, at),
    )
    conn.execute(
        "INSERT INTO accounts(account_id, tier, status, slot_id, purpose,"
        " binding_revision, serving_revision, revision, created_at, updated_at)"
        " VALUES (?, 'plus', 'active', ?, 'paid', 1, 1, 1, ?, ?)",
        (account_id, slot_id, at, at),
    )


def _slot_state(conn, slot_id: str) -> str:
    return conn.execute(
        "SELECT state FROM public_slots WHERE slot_id=?", (slot_id,)
    ).fetchone()["state"]


def _proxy_state(conn, proxy_id: str) -> str:
    return conn.execute(
        "SELECT state FROM proxy_pool WHERE proxy_id=?", (proxy_id,)
    ).fetchone()["state"]


def _proxy_account(conn, proxy_id: str) -> str:
    return conn.execute(
        "SELECT account_id FROM proxy_pool WHERE proxy_id=?", (proxy_id,)
    ).fetchone()["account_id"]


# 1. Happy path: proxy is borrowed, slot enters warming state.
def test_request_slot_on_happy_path(db):
    def setup(c):
        _add_slot_and_account(c, "slot-a", "acct-a")
        _add_proxy(c, "proxy-1")

    db.write_now(setup)

    result = db.write_now(lambda c: sched.request_slot_on(c, "acct-a", AT + 1))

    assert result == "warming"
    db.read_now(lambda c: (
        __import__("builtins").__dict__["__import__"]  # noqa: needed for inline assertions
    ))
    conn = db._connect()
    assert _slot_state(conn, "slot-a") == "warming"
    assert _proxy_state(conn, "proxy-1") == "in_use"
    assert _proxy_account(conn, "proxy-1") == "acct-a"


# 2. Queue path: no available proxy → returns 'queue', slot stays idle.
def test_request_slot_on_no_proxy_returns_queue(db):
    db.write_now(lambda c: _add_slot_and_account(c, "slot-b", "acct-b"))

    result = db.write_now(lambda c: sched.request_slot_on(c, "acct-b", AT + 1))

    assert result == "queue"
    conn = db._connect()
    assert _slot_state(conn, "slot-b") == "idle"


# 3. Full lifecycle: idle → warming → active → cooling → idle; proxy available again at end.
def test_full_lifecycle(db):
    def setup(c):
        _add_slot_and_account(c, "slot-c", "acct-c")
        _add_proxy(c, "proxy-2")

    db.write_now(setup)

    db.write_now(lambda c: sched.request_slot_on(c, "acct-c", AT + 1))
    db.write_now(lambda c: sched.confirm_slot_on(c, "acct-c", AT + 2))
    db.write_now(lambda c: sched.release_slot_on(c, "acct-c", AT + 3))
    db.write_now(lambda c: sched.evict_cooling_on(c, "acct-c", AT + 4))

    conn = db._connect()
    assert _slot_state(conn, "slot-c") == "idle"
    assert _proxy_state(conn, "proxy-2") == "available"
    assert _proxy_account(conn, "proxy-2") == ""


# 4. evict_oldest_cooling_on picks the slot that has been cooling the longest.
def test_evict_oldest_cooling_on(db):
    def setup(c):
        for name, offset in [("slot-d", 100), ("slot-e", 50), ("slot-f", 200)]:
            _add_slot_and_account(c, name, "acct-" + name[-1])
            _add_proxy(c, "proxy-" + name[-1])
        # Put all three through warming→active→cooling at different times.
        for name, t_start in [("d", 10), ("e", 5), ("f", 20)]:
            sched.request_slot_on(c, "acct-" + name, AT + t_start)
            sched.confirm_slot_on(c, "acct-" + name, AT + t_start + 1)
            sched.release_slot_on(c, "acct-" + name, AT + t_start + 2)

    db.write_now(setup)

    # slot-e entered cooling at AT+7 (t_start=5, +2), earliest = longest cooling.
    evicted = db.write_now(lambda c: sched.evict_oldest_cooling_on(c, AT + 100))
    assert evicted == "acct-e"

    conn = db._connect()
    assert _slot_state(conn, "slot-e") == "idle"
    # Other two still cooling.
    assert _slot_state(conn, "slot-d") == "cooling"
    assert _slot_state(conn, "slot-f") == "cooling"


# 5. Invariant: proxy_pool.state='in_use' iff public_slots.state IN (warming/active/cooling).
def test_invariant_proxy_in_use_iff_slot_bound(db):
    def setup(c):
        _add_slot_and_account(c, "slot-g", "acct-g")
        _add_proxy(c, "proxy-g")

    db.write_now(setup)

    def _check_invariant(c):
        # All in_use proxies must have a slot in warming/active/cooling.
        orphan_proxies = c.execute(
            "SELECT p.proxy_id FROM proxy_pool p"
            " LEFT JOIN accounts a ON a.account_id = p.account_id"
            " LEFT JOIN public_slots s ON s.slot_id = a.slot_id"
            " WHERE p.state = 'in_use'"
            "   AND (s.state IS NULL OR s.state NOT IN ('warming','active','cooling'))"
        ).fetchall()
        assert orphan_proxies == [], f"orphan in_use proxies: {orphan_proxies}"

        # All available proxies must not have an active slot binding.
        orphan_slots = c.execute(
            "SELECT p.proxy_id FROM proxy_pool p"
            " JOIN accounts a ON a.account_id = p.account_id"
            " JOIN public_slots s ON s.slot_id = a.slot_id"
            " WHERE p.state = 'available'"
            "   AND s.state IN ('warming','active','cooling')"
        ).fetchall()
        assert orphan_slots == [], f"available proxy with bound slot: {orphan_slots}"

    # Check invariant at every transition point.
    db.write_now(lambda c: sched.request_slot_on(c, "acct-g", AT + 1))
    db.read_now(_check_invariant)

    db.write_now(lambda c: sched.confirm_slot_on(c, "acct-g", AT + 2))
    db.read_now(_check_invariant)

    db.write_now(lambda c: sched.release_slot_on(c, "acct-g", AT + 3))
    db.read_now(_check_invariant)

    db.write_now(lambda c: sched.evict_cooling_on(c, "acct-g", AT + 4))
    db.read_now(_check_invariant)


# Edge: evict_oldest_cooling_on returns None when nothing is cooling.
def test_evict_oldest_cooling_on_returns_none_when_empty(db):
    result = db.write_now(lambda c: sched.evict_oldest_cooling_on(c, AT))
    assert result is None


# Edge: wrong-state transitions raise ValueError.
def test_wrong_state_raises(db):
    def setup(c):
        _add_slot_and_account(c, "slot-h", "acct-h")
        _add_proxy(c, "proxy-h")

    db.write_now(setup)

    with pytest.raises(ValueError, match="wrong_slot_state"):
        db.write_now(lambda c: sched.confirm_slot_on(c, "acct-h", AT + 1))

    with pytest.raises(ValueError, match="wrong_slot_state"):
        db.write_now(lambda c: sched.release_slot_on(c, "acct-h", AT + 1))


# Edge: unknown account raises ValueError.
def test_unknown_account_raises(db):
    with pytest.raises(ValueError, match="account_not_found"):
        db.write_now(lambda c: sched.request_slot_on(c, "ghost", AT))
