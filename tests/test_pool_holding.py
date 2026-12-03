"""Seat-level retention: the 「保留中」 state, which a pure function cannot express.

``tests/test_pool_retention.py`` pins the numeric half of ``ALGORITHM_POOL.md``
§5.1 -- ``retention_days(sub_days) = min(floor(sub_days / 7), 15)``. Its own
docstring names the half it has to leave out, because it needs the seat table:

* §2 (seat state machine) + invariant 4 -- ``holding`` is skippable: at a retention
  of 0 the edge is ``active -> released`` with no intermediate state;
* invariant 3, renewal half -- after a renewal the retention is recomputed from
  the new subscription period, and decision 8 extends that period from the
  original expiry date.

This file is that half, and the rest of what §8 asks of the seat table:

* invariant 2 -- a seat inside its retention window still occupies capacity and is
  not offered to a new user;
* invariant 4 -- a 1-day subscription goes straight from live to released;
* invariant 3 -- the retention is a **derived** value: recomputed on every
  decision from the period that just ended, never stored, never accumulated;
* decision 6 / §5.1 -- the 15-day cap is the seat's promise too: a year-long period
  must not leave the account unsellable for the bare ``floor(365 / 7) = 52`` days;
* decision 7 -- 到期后服务停止、数据保留、可续费回到**原账号**.

``now`` is passed explicitly everywhere and the rows carry real windows
(``created_at -> expires_at``), so nothing here depends on wall-clock time.

Construction: orders are written directly as rows, the same minimal construction
``tests/test_seed_lifecycle.py`` uses -- the checkout path is not this item's
object.
"""
from __future__ import annotations

import sqlite3
from unittest.mock import patch

import pytest
from test_memory_fixture_support import prepared_memory_off

import utils.globals as _globals
import utils.store as _store
from utils.seed_lifecycle import (
    LifecycleDenied,
    freeze_expired_seeds,
    freeze_if_expired,
    route_seed,
)
from utils.store import StoreError


def _holding_until(seed, now=None):
    """Resolve the derived end-of-retention query, or fail the calling test.

    Deferred on purpose, the same convention ``tests/test_pool_retention.py`` uses
    for ``retention_days``: a missing implementation must be a red test rather
    than a collection error that takes the whole session down with it.
    """
    from utils import seed_lifecycle

    fn = getattr(seed_lifecycle, "holding_until", None)
    if fn is None:
        pytest.fail(
            "utils.seed_lifecycle.holding_until is not implemented yet. "
            "It is the derived 保留期结束时刻 (expiry + retention_days(period)), "
            "the value behind 「数据保留至 X 日」 (INTERFACE_DESIGN §1.2 state 9)."
        )
    return fn(seed, now=now)

# Deterministic timestamps. Everything below is expressed relative to NOW.
NOW = 1_700_000_000
DAY = 86400

# The plan ids are the shipped SKUs (utils/plans.py). The window length is set on
# the row, not read from the plan: §5.1's table includes periods (90 / 105 / 365
# days) that no SKU sells yet, and the cap has to be exercised on the row shape the
# formula actually receives.
SHARED_MONTHLY = "plus-shared-1m"
SOLO_MONTHLY = "plus-solo-1m"
DAILY = "plus-shared-1d"


@pytest.fixture()
def db(tmp_path):
    """Redirect store to a fresh temp DB; yield a connection factory for setup."""
    db_path = str(tmp_path / "test.db")
    seed_map_orig = dict(_globals.seed_map)
    _globals.seed_map.clear()

    with patch.object(_store, "_db_path", return_value=db_path):
        _store._INITIALIZED = False
        _store.init_db()

        def _conn():
            c = sqlite3.connect(db_path, timeout=5, isolation_level=None)
            c.execute("PRAGMA journal_mode=WAL")
            return c

        yield _conn

    _globals.seed_map.clear()
    _globals.seed_map.update(seed_map_orig)
    _store._INITIALIZED = False


