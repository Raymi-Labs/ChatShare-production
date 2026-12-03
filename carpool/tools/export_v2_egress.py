"""把 V2 号池的**出口绑定**导出成导入器认的那份记录。

跑在**有 V2 那个库的机器上**（198），输出到 stdout，直接接进导入器：

    python3 tools/export_v2_egress.py \\
        | ssh ovh 'sudo docker exec -i carpool python -m carpool.import_egress'

## 为什么这件事非做不可

号不是「一份 cookie」而已：它是**从某个出口 IP 出网**的那份 cookie。Cloudflare 的
清关凭据（`__cf_clearance` 之类）是按 IP 绑的，上游的会话也盯着这个来源。V2 把每个号
绑在一个 SOCKS5 出口上（`egress` 表 + `accounts.egress_id`），凭据就是从那几个出口
挣来的。

V3 第一次导入账号时**只搬了凭据、没搬出口**，于是新系统从 OVH 自己的 IP 出网，
上游一律回「未登录」——25 个号里 23 个看起来是死的，而其实只是出错了门。
症状是「会话已过期」，真机上是付费用户点进聊天看到登录页。

出口 URL 里带着代理的用户名口令，所以：**只走这条管道**（V2 的库 → stdout →
导入器的 stdin），不落第二个文件、不打屏、不进日志。这里打印的只有出口编号、
状态、和绑了几个号。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys

DEFAULT_DB = "/opt/chatshare-v2/data/chatshare.db"

# 状态**原样搬 V2 的词**（healthy/down/probing），翻译成 V3 的口径是导入器那一侧的
# 事：口径只在一个地方定义，而那是唯一会写进新库的地方。


def build(db_path: str) -> dict:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    egress = []
    for row in conn.execute("SELECT * FROM egress"):
        egress.append({
            "egress_id": str(row["egress_id"]),
            "url": str(row["url"] or ""),
            "label": str(row["label"] or ""),
            "max_accounts": int(row["max_accounts"] or 3),
            "state": str(row["state"] or ""),
        })
    bindings = {}
    for row in conn.execute("SELECT account_id, egress_id FROM accounts"
                            " WHERE egress_id IS NOT NULL AND egress_id <> ''"):
        bindings[str(row["account_id"])] = str(row["egress_id"])
    conn.close()
    return {"egress": egress, "bindings": bindings}


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="导出 V2 的出口和号的绑定关系")
    parser.add_argument("--db", default=DEFAULT_DB)
    args = parser.parse_args(argv)

    payload = build(args.db)
    json.dump(payload, sys.stdout, ensure_ascii=False)
    sys.stdout.write("\n")
    print(f"导出了 {len(payload['egress'])} 个出口、{len(payload['bindings'])} 条绑定",
          file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
