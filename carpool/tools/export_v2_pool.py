"""把一个号从 V2 号池导出成导入器认的那份记录。

跑在**有 V2 那个库的机器上**（198），输出到 stdout，直接接进导入器：

    python3 tools/export_v2_pool.py <account_id> \\
        | ssh ovh 'sudo docker exec -i carpool python -m carpool.import_account --tier pro'

凭据只经过这条管道：V2 的库 -> stdout -> 导入器的 stdin。**不落第二个文件、不打屏、
不进日志**；除了账号 id 和「形状对不对」，它什么都不打印。

## 两件值得写下来的事

**会话令牌原样搬（保留 `sess-` 前缀）。** V3 那边 `config.session_cookies` 自己剥前缀、
自己按 `|||` 拆成 `.0`/`.1`——那是「凭据长什么样」的口径，导出这一侧不替它做决定。
实测过：这个号的会话 cookie 在上游就是 `.0`/`.1` 两个，整段塞进裸名字里是一段上游
读不了的令牌，而症状是「未登录」而不是报错。

**丢掉 V2 自己按对话种的那批 cookie。** `conv_key_<id>` / `history_off_<id>` 是 V2 给
**它自己的**那些对话做的标记。搬到 V3 之后那些对话不在，留着只是让新系统带着一堆
解释不了的 cookie 出网。身份类的（session、`__cf*`、`oai-*`、`_account`、`_uasid`
等）照搬，**一个字节不改**——给一个稳定使用的号换指纹本身就是风险动作。

## 只导出**没退休**的那一版凭据

V2 的凭据是版本化的（`retired_at`），一次轮换留下好几行。取 `retired_at IS NULL` 的那份，
和 V2 自己出网时读的是同一份（`chatshare.upstream.credentials.read_credentials`）。
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys

DEFAULT_DB = "/opt/chatshare-v2/data/chatshare.db"

# V2 按对话种的 cookie。见模块文档。
DROP_PREFIXES = ("conv_key_", "history_off_")


def export(db_path: str, account_id: str) -> dict:
    """一个号的一份记录。凭据值只在返回的 dict 里，不打印。"""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        account = conn.execute(
            "SELECT account_id, plan_type, status, fingerprint FROM accounts"
            " WHERE account_id=?", (account_id,)).fetchone()
        if account is None:
            raise SystemExit(f"V2 池子里没有 {account_id}")
        credentials = {row["kind"]: row["secret"] for row in conn.execute(
            # **`IS NULL`, not `= 0`.** The column is nullable and the running
            # system writes NULL for "still current"; `= 0` matches nothing, and
            # the export then looks like an account with no credentials rather
            # than like a query that got the convention wrong.
            "SELECT kind, secret FROM account_credentials"
            " WHERE account_id=? AND retired_at IS NULL", (account_id,))}
    finally:
        conn.close()

    fingerprint = json.loads(account["fingerprint"] or "{}")
    jar = json.loads(credentials.get("jar") or "{}")
    kept = {name: value for name, value in jar.items()
            if not name.startswith(DROP_PREFIXES)}

    return {
        "account_id": account["account_id"],
        "plan_type": account["plan_type"],
        "session_token_v2": credentials.get("sess") or "",
        "jar": kept,
        "user_agent": fingerprint.get("user-agent") or "",
        # 出网时上游要看的头。V2 存的是采集时那个值，猜不得。
        "originator": "chatgpt.com",
        "fingerprint": fingerprint.get("impersonate") or "",
        "access_token": "",
        "_dropped": len(jar) - len(kept),
    }


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="从 V2 号池导出一个号")
    parser.add_argument("account_id")
    parser.add_argument("--db", default=DEFAULT_DB)
    parser.add_argument("--summary", action="store_true",
                        help="只打摘要，不输出凭据（用来先看一眼形状）")
    args = parser.parse_args(argv)

    record = export(args.db, args.account_id)
    dropped = record.pop("_dropped")
    if args.summary:
        print(json.dumps({k: (f"<{len(v)} chars>" if k in ("session_token_v2",)
                             else f"<{len(v)} cookies>" if k == "jar"
                             else ("<set>" if v else "<empty>"))
                          for k, v in record.items()}, ensure_ascii=False))
        return 0

    json.dump(record, sys.stdout)
    print(f"\n[export] {record['account_id']} plan={record['plan_type']} "
          f"jar={len(record['jar'])} dropped={dropped} "
          f"sess={'yes' if record['session_token_v2'] else 'NO'} "
          f"ua={'yes' if record['user_agent'] else 'NO'} "
          f"impersonate={record['fingerprint'] or '-'}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