# ---------------------------------------------------------------------------
# Row builders (columns match init_db's schema; rows are read by index)
# ---------------------------------------------------------------------------

def _user(conn, seed, status="active", current_account="", plan_type="plus"):
    conn.execute(
        "INSERT OR REPLACE INTO users "
        "(seed, plan_type, current_account, status, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?)",
        (seed, plan_type, current_account, status, NOW - 200 * DAY, NOW - 200 * DAY),
    )


def _auth(conn, seed, email, status="active"):
    conn.execute(
        "INSERT OR REPLACE INTO user_auth "
        "(email, seed, status, created_at, updated_at) VALUES (?,?,?,?,?)",
        (email, seed, status, NOW - 200 * DAY, NOW - 200 * DAY),
    )


def _account(conn, token, plan_type="plus", status="healthy"):
    conn.execute(
        "INSERT OR REPLACE INTO accounts "
        "(token, plan_type, status, created_at, updated_at) VALUES (?,?,?,?,?)",
        (token, plan_type, status, NOW - 200 * DAY, NOW - 200 * DAY),
    )
    if status == "healthy":
        prepared_memory_off(token, now=NOW, conn=conn)


def _period(conn, email, plan_id, *, days, lapsed_days, order_id=None):
    """One paid order covering a real ``days``-long window that ended ``lapsed_days`` ago.

    ``lapsed_days`` may be negative (a live period) or fractional.
    """
    expires = NOW - int(round(lapsed_days * DAY))
    created = expires - days * DAY
    conn.execute(
        "INSERT OR REPLACE INTO orders "
        "(order_id, email, tier_id, amount, status, expires_at, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        (order_id or f"ord_{email}_{plan_id}_{days}_{lapsed_days}", email, plan_id,
         "1000", "paid", expires, created, NOW - 1),
    )
    return expires


def _row(conn, seed):
    row = conn.execute(
        "SELECT status, current_account, plan_type FROM users WHERE seed=?", (seed,)
    ).fetchone()
    return None if row is None else {
        "status": row[0], "current_account": row[1], "plan_type": row[2]}


def _subscriber(conn, seed, account="", plan_id=SHARED_MONTHLY, *, days=30, lapsed_days=-1):
    """A registered Seed with one paid period; ``lapsed_days`` decides live vs ended."""
    email = f"{seed}@example.test"
    _user(conn, seed, status="frozen", current_account=account)
    _auth(conn, seed, email)
    _period(conn, email, plan_id, days=days, lapsed_days=lapsed_days)
    return email


# ---------------------------------------------------------------------------
# 1. 保留中：服务停止、数据保留、绑定留着
# ---------------------------------------------------------------------------

def test_a_lapsed_seat_inside_its_retention_window_is_holding(db):
    """30-day period -> 4 days of retention (§5.1): one day after expiry, held."""
    conn = db()
    _user(conn, "held", status="active", current_account="acct")
    _auth(conn, "held", "held@example.test")
    _period(conn, "held@example.test", SHARED_MONTHLY, days=30, lapsed_days=1)
    conn.execute("INSERT INTO conversations(conv_id, seed, account) VALUES ('kept','held','acct')")
    conn.close()

    assert freeze_if_expired("held", now=NOW) == "holding"

    conn2 = db()
    row = _row(conn2, "held")
    conversations = [r[0] for r in conn2.execute(
        "SELECT conv_id FROM conversations WHERE seed='held'").fetchall()]
    conn2.close()
    assert row["status"] == "holding"
    # 数据保留：绑定与历史原样留着，用户续费后还在同一个账号上（决策 7）
    assert row["current_account"] == "acct"
    assert row["plan_type"] == "plus"
    assert conversations == ["kept"]
    # 内存快照与库一致（_publish 的契约）
    assert _globals.seed_map["held"]["status"] == "holding"
    assert _globals.seed_map["held"]["token"] == "acct"


