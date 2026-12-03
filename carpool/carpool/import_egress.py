"""把出口和号的绑定关系收进来（从 `tools/export_v2_egress.py` 的 stdout）。

    ssh v2 'python3 tools/export_v2_egress.py' \\
        | sudo docker exec -i carpool python -m carpool.import_egress

**出口是号的一部分。** 一个号能不能进聊天，取决于它从哪个 IP 出网：会话和
Cloudflare 的清关凭据都是按来源绑的。所以「搬号」这件事的完整含义是
「凭据 + 出口 + 用户代理」，少一样，上游看到的就是一个陌生来源，回一个
「未登录」的包——而症状出现在**用户点进聊天的那一刻**。

这个导入器是幂等的：出口按 id upsert（url 变了就更新），绑定关系直接覆盖。
出口 URL 里带代理口令，所以它只从 stdin 进来、只写进库，**不打屏、不进日志**。
"""
from __future__ import annotations

import argparse
import json
import sys

from . import clock
from .config import settings
from .db import Db

# V2 的出口状态 → V3 的。**这张表放在这一侧**（写进 V3 的那一侧），导出那侧
# 原样搬 V2 的词：口径只有一个地方定义，而那是唯一会被写进库的地方。
STATE_MAP = {"healthy": "active", "down": "paused", "probing": "paused",
             "active": "active", "paused": "paused", "off": "off"}


def apply_to(db: Db, payload: dict, log=print) -> dict:
    egress_rows = payload.get("egress") or []
    bindings = payload.get("bindings") or {}
    counts = {"egress_new": 0, "egress_updated": 0, "bound": 0, "missing": 0}

    def job(conn) -> dict:
        at = clock.now()
        for item in egress_rows:
            egress_id = str(item["egress_id"])
            # 认不出的状态按 paused：一个来路不明的出口不该被拿去做新号的出口。
            state = STATE_MAP.get(str(item.get("state") or ""), "paused")
            existing = conn.execute("SELECT url FROM egress WHERE egress_id=?",
                                    (egress_id,)).fetchone()
            if existing is None:
                conn.execute("""INSERT INTO egress(egress_id, url, label, max_accounts,
                                                   state, created_at, note)
                                VALUES (?,?,?,?,?,?,'imported from v2')""",
                             (egress_id, str(item.get("url") or ""),
                              str(item.get("label") or ""),
                              int(item.get("max_accounts") or 3), state, at))
                counts["egress_new"] += 1
            else:
                if str(existing["url"]) != str(item.get("url") or ""):
                    conn.execute("UPDATE egress SET url=? WHERE egress_id=?",
                                 (str(item.get("url") or ""), egress_id))
                    counts["egress_updated"] += 1
                conn.execute("UPDATE egress SET label=?, max_accounts=?, state=?"
                             " WHERE egress_id=?",
                             (str(item.get("label") or ""),
                              int(item.get("max_accounts") or 3), state, egress_id))

        for account_id, egress_id in bindings.items():
            # 库里没有的号**跳过并报数**：V2 有 39 个号，搬过来的是一部分，
            # 给不存在的号写绑定会撞外键。
            known = conn.execute("SELECT 1 FROM accounts WHERE account_id=?",
                                 (account_id,)).fetchone()
            if known is None:
                counts["missing"] += 1
                continue
            conn.execute("UPDATE accounts SET egress_id=? WHERE account_id=?",
                         (egress_id, account_id))
            counts["bound"] += 1
        return counts

    result = db.write_now(job)
    log(f"出口：新增 {result['egress_new']}，更新 {result['egress_updated']}；"
        f"绑定 {result['bound']} 个号；库里没有、跳过 {result['missing']} 个")
    return result


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="导入出口与号的绑定关系（stdin）")
    parser.add_argument("--db", default=settings.db_path)
    args = parser.parse_args(argv)

    raw = sys.stdin.read()
    if not raw.strip():
        print("stdin 是空的：接上 tools/export_v2_egress.py 的输出", file=sys.stderr)
        return 2
    payload = json.loads(raw)

    db = Db(args.db)
    apply_to(db, payload)
    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
