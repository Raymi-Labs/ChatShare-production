"""一次导入**一把**采下来的号（一个号一份凭据的数组，从 stdin）。

    python3 tools/session_export.py <导出的文件> \\
        | ssh ovh 'sudo docker exec -i carpool python -m carpool.import_sessions'

为什么要有「一次一把」这条路：运营手上的凭据是**成批**来的（浏览器导出一次
就是十几个），而一个一个 pipe 进去意味着十几次手工、以及十几次手工里必然
有一次把某个号漏掉——而漏掉的后果是那个号留在停用状态，没人知道为什么。

每条记录的形状和被 `import_account` 接受的完全一样
（`account_id` / `session_token_v2` / `access_token` / `jar` / `user_agent` /
`originator`），档位由记录自己的 `tier` 决定（缺省 plus）。**打印的东西里没有
凭据**：号、档位、版本，长度都不打。

**这条入口已停用。** 所有记录都会被拒绝、不写库，命令以非零退出码结束并指向
`/console/imports` 的验证向导；保留它只是为了让旧脚本得到明确的错误，而不是
一个看起来成功、实际没导入任何号的结果。
"""
from __future__ import annotations

import argparse
import json
import sys

from .config import settings
from .db import Db
from .import_account import CredentialRejected, put_record


def import_all(db: Db, records: list[dict], log=print) -> dict:
    counts = {"imported": 0, "skipped": 0}
    for record in records:
        account_id = str(record.get("account_id") or "").strip()
        if not account_id or not str(record.get("session_token_v2") or ""):
            # 没有号 id 或者没有会话令牌的记录一律跳过并**报出来**：一份没有
            # 会话令牌的「凭据」导进去只会让那个号看起来是配好的。
            counts["skipped"] += 1
            log(f"  跳过一条：{'没有 account_id' if not account_id else '没有会话令牌'}")
            continue
        tier = str(record.get("tier") or "plus").lower()
        if tier not in ("free", "plus", "pro"):
            tier = "plus"
        purpose = "free" if tier == "free" else "paid"
        try:
            version = db.write_now(lambda conn, r=record, t=tier, p=purpose: put_record(
                conn, r, tier=t, purpose=p, egress=str(record.get("egress") or "")))
        except CredentialRejected as exc:
            # **一条坏的不该拖垮整批。** 运营一次导十几条，因为其中一条缺 UA
            # 就全部回滚，等于让他一条一条试。
            counts["skipped"] += 1
            log(f"  跳过一条：{str(exc).splitlines()[0]}")
            continue
        counts["imported"] += 1
        log(f"  号 {account_id[:8]}… 档位 {tier}，凭据版本 {version}")
    return counts


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="一次导入一把采下来的号")
    parser.add_argument("--path", default="-", help="凭据数组的 JSON 路径，默认 stdin")
    args = parser.parse_args(argv)

    raw = sys.stdin.read() if args.path == "-" else open(args.path, encoding="utf-8").read()
    payload = json.loads(raw)
    records = payload if isinstance(payload, list) else [payload]

    db = Db(settings.db_path)
    db.migrate()
    counts = import_all(db, records)
    print(f"导入 {counts['imported']} 个号，跳过 {counts['skipped']} 条")
    db.close()
    if counts["imported"] == 0:
        # 全被拒不是「成功导入 0 个」：说清楚为什么、下一步去哪，并用退出码
        # 让脚本和人都看得见。旧入口不会再写库，所以这里不能报成功。
        print("没有任何号被写入：旧导入入口已停用。"
              "请使用 /console/imports 完成验证与确认提交。", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