def test_a_holding_seat_stops_serving(db):
    """保留中 = 服务停止：分配被拒，且拒绝不改写状态。"""
    conn = db()
    _account(conn, "acct")
    _user(conn, "held", status="active", current_account="acct")
    _auth(conn, "held", "held@example.test")
    _period(conn, "held@example.test", SHARED_MONTHLY, days=30, lapsed_days=1)
    conn.close()

    assert freeze_if_expired("held", now=NOW) == "holding"
    with pytest.raises(LifecycleDenied) as denial:
        route_seed("held", 1, now=NOW)
    assert denial.value.reason == "no_entitlement"

    conn2 = db()
    assert _row(conn2, "held")["status"] == "holding"
    conn2.close()


def test_the_seat_is_released_once_the_retention_window_has_ended(db):
    """Same rows, five days after expiry: the 4-day window is over -> released."""
    conn = db()
    _user(conn, "lapsed", status="active", current_account="acct")
    _auth(conn, "lapsed", "lapsed@example.test")
    _period(conn, "lapsed@example.test", SHARED_MONTHLY, days=30, lapsed_days=5)
    conn.close()

    assert freeze_if_expired("lapsed", now=NOW) == "frozen"

    conn2 = db()
    row = _row(conn2, "lapsed")
    conn2.close()
    # 释放不改写绑定：历史仍然可达（模块 docstring 的第二条不变量）
    assert row["status"] == "frozen"
    assert row["current_account"] == "acct"


def test_a_one_day_subscription_has_no_holding_state(db):
    """Invariant 4: 保留期为 0 时 生效 → 已释放 直接相连。"""
    conn = db()
    _user(conn, "daily", status="active", current_account="acct")
    _auth(conn, "daily", "daily@example.test")
    _period(conn, "daily@example.test", DAILY, days=1, lapsed_days=0.25)
    conn.close()

    assert freeze_if_expired("daily", now=NOW) == "frozen"
    # 没有保留态就没有「保留至 X 日」这句话（INTERFACE_DESIGN §1.2 状态 9 的前置）
    assert _holding_until("daily", now=NOW) == 0

    conn2 = db()
    assert _row(conn2, "daily")["status"] == "frozen"
    conn2.close()


@pytest.mark.parametrize("lapsed_days,expected", [(14, "holding"), (16, "frozen")])
def test_the_fifteen_day_cap_bounds_a_year_long_period(db, lapsed_days, expected):
    """§5.1 G3 at the seat: a 365-day period holds for 15 days, not floor(365/7)=52.

    Uncapped, a yearly subscriber's seat would sit unsellable for nearly two
    months. 14 days after expiry the seat is still theirs; 16 days after, it is
    back in the pool.
    """
    conn = db()
    _user(conn, "yearly", status="active", current_account="acct")
    _auth(conn, "yearly", "yearly@example.test")
    _period(conn, "yearly@example.test", SHARED_MONTHLY, days=365, lapsed_days=lapsed_days)
    conn.close()

    assert freeze_if_expired("yearly", now=NOW) == expected


# ---------------------------------------------------------------------------
# 2. 派生值：按「刚结束的那一期」重算，不累积（不变量 3）
# ---------------------------------------------------------------------------

def test_the_newest_ended_period_decides_the_retention(db):
    """Invariant 3, seat half: the number belongs to the period that just ended.

    A long period that ended long ago must not lengthen -- and must not be summed
    with -- the short period that just ended. Here the newest period is 7 days
    (1 day of retention); an accumulation or a max() over the customer's history
    would report 4 (the 30-day period) or 5 (the sum).
    """
    conn = db()
    _user(conn, "seat", status="active", current_account="acct")
    _auth(conn, "seat", "seat@example.test")
    _period(conn, "seat@example.test", SHARED_MONTHLY, days=30, lapsed_days=40,
            order_id="ord_old")
    newest_expiry = _period(conn, "seat@example.test", SHARED_MONTHLY, days=7,
                            lapsed_days=0.5, order_id="ord_new")
    conn.close()

    assert freeze_if_expired("seat", now=NOW) == "holding"
    assert _holding_until("seat", now=NOW) == newest_expiry + 1 * DAY

    # 半期之后（保留期已过，而老那一期的 4 天早已用光）
    assert freeze_if_expired("seat", now=NOW + DAY) == "frozen"


