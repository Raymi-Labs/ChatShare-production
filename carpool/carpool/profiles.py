"""为没有客户端档案的号生成档案（非 VM 号）。

    docker exec carpool python -m carpool.profiles --missing --limit 100
    docker exec carpool python -m carpool.profiles --account <上游号 id>

## 为什么要在业务站做

档案的时区锚点是**出口 IP 的地理**，而出口只有镜像那边用得对（业务站容器
没有 SOCKS）。所以这里问镜像「这个号现在从哪出去」（`POST /internal/probe`），
再拿那个 IP 查一次地理，把结果固化进出口配置。建完之后不再更新——出口变了
是故障，由人处理（见 `carpool/identity.py` 和 docs/V3-IDENTITY.md）。

## 槽位号不在这里建

槽位号的 UA/设备号/屏幕来自 webchat 的导出，只有宿主 worker 拿得到。这里
看到 `slot_id` 就跳过，worker 在导出时写入档案。
"""
from __future__ import annotations

import argparse
import asyncio
import json

from . import audit, clock, geo, identity, mirror
from .db import Db, one


def _row_on(conn, account_id: str):
    return one(conn, """
        SELECT a.account_id, a.egress_id, a.slot_id, a.client_profile,
               e.exit_ip AS egress_exit_ip, e.timezone AS egress_timezone
        FROM accounts a LEFT JOIN egress e ON e.egress_id = a.egress_id
        WHERE a.account_id=?""", account_id)


def _save_on(conn, account_id: str, profile: identity.Profile,
             egress_id: str, exit_ip: str, timezone: str, actor: str,
             at: int) -> None:
    conn.execute(
        """UPDATE accounts SET client_profile=?, client_profile_at=?,
                               client_egress_id=?, fingerprint=?,
                               serving_revision=serving_revision+1
           WHERE account_id=?""",
        (profile.as_json(), at, egress_id or "", profile.fingerprint, account_id))
    if egress_id:
        # 只补空地固化，不覆盖运营已经手填的值。
        conn.execute(
            """UPDATE egress SET exit_ip=CASE WHEN exit_ip='' THEN ? ELSE exit_ip END,
                                 timezone=CASE WHEN timezone='' THEN ? ELSE timezone END,
                                 probed_at=CASE WHEN timezone='' THEN ? ELSE probed_at END
               WHERE egress_id=?""",
            (exit_ip, timezone, at, egress_id))
    audit.record_on(conn, actor, audit.ACCOUNT_STATE, account_id,
                    f"客户端档案 {profile.fingerprint} / {profile.timezone}", at)


async def ensure_one(db: Db, account_id: str, *, actor: str = "profiles",
                     probe=None, lookup=None) -> dict:
    """为一个号建档。返回 `{"account_id", "status", ...}`。

    `probe` / `lookup` 可注入，测试不连网络。
    """
    probe = probe or mirror.probe
    lookup = lookup or geo.lookup
    row = db.read_now(lambda c: _row_on(c, account_id))
    if row is None:
        return {"account_id": account_id, "status": "missing"}
    if row["client_profile"]:
        return {"account_id": account_id, "status": "present"}
    if row["slot_id"]:
        return {"account_id": account_id, "status": "slot_pending"}

    exit_ip = str(row["egress_exit_ip"] or "")
    timezone = str(row["egress_timezone"] or "")
    if not exit_ip or not timezone:
        # 探一次：出口 IP 是漂移检测的锚点，时区是身份的锚点；缺哪个补哪个。
        probed = await probe(account_id)
        if not probed:
            return {"account_id": account_id, "status": "probe_failed"}
        exit_ip = exit_ip or str(probed.get("exit_ip") or "")
        if not timezone:
            found = lookup(exit_ip) if exit_ip else None
            if found is None:
                return {"account_id": account_id, "status": "geo_failed",
                        "exit_ip": exit_ip}
            timezone = str(found["timezone"])

    jar = db.read_now(lambda c: one(
        c, "SELECT jar FROM account_credentials WHERE account_id=?"
           " ORDER BY version DESC LIMIT 1", account_id))
    device = ""
    if jar is not None:
        try:
            device = str((json.loads(jar["jar"] or "{}") or {}).get("oai-did") or "")
        except ValueError:
            device = ""

    profile = identity.virtual_profile(account_id, timezone, device_id=device)
    at = clock.now()
    db.write_now(lambda c: _save_on(
        c, account_id, profile, str(row["egress_id"] or ""), exit_ip,
        timezone, actor, at))
    return {"account_id": account_id, "status": "created",
            "fingerprint": profile.fingerprint, "timezone": timezone}


async def ensure_missing(db: Db, limit: int = 100) -> list[dict]:
    rows = db.read_now(lambda c: c.execute(
        """SELECT account_id FROM accounts
           WHERE client_profile='' AND status='active'
           ORDER BY created_at LIMIT ?""", (limit,)).fetchall())
    out = []
    for row in rows:
        out.append(await ensure_one(db, str(row["account_id"])))
    return out


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="生成号池客户端档案")
    parser.add_argument("--db", default="")
    parser.add_argument("--account", default="")
    parser.add_argument("--missing", action="store_true")
    parser.add_argument("--limit", type=int, default=100)
    args = parser.parse_args(argv)

    from .config import settings
    db = Db(args.db or settings.db_path)
    db.migrate()
    if args.account:
        results = [asyncio.run(ensure_one(db, args.account))]
    elif args.missing:
        results = asyncio.run(ensure_missing(db, args.limit))
    else:
        parser.error("要 --account 或 --missing")
        return 2
    created = sum(1 for item in results if item["status"] == "created")
    for item in results:
        print(f"{item['account_id'][:12]}… {item['status']}"
              + (f" {item.get('fingerprint', '')} {item.get('timezone', '')}".rstrip()
                 if item["status"] == "created" else ""))
    print(f"共 {len(results)} 个，新建 {created} 个档案")
    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(__import__("sys").argv[1:]))
