"""看 v2 库里的健康事件与待办。只读。"""
import sqlite3
import sys
import time

path = sys.argv[1] if len(sys.argv) > 1 else "/data/chatshare.db"
conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
conn.row_factory = sqlite3.Row


def stamp(epoch):
    return time.strftime("%m-%d %H:%M", time.gmtime(epoch)) if epoch else "—"


print("=" * 74)
print("待办队列")
print("=" * 74)
for row in conn.execute("SELECT kind, subject, detail, state, created_at"
                        " FROM ops_queue ORDER BY id"):
    print(f"  [{row['kind']}] {row['subject'][:40]}")
    print(f"      {row['detail'][:150]}")
    print(f"      {stamp(row['created_at'])}  {row['state']}")

print()
print("=" * 74)
print("健康事件（最近的 25 条）")
print("=" * 74)
for row in conn.execute("SELECT account_id, kind, verdict, detail, at"
                        " FROM health_events ORDER BY id DESC LIMIT 25"):
    print(f"  {stamp(row['at'])}  {row['account_id'][:10]}…  {row['kind']:10s}"
          f" {row['verdict']:14s} {row['detail'][:60]}")

print()
print("=" * 74)
print("每个号现在的状态")
print("=" * 74)
for row in conn.execute(
        "SELECT a.account_id, a.plan_type, a.status AS lifecycle, c.status AS health,"
        " c.reason, c.downgrade_at,"
        " (SELECT COUNT(*) FROM seats s WHERE s.account_id=a.account_id AND s.state='active') AS seats"
        " FROM accounts a JOIN state_cards c ON c.account_id=a.account_id"
        " WHERE c.status <> 'normal' OR a.status <> 'normal' ORDER BY c.status, a.account_id"):
    print(f"  {row['account_id'][:10]}…  {row['plan_type']:7s} 生命周期={row['lifecycle']:8s}"
          f" 健康={row['health']:6s} 车上 {row['seats']} 人")
    print(f"      {row['reason'][:110]}")

print()
print("车上有人在坐的号：")
for row in conn.execute(
        "SELECT s.account_id, c.status AS health, e.tier, e.ends_at, u.email"
        " FROM seats s JOIN entitlements e ON e.entitlement_id = s.entitlement_id"
        " JOIN users u ON u.user_id = e.user_id"
        " LEFT JOIN state_cards c ON c.account_id = s.account_id"
        " WHERE s.state='active'"):
    print(f"  {row['account_id'][:10]}…  {row['health']}  {row['tier']}  "
          f"{row['email'][:26]}  到期 {stamp(row['ends_at'])}")