def test_holding_until_is_derived_and_reported_for_the_user_copy(db):
    """The value behind 「数据保留至 X 日」: expiry + retention, never stored."""
    conn = db()
    _user(conn, "live", status="active", current_account="acct")
    _auth(conn, "live", "live@example.test")
    expiry = _period(conn, "live@example.test", SHARED_MONTHLY, days=30, lapsed_days=1)
    conn.close()

    assert _holding_until("live", now=NOW) == expiry + 3 * DAY
    # 还在生效的席位没有保留期可言
    assert _holding_until("live", now=NOW - 2 * DAY) == 0


def test_a_retention_lookup_failure_is_explicit(db, monkeypatch):
    """「没有保留期」与「读不到保留期」必须可分，与 ``active_orders`` 同口径。"""
    def unavailable():
        raise sqlite3.OperationalError('synthetic connection detail')

    monkeypatch.setattr(_store, "_connect", unavailable)
    with pytest.raises(StoreError):
        _holding_until("held", now=NOW)


# ---------------------------------------------------------------------------
# 3. 保留期内的席位占容量，不参与新分配（不变量 2）
# ---------------------------------------------------------------------------

def test_a_holding_seat_still_occupies_shared_capacity(db):
    """Invariant 2, shared: the seat is reserved for the returning user.

    The holder has not been swept (status is still ``active``): the criterion is
    the derived retention, not the stored status.
    """
    conn = db()
    _account(conn, "acct")
    _user(conn, "held", status="active", current_account="acct")
    _auth(conn, "held", "held@example.test")
    _period(conn, "held@example.test", SHARED_MONTHLY, days=30, lapsed_days=1)
    _subscriber(conn, "newcomer")
    conn.close()

    with pytest.raises(LifecycleDenied) as denial:
        route_seed("newcomer", 1, now=NOW)
    assert denial.value.reason == "capacity_exceeded"


def test_a_legacy_frozen_row_still_occupies_while_derived_holding(db):
    """The pre-holding implementation's cached status cannot release a reserved seat."""
    conn = db()
    _account(conn, "acct")
    _user(conn, "held", status="frozen", current_account="acct")
    _auth(conn, "held", "held@example.test")
    _period(conn, "held@example.test", SHARED_MONTHLY, days=30, lapsed_days=1)
    _subscriber(conn, "newcomer")
    conn.close()

    with pytest.raises(LifecycleDenied) as denial:
        route_seed("newcomer", 1, now=NOW)
    assert denial.value.reason == "capacity_exceeded"


def test_the_reserved_seat_returns_to_the_pool_when_the_retention_ends(db):
    """The same refusal expires on its own -- no sweep has to run for it."""
    conn = db()
    _account(conn, "acct")
    _user(conn, "held", status="active", current_account="acct")
    _auth(conn, "held", "held@example.test")
    _period(conn, "held@example.test", SHARED_MONTHLY, days=30, lapsed_days=5)
    _subscriber(conn, "newcomer")
    conn.close()

    assert route_seed("newcomer", 1, now=NOW) == "acct"
    conn2 = db()
    # 释放只是「不再占用」，绑定不被改写
    assert _row(conn2, "held")["current_account"] == "acct"
    conn2.close()


def test_a_holding_solo_seat_keeps_the_account_reserved(db):
    """Invariant 2, exclusivity: a held solo seat still owns the account.

    The density comes from the period that just ended, not from live entitlement --
    otherwise the reservation would silently downgrade to "shared" the moment it
    lapsed, and a second user would be admitted onto a solo customer's account.
    """
    conn = db()
    _account(conn, "acct")
    _user(conn, "held", status="holding", current_account="acct")
    _auth(conn, "held", "held@example.test")
    _period(conn, "held@example.test", SOLO_MONTHLY, days=30, lapsed_days=1)
    _subscriber(conn, "newcomer")
    conn.close()

    with pytest.raises(LifecycleDenied) as denial:
        route_seed("newcomer", 2, now=NOW)
    assert denial.value.reason == "exclusive_conflict"


