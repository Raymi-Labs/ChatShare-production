"""管理员账号的命令行入口：建第一个、重置密码、停用。

**后台里没有这些按钮。** 第一批管理员不可能由后台授予；重置密码如果能在
后台做，那就等于任何拿到一次后台会话的人都能自己续命。命令行是一条干净的路：

    docker exec -it carpool python -m carpool.grant_admin --list
    docker exec -it carpool python -m carpool.grant_admin --username boss
    docker exec -it carpool python -m carpool.grant_admin --username boss --disable
    docker exec -it carpool python -m carpool.grant_admin --username boss --enable

密码从**终端**读（`getpass`，不回显）；不是终端时从 stdin 读一行——
那是自动化路径，用它的人自己负责别把它写进 shell 历史。

它放在**包里**（不在 `tools/`）：Dockerfile 只 `COPY carpool/`，
而 `tools/` 是开发机上的东西。一个上线时用得到的命令必须在镜像里。

打印的只有用户名和结果——没有密码、没有 hash。
"""
from __future__ import annotations

import argparse
import getpass
import sys

from . import admins, clock
from .config import settings
from .db import Db


def _read_password() -> str:
    if sys.stdin.isatty():
        return getpass.getpass("密码（不回显）：")
    return sys.stdin.readline().rstrip("\n")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="管理员账号：创建 / 重置密码 / 停用")
    parser.add_argument("--username", default="")
    parser.add_argument("--list", action="store_true", help="列出管理员")
    parser.add_argument("--disable", action="store_true", help="停用这个管理员")
    parser.add_argument("--enable", action="store_true", help="重新启用")
    args = parser.parse_args(argv)

    db = Db(settings.db_path)
    db.migrate()

    if args.list:
        rows = db.read_now(lambda c: c.execute(
            "SELECT username, status, created_at, last_login_at FROM admins"
            " ORDER BY created_at").fetchall())
        for row in rows:
            last = row["last_login_at"] or 0
            print(f"{row['username']}\t{row['status']}\t最近登录 {last}")
        print(f"共 {len(rows)} 个。")
        db.close()
        return 0

    if not args.username:
        print("要 --username（或用 --list）。", file=sys.stderr)
        db.close()
        return 2

    existing = db.read_now(lambda c: admins.get_on(c, args.username))
    at = clock.now()

    if args.disable or args.enable:
        if existing is None:
            print("没有这个管理员。", file=sys.stderr)
            db.close()
            return 2
        if args.disable and db.read_now(lambda c: admins.count_on(c)) <= 1:
            # 和原来的「最后一个管理员撤不掉」同一个理由：停掉之后没人进得来，
            # 而恢复要能登进这台机器。
            print("这是最后一个在用的管理员，没有停用。先建另一个。",
                  file=sys.stderr)
            db.close()
            return 3
        db.write_now(lambda c: admins.set_status_on(
            c, existing.admin_id, "disabled" if args.disable else "active", at))
        print(f"已{'停用' if args.disable else '启用'} {args.username}。")
        db.close()
        return 0

    password = _read_password()
    if not password:
        print("密码不能为空。", file=sys.stderr)
        db.close()
        return 2

    try:
        if existing is None:
            db.write_now(lambda c: admins.create_on(c, args.username, password, at))
            print(f"已创建管理员 {args.username}。打开 /admin/login 登录。")
        else:
            db.write_now(lambda c: admins.set_password_on(
                c, existing.admin_id, password, at))
            print(f"已重置 {args.username} 的密码，它原来的会话已全部退出。")
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        db.close()
        return 2

    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
