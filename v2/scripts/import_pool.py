"""把旧系统号池里的号导入 v2。

跑在业务机上，用容器里那份 curl_cffi（版本与 v2 一致）。**账号凭据不离开这台机器。**

三件事分开处理，不混着来：

  1. **出网能用的号**（31 个）：生命周期置正常。它们在旧系统上是 `healthy`、
     正在服务真实流量，旧系统已经验证过；v2 会按自己的节奏重新检查一遍。
  2. **指纹不完整的号**（8 个）：`impersonate` 与 `user-agent` 都缺，`client.request`
     会**直接拒绝出网**。imported 归 imported，但生命周期留 `probing`——它们接不了客，
     不该被当成可分配的号。
  3. **状态是 `unhealthy` 的号**：同样留 `probing`，等 v2 自己检查。

指纹**原样搬，一个字节不改**。方案 3.9 的规矩：「老号不强行改指纹」——
给一个稳定使用的号换指纹本身就是风险动作。导完由 `report` 报出哪些需要人工处理。
"""
from __future__ import annotations

import asyncio
import json
import pathlib
import sqlite3
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from chatshare import clock, config                      # noqa: E402
from chatshare.db import Db                              # noqa: E402
from chatshare.pool import accounts as pool_accounts     # noqa: E402
from chatshare.pool import egress as pool_egress         # noqa: E402
from chatshare.upstream.gate import enter_busy, mark_normal  # noqa: E402

# 出网头白名单里必须有这几样，否则 `client.request` 要么拒绝出网（缺 impersonate），
# 要么发出一个缺胳膊少腿的请求（缺 UA / sec-ch-ua）。
REQUIRED_FOR_TRAFFIC = ("impersonate", "user-agent", "sec-ch-ua")

DEFAULT_EGRESS_LABEL = "从旧系统导入"


def fingerprint_problem(fp: dict) -> str:
    """这份指纹能不能支撑一次出网。返回空串表示能用。"""
    missing = [name for name in REQUIRED_FOR_TRAFFIC if not fp.get(name)]
    if missing:
        return "指纹缺 " + "、".join(missing)
    if not str(fp.get("user-agent", "")).strip():
        return "指纹缺 user-agent"
    return ""


def read_source(path: str):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    proxies = [dict(r) for r in conn.execute(
        "SELECT name, proxy_url FROM proxies WHERE proxy_url <> ''")]
    accts = [dict(r) for r in conn.execute("SELECT * FROM accounts")]
    conn.close()
    return proxies, accts