def test_renewal_from_holding_returns_the_original_account(db):
    """Decision 7: 保留期内的席位可续费恢复到原账号（会话因此还在）。"""
    conn = db()
    _account(conn, "acct")
    _user(conn, "held", status="active", current_account="acct")
    _auth(conn, "held", "held@example.test")
    _period(conn, "held@example.test", SHARED_MONTHLY, days=30, lapsed_days=1)
    conn.close()
    assert freeze_if_expired("held", now=NOW) == "holding"

    conn2 = db()
    _period(conn2, "held@example.test", SHARED_MONTHLY, days=30, lapsed_days=-1,
            order_id="ord_renewal")
    conn2.close()

    assert route_seed("held", 1, now=NOW) == "acct"
    conn3 = db()
    row = _row(conn3, "held")
    conn3.close()
    assert row["status"] == "active"
    assert row["current_account"] == "acct"
    assert _holding_until("held", now=NOW) == 0


def test_retention_after_stacked_renewal_uses_only_the_new_period(db):
    """Invariant 3: advance purchase waiting time does not accumulate into retention."""
    conn = db()
    email = "early@example.test"
    _user(conn, "early", status="active", current_account="acct")
    _auth(conn, "early", email)
    original_expiry = _period(
        conn, email, SHARED_MONTHLY, days=30, lapsed_days=-10, order_id="ord_original")
    renewal_expiry = original_expiry + 30 * DAY
    conn.execute(
        "INSERT INTO orders "
        "(order_id, email, tier_id, amount, status, expires_at, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?)",
        ("ord_renewal", email, SHARED_MONTHLY, "1000", "paid", renewal_expiry,
         NOW, NOW),
    )
    conn.close()

    after_renewal = renewal_expiry + DAY
    assert freeze_if_expired("early", now=after_renewal) == "holding"
    assert _holding_until("early", now=after_renewal) == renewal_expiry + 3 * DAY


# ---------------------------------------------------------------------------
# 4. 后台扫描：保留中也要落到席位表上
# ---------------------------------------------------------------------------

def test_the_sweep_moves_a_lapsed_seat_to_holding(db):
    """The stored status follows the derived state; the sweep is what writes it."""
    conn = db()
    _user(conn, "held", status="active", current_account="acct")
    _auth(conn, "held", "held@example.test")
    _period(conn, "held@example.test", SHARED_MONTHLY, days=30, lapsed_days=1)
    conn.close()
    _globals.seed_map["held"] = {"token": "acct", "conversations": []}

    result = freeze_expired_seeds(now=NOW)

    assert result["checked"] == 1 and result["errors"] == 0
    # 汇总只有三个键；「frozen」数的是本轮被移出服务的席位，保留中与已释放都在内
    assert result["frozen"] == 1
    conn2 = db()
    assert _row(conn2, "held")["status"] == "holding"
    conn2.close()
    assert _globals.seed_map["held"]["status"] == "holding"


def test_a_later_sweep_releases_the_seat_it_held(db):
    """保留中 → 已释放：同一个入口，晚一点的时间。"""
    conn = db()
    _user(conn, "held", status="active", current_account="acct")
    _auth(conn, "held", "held@example.test")
    _period(conn, "held@example.test", SHARED_MONTHLY, days=30, lapsed_days=1)
    conn.execute("INSERT INTO conversations(conv_id, seed, account) VALUES ('kept','held','acct')")
    conn.close()

    assert freeze_if_expired("held", now=NOW) == "holding"
    assert freeze_if_expired("held", now=NOW + 5 * DAY) == "frozen"

    conn2 = db()
    kept = conn2.execute(
        "SELECT count(*) FROM conversations WHERE seed='held'").fetchone()[0]
    conn2.close()
    assert kept == 1
