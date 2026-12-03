"""把 v2 库的现状打一份人能看的清单。只读。"""
import sqlite3
import sys
import time

path = sys.argv[1] if len(sys.argv) > 1 else "/data/chatshare.db"
conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
conn.row_factory = sqlite3.Row


def count(table):
    return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


def stamp(epoch):
    return time.strftime("%Y-%m-%d %H:%M", time.gmtime(epoch)) if epoch else "—"


print("=" * 70)
print(f"库：{path}")
print("=" * 70)

for table in ("users", "orders", "entitlements", "seats", "conversations",
              "accounts", "egress", "account_credentials", "state_cards",
              "credit_entries", "free_mounts", "offers", "promo_codes"):
    print(f"  {table:24s} {count(table)}")

print()
print("付费用户（权益）：")
for row in conn.execute(
        "SELECT e.entitlement_id, e.tier, e.vehicle, e.ends_at, e.retained_until,"
        " e.home_account_id, e.state, u.email"
        " FROM entitlements e JOIN users u ON u.user_id = e.user_id"
        " ORDER BY e.ends_at DESC"):
    print(f"  {row['email'][:28]:30s} {row['tier']:5s} {row['vehicle']}人车"
          f"  到期 {stamp(row['ends_at'])}  保留到 {stamp(row['retained_until'])}"
          f"  座位号 {(row['home_account_id'] or '—')[:8]}  {row['state']}")

print()
print("号池：")
print("  按档位:", [tuple(r) for r in conn.execute(
    "SELECT plan_type, COUNT(*) FROM accounts GROUP BY plan_type")])
print("  按生命周期:", [tuple(r) for r in conn.execute(
    "SELECT status, COUNT(*) FROM accounts GROUP BY status")])
print("  按健康:", [tuple(r) for r in conn.execute(
    "SELECT status, COUNT(*) FROM state_cards GROUP BY status")])
print("  出口数:", count("egress"), "｜每个出口最多:",
      conn.execute("SELECT MAX(n) FROM (SELECT COUNT(*) n FROM accounts"
                   " WHERE egress_id IS NOT NULL GROUP BY egress_id)").fetchone()[0],
      "个号")

print()
print("暂不接客的号（状态卡繁忙）:")
for row in conn.execute(
        "SELECT account_id, reason FROM state_cards WHERE status <> 'normal' ORDER BY account_id"):
    print(f"  {row['account_id'][:12]}…  {row['reason']}")

print()
print("体验次数：发放总额",
      conn.execute("SELECT COALESCE(SUM(amount),0) FROM credit_entries WHERE amount>0").fetchone()[0],
      "｜用过", conn.execute("SELECT COUNT(*) FROM credit_uses").fetchone()[0], "次")

print()
print("在售商品:", [tuple(r) for r in conn.execute(
    "SELECT COUNT(*), MIN(price_minor), MAX(price_minor) FROM offers WHERE listed=1")])
print("在售最低价的几项:")
for row in conn.execute("SELECT offer_id, tier, vehicle, days, price_minor FROM offers"
                        " WHERE listed=1 ORDER BY price_minor LIMIT 5"):
    print(f"  {row['offer_id']:16s} {row['price_minor']/100:8.2f} 元")