async def main(source: str, target: str) -> None:
    proxies, rows = read_source(source)
    db = Db(pathlib.Path(target))
    db.migrate()

    # ---- 出口：先把旧库里的代理登记进来 ----
    egress_id_by_url: dict[str, str] = {}
    for item in proxies:
        url = str(item["proxy_url"]).strip()
        if not url:
            continue
        egress_id_by_url[url] = await pool_egress.ensure(
            db, url, label=str(item["name"])[:60] or DEFAULT_EGRESS_LABEL)

    now = clock.now()
    imported = held_back = 0
    held_reasons: list[tuple[str, str]] = []

    for row in rows:
        account_id = str(row["account_id"] or "").strip()
        if not account_id:
            continue
        fp = json.loads(row["fingerprint"] or "{}")
        plan = str(row["plan_type"] or "").strip() or pool_accounts.PLAN_FREE
        if plan not in pool_accounts.PLAN_TYPES:
            held_reasons.append((account_id[:8], f"未知档位 {plan!r}"))
            held_back += 1
            continue

        # 旧的 proxy_url 优先于代理表里的名字：账号自己带的那个才是实际在用的。
        url = str(row["proxy_url"] or "").strip()
        egress_id = egress_id_by_url.get(url)
        if egress_id is None and url:
            egress_id = await pool_egress.ensure(db, url, label=DEFAULT_EGRESS_LABEL)

        # 能不能接客，看三件事：旧系统说它健康、指纹撑得起一次出网、档位认得。
        problem = fingerprint_problem(fp)
        old_healthy = str(row["status"]) == "healthy"
        serve = old_healthy and not problem
        if not serve:
            held_reasons.append(
                (account_id[:8], problem or f"旧状态是 {row['status']}"))

        def job(conn, *, _id=account_id, _plan=plan, _eg=egress_id, _fp=fp,
                _row=row, _serve=serve):
            note = str(_row["note"] or "")[:200]
            # ON CONFLICT 而不是 INSERT OR REPLACE：后者是先删后插，
            # 已经有席位/健康证据指向这个号时会被外键挡住（或者更糟，静默丢掉它们）。
            conn.execute(
                "INSERT INTO accounts"
                "(account_id, plan_type, status, egress_id, fingerprint, note, created_at)"
                " VALUES (?,?,?,?,?,?,?)"
                " ON CONFLICT(account_id) DO UPDATE SET"
                " plan_type=excluded.plan_type, status=excluded.status,"
                " egress_id=excluded.egress_id, fingerprint=excluded.fingerprint,"
                " note=excluded.note",
                (_id, _plan,
                 pool_accounts.LIFECYCLE_NORMAL if _serve else pool_accounts.LIFECYCLE_PROBING,
                 _eg, json.dumps(_fp, ensure_ascii=False), note,
                 int(_row["created_at"] or now)),
            )
            # 凭据：旧库的 `token` 就是上游的会话令牌，v2 里 kind 叫 sess。
            if _row.get("token"):
                conn.execute(
                    "INSERT OR REPLACE INTO account_credentials"
                    "(account_id, version, kind, secret, created_at) VALUES (?,?,?,?,?)",
                    (_id, 1, "sess", str(_row["token"]), now),
                )
            # 状态卡：能接客的写正常，接不了客的写繁忙（并说明为什么）。
            if _serve:
                mark_normal(conn, _id, now)
            else:
                enter_busy(conn, _id, now, 0,
                           problem or "旧系统状态不是健康，待 v2 自己检查",
                           config.settings.busy_upgrade_hours * 3600)

        await db.run_write(job)
        if serve:
            imported += 1
        else:
            held_back += 1

    # ---- 出口重排：旧库有一个出口挂了 10 个号，方案 4.7 的上限是 3 ----
    #
    # 先把「每号每天只搬一次」的节流记录清掉。那条节流是给**生产**用的：
    # 防止号在出口之间来回跳（跳 IP 正是风控要看的信号）。导入时还没有生产流量，
    # 而重排可能一次就要搬同一批号好几轮——不清的话第二轮就被自己的节流挡住，
    # 结果是「出口上限 3」这条规则在导入后不成立。
    def clear_throttle(conn) -> int:
        cur = conn.execute("DELETE FROM health_events WHERE kind=?", (pool_egress.MIGRATION_KIND,))
        return cur.rowcount

    cleared = await db.run_write(clear_throttle)
    moved = await pool_egress.rebalance(db)
    print(f"（清掉了 {cleared} 条迁移节流记录）")

    print(f"导入完成：可接客 {imported} 个，暂不接客 {held_back} 个")
    print(f"出口重排：{len(moved)} 个号换了出口")
    print()
    if held_reasons:
        print(f"暂不接客的 {len(held_reasons)} 个（原因）：")
        for aid, why in held_reasons:
            print(f"  {aid}…  {why}")

    with db.read() as conn:
        print()
        print("落库核对：")
        for table in ("accounts", "account_credentials", "egress", "state_cards"):
            n = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            print(f"  {table}: {n}")
        print("  按档位:", [tuple(r) for r in conn.execute(
            "SELECT plan_type, COUNT(*) FROM accounts GROUP BY plan_type")])
        print("  按生命周期:", [tuple(r) for r in conn.execute(
            "SELECT status, COUNT(*) FROM accounts GROUP BY status")])
        print("  每个出口最多几个号:",
              conn.execute("SELECT MAX(n) FROM (SELECT COUNT(*) n FROM accounts"
                           " WHERE egress_id IS NOT NULL GROUP BY egress_id)").fetchone()[0])
    db.close_all()


if __name__ == "__main__":
    source = sys.argv[1] if len(sys.argv) > 1 else "/data/v2-snapshot.db"
    target = sys.argv[2] if len(sys.argv) > 2 else "/data/chatshare.db"
    asyncio.run(main(source, target))
