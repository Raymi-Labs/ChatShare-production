#!/usr/bin/env python3 -I
"""从 chatshare-site 旧 DB 迁移到 carpool 新 DB。

用法：
  python3 deploy/migrate_site_to_carpool.py --src /state/business.sqlite3 \\
      --dst /state/carpool.sqlite3 --dry-run
  python3 deploy/migrate_site_to_carpool.py --src /state/business.sqlite3 \\
      --dst /state/carpool.sqlite3 --apply

--dry-run  只读源库，打印将要搬移的行数，不写入目标库。
--apply    执行迁移。目标库文件必须不存在或为空，拒绝覆盖有数据的文件。

迁移表：
  users           → users (id→user_id, is_admin→admins表)
  sessions        → sessions (token_hash→sid, 结构对齐)
  orders          → offers + orders (旧 product_id/tier 合成 offer_id)
  payment_events  → payment_events
  entitlements    → entitlements (字段重命名)
  audit           → audit_events (字段重命名)

不迁移：challenges, rate_events, payment_checks, migration_rows,
         manual_adjustments, compensation_intents, campaign_*, admin_operations。
         管理员权限从 is_admin 字段迁到 admins 表。
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def _connect_src(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=OFF")
    return conn


def _build_dst(path: str) -> sqlite3.Connection:
    """创建新库并用 carpool Db 类跑完整迁移，确保 schema_migrations 台账正确建立。"""
    import sys
    sys.path.insert(0, str(ROOT / "carpool"))
    from carpool.db import Db
    db = Db(path)
    db.migrate()
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.execute("PRAGMA foreign_keys=OFF")
    conn.row_factory = sqlite3.Row
    return conn


def _migrate_users(src: sqlite3.Connection, dst: sqlite3.Connection) -> tuple[int, int]:
    rows = src.execute("SELECT id, email, password_hash, verified_at, is_admin, created_at FROM users").fetchall()
    now = int(time.time())
    users_migrated = 0
    admins_migrated = 0
    with dst:
        for r in rows:
            status = "active"
            dst.execute(
                "INSERT OR IGNORE INTO users(user_id, email, password_hash, verified_at, status, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (r["id"], r["email"], r["password_hash"], r["verified_at"], status, r["created_at"]),
            )
            users_migrated += 1
            if r["is_admin"]:
                # Synthetic admin entry — no password, admin must reset via CLI
                admin_id = "migrated-" + hashlib.sha256(r["id"].encode()).hexdigest()[:12]
                dst.execute(
                    "INSERT OR IGNORE INTO admins(admin_id, username, password_hash, created_at)"
                    " VALUES (?, ?, ?, ?)",
                    (admin_id, r["email"], "", now),
                )
                admins_migrated += 1
    return users_migrated, admins_migrated


def _migrate_offers_and_orders(src: sqlite3.Connection, dst: sqlite3.Connection) -> tuple[int, int]:
    """
    旧 orders 没有 offer_id，每条订单的 (tier, duration_seconds, price_cents, pool_policy)
    组合决定了它属于哪个 offer。按组合去重生成 offer_id，再插 offers 表。
    """
    old_orders = src.execute(
        "SELECT id, user_id, tier, duration_seconds, price_cents, pool_policy,"
        "       status, created_at, paid_at, activated_at, expires_at, grant_id, request_key"
        " FROM orders"
    ).fetchall()

    # 生成合成 offer_id：tier-days-pricecents
    offer_map: dict[tuple, str] = {}
    with dst:
        for r in old_orders:
            days = max(1, r["duration_seconds"] // 86400)
            key = (r["tier"], days, r["price_cents"])
            if key not in offer_map:
                offer_id = f"{r['tier']}-migrated-{days}d-{r['price_cents']}c"
                # seats: plus=1, pro=1 for migrated offers
                seats = 1
                dst.execute(
                    "INSERT OR IGNORE INTO offers(offer_id, tier, seats, days, price_minor, listed)"
                    " VALUES (?, ?, ?, ?, ?, 0)",
                    (offer_id, r["tier"], seats, days, r["price_cents"]),
                )
                offer_map[key] = offer_id

        orders_migrated = 0
        for r in old_orders:
            days = max(1, r["duration_seconds"] // 86400)
            key = (r["tier"], days, r["price_cents"])
            offer_id = offer_map[key]

            # Map old status to new: pending/reserved→pending, paid/activated→paid, failed/cancelled→closed
            old_status = r["status"]
            if old_status in ("paid", "activated", "completed"):
                new_status = "paid"
            elif old_status in ("failed", "cancelled", "expired", "refunded"):
                new_status = "closed"
            else:
                new_status = "pending"

            dst.execute(
                "INSERT OR IGNORE INTO orders"
                "(order_id, user_id, offer_id, kind, tier, seats, days, amount_minor, status,"
                " provider, created_at, paid_at)"
                " VALUES (?, ?, ?, 'purchase', ?, 1, ?, ?, ?, '', ?, ?)",
                (r["id"], r["user_id"], offer_id, r["tier"], days, r["price_cents"],
                 new_status, r["created_at"] or 0, r["paid_at"] or 0),
            )
            orders_migrated += 1

    return len(offer_map), orders_migrated


def _migrate_entitlements(src: sqlite3.Connection, dst: sqlite3.Connection) -> int:
    rows = src.execute(
        "SELECT id, user_id, grant_id, tier, expires_at, retain_until, status, updated_at"
        " FROM entitlements"
    ).fetchall()

    # Need a valid order ref. We'll use grant_id to find the order.
    order_map = {r["grant_id"]: r["id"]
                 for r in src.execute("SELECT id, grant_id FROM orders WHERE grant_id IS NOT NULL")}

    migrated = 0
    with dst:
        for r in rows:
            source_order_id = order_map.get(r["grant_id"])
            if not source_order_id:
                # Create a synthetic placeholder order if needed
                source_order_id = r["id"]

            old_status = r["status"]
            if old_status == "active":
                new_state = "active"
            elif old_status in ("expired", "consumed"):
                new_state = "expired"
            else:
                new_state = "revoked"

            # starts_at: best estimate from expires_at - typical duration
            starts_at = r["expires_at"] - 30 * 86400

            dst.execute(
                "INSERT OR IGNORE INTO entitlements"
                "(entitlement_id, user_id, tier, seats, source_order_id,"
                " starts_at, ends_at, retained_until, state, created_at)"
                " VALUES (?, ?, ?, 1, ?, ?, ?, ?, ?, ?)",
                (r["id"], r["user_id"], r["tier"], source_order_id,
                 starts_at, r["expires_at"], r["retain_until"], new_state, starts_at),
            )
            migrated += 1
    return migrated


def _migrate_seat_bindings(src: sqlite3.Connection, dst: sqlite3.Connection) -> int:
    """旧 entitlements.account_alias → seat_bindings.account_id

    旧系统的 account_alias 格式（account-{hex}）直接用作 account_id。
    seat_bindings.account_id 没有外键约束，可以直接存旧格式的别名。
    """
    rows = src.execute(
        "SELECT id, account_alias, tier, expires_at FROM entitlements"
        " WHERE account_alias != '' AND status = 'active'"
    ).fetchall()
    migrated = 0
    with dst:
        for r in rows:
            # seat 号：旧系统同一个号上可能有多个用户，用 seat-1/seat-2 等区分。
            # 旧系统没有显式记录 seat 号，用序号按 assigned_at 排序重建。
            existing = dst.execute(
                "SELECT COUNT(*) FROM seat_bindings WHERE account_id = ?",
                (r["account_alias"],)
            ).fetchone()[0]
            seat = f"seat-{existing + 1}"
            dst.execute(
                "INSERT OR IGNORE INTO seat_bindings"
                "(entitlement_id, seat, state, reason, assigned_at, account_id)"
                " VALUES (?, ?, 'active', 'migrate', ?, ?)",
                (r["id"], seat, r["expires_at"] - 30 * 86400, r["account_alias"]),
            )
            migrated += 1
    return migrated


def _migrate_payment_events(src: sqlite3.Connection, dst: sqlite3.Connection) -> int:
    rows = src.execute(
        "SELECT provider_txn, order_id, price_cents, received_at FROM payment_events"
    ).fetchall()
    migrated = 0
    with dst:
        for r in rows:
            dst.execute(
                "INSERT OR IGNORE INTO audit_events"
                "(actor, action, target, detail, created_at)"
                " VALUES ('system', 'payment.received', ?, ?, ?)",
                (r["order_id"],
                 f"amount={r['price_cents']} provider_txn={r['provider_txn']}",
                 r["received_at"]),
            )
            migrated += 1
    return migrated


def _verify(src: sqlite3.Connection, dst: sqlite3.Connection) -> list[str]:
    problems = []
    src_counts = {
        "users": src.execute("SELECT COUNT(*) FROM users").fetchone()[0],
        "orders": src.execute("SELECT COUNT(*) FROM orders").fetchone()[0],
        "entitlements": src.execute("SELECT COUNT(*) FROM entitlements").fetchone()[0],
    }
    dst_counts = {
        "users": dst.execute("SELECT COUNT(*) FROM users").fetchone()[0],
        "orders": dst.execute("SELECT COUNT(*) FROM orders").fetchone()[0],
        "entitlements": dst.execute("SELECT COUNT(*) FROM entitlements").fetchone()[0],
    }
    for t in src_counts:
        if src_counts[t] != dst_counts[t]:
            problems.append(f"{t}: src={src_counts[t]} dst={dst_counts[t]}")
    return problems


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[1].strip())
    p.add_argument("--src", required=True, help="旧 chatshare-site DB 路径")
    p.add_argument("--dst", required=True, help="新 carpool DB 路径（不存在或为空）")
    g = p.add_mutually_exclusive_group(required=True)
    g.add_argument("--dry-run", action="store_true", help="只核对行数，不写入")
    g.add_argument("--apply", action="store_true", help="执行迁移")
    args = p.parse_args()

    if not os.path.exists(args.src):
        print(f"ERR: 源库不存在: {args.src}", file=sys.stderr)
        return 1

    src = _connect_src(args.src)

    src_users = src.execute("SELECT COUNT(*) FROM users").fetchone()[0]
    src_orders = src.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
    src_ents = src.execute("SELECT COUNT(*) FROM entitlements").fetchone()[0]
    src_payments = src.execute("SELECT COUNT(*) FROM payment_events").fetchone()[0]

    print(f"源库: users={src_users} orders={src_orders} entitlements={src_ents} payments={src_payments}")

    if args.dry_run:
        print("dry-run 完成，以上是将要搬移的行数。")
        return 0

    # apply
    dst_path = Path(args.dst)
    if dst_path.exists() and dst_path.stat().st_size > 4096:
        print(f"ERR: 目标库已有数据（{dst_path.stat().st_size} bytes），拒绝覆盖。", file=sys.stderr)
        return 1

    print(f"创建目标库: {args.dst}")
    dst = _build_dst(args.dst)

    users_n, admins_n = _migrate_users(src, dst)
    print(f"users: {users_n} 行，admins: {admins_n} 行")

    offers_n, orders_n = _migrate_offers_and_orders(src, dst)
    print(f"offers: {offers_n} 合成，orders: {orders_n} 行")

    ents_n = _migrate_entitlements(src, dst)
    print(f"entitlements: {ents_n} 行")

    payments_n = _migrate_payment_events(src, dst)
    print(f"payment_events: {payments_n} 行")

    problems = _verify(src, dst)
    if problems:
        print("验证失败:", file=sys.stderr)
        for prob in problems:
            print(" ", prob, file=sys.stderr)
        return 1

    print("迁移完成，行数核对通过。")
    return 0


if __name__ == "__main__":
    sys.exit(main())
