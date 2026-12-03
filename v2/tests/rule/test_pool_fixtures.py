"""池子测试的共用夹具。

放这里而不是 conftest.py：conftest 不在本项的改动范围内（文件所有权）。
这些都是普通函数，不是 pytest 夹具，直接 import 用。
"""
import json

from chatshare import ids

NOW = 1_790_000_000
DAY = 86400


def make_user(db, user_id="u_pool00000000000001", email=None):
    with db.write() as conn:
        conn.execute(
            "INSERT INTO users(user_id, email, password_hash, created_at) VALUES (?,?,?,?)",
            (user_id, email or f"{user_id}@example.com", "x", NOW),
        )
    return user_id


def ensure_user(db, user_id):
    """用到哪个用户就建哪个，重复调用不报错。"""
    with db.read() as conn:
        if conn.execute("SELECT 1 FROM users WHERE user_id=?", (user_id,)).fetchone() is None:
            make_user(db, user_id)
    return user_id


def ensure_offer(db, offer_id="plus-3-30d", *, tier="plus", vehicle=3, days=30):
    """下单要用到商品，先建一个。"""
    with db.write() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO offers(offer_id, tier, vehicle, days, price_minor)"
            " VALUES (?,?,?,?,100)", (offer_id, tier, vehicle, days))
    return offer_id


def make_entitlement(db, *, user_id, tier="plus", vehicle=3, ends_at=None,
                     entitlement_id=None, state="active"):
    entitlement_id = entitlement_id or ids.entitlement_id()
    with db.write() as conn:
        conn.execute(
            "INSERT INTO entitlements(entitlement_id, user_id, tier, vehicle, starts_at, ends_at,"
            " state, created_at) VALUES (?,?,?,?,?,?,?,?)",
            (entitlement_id, user_id, tier, vehicle, NOW, ends_at or NOW + 30 * DAY, state, NOW),
        )
    return entitlement_id


def make_account(db, *, account_id, plan="plus", lifecycle="normal", health="normal",
                 egress_id=None, url=None, reason="", since=None, downgrade_at=0,
                 cooldown_until=0, created_at=None):
    """直接造一个「已经可以分配」的号，或者按需要造一个指定的状态。"""
    created_at = NOW if created_at is None else created_at
    with db.write() as conn:
        if egress_id is not None:
            conn.execute(
                "INSERT OR IGNORE INTO egress(egress_id, url, label, max_accounts) VALUES (?,?,?,3)",
                (egress_id, url or f"http://{egress_id}", "测试出口"),
            )
        conn.execute(
            "INSERT INTO accounts(account_id, plan_type, status, egress_id, fingerprint, created_at)"
            " VALUES (?,?,?,?,?,?)",
            (account_id, plan, lifecycle, egress_id,
             json.dumps({"user-agent": "test"}), created_at),
        )
        conn.execute(
            "INSERT INTO state_cards(account_id, status, reason, cooldown_until, since, downgrade_at,"
            " updated_at) VALUES (?,?,?,?,?,?,?)",
            (account_id, health, reason, cooldown_until, NOW if since is None else since,
             downgrade_at, NOW),
        )
    return account_id


def card_of(db, account_id):
    with db.read() as conn:
        return dict(conn.execute(
            "SELECT * FROM state_cards WHERE account_id=?", (account_id,)).fetchone())


def lifecycle_of(db, account_id):
    with db.read() as conn:
        return conn.execute(
            "SELECT status FROM accounts WHERE account_id=?", (account_id,)).fetchone()[0]


def rows(db, sql, args=()):
    with db.read() as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


def ops_queue(db, kind=None):
    if kind:
        return rows(db, "SELECT * FROM ops_queue WHERE kind=? ORDER BY id", (kind,))
    return rows(db, "SELECT * FROM ops_queue ORDER BY id")


def fault(db, account_id, reason="上游封禁", since=None):
    with db.write() as conn:
        conn.execute(
            "UPDATE state_cards SET status='fault', reason=?, cooldown_until=0, since=?, downgrade_at=0"
            " WHERE account_id=?",
            (reason, NOW if since is None else since, account_id),
        )
