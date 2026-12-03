"""把走查要用的会话从库里取出来，写成文件（在容器里跑）。

    docker exec carpool python -m carpool.walk_sessions mix1 mix2 …

**库是权威，文件只是副本。** 容器一重建 `/tmp` 就清空，而 `stage_acceptance`
写下的那些 sid 文件也跟着没了——上一次走查失败就是因为文件是上一轮的（库里
换了新行、文件还是旧的），客户端拿着库里没有的 sid，服务端回登录页，而现象
看起来像「登录坏了」。所以取用之前先对库、再写文件。

## 往外取的时候**别从宿主机拿**

2026-10-15 在同一个坑里又花了四十分钟：文件写在**容器**的 `/tmp/walks`，
而宿主机 `/tmp/walks` 里还躺着一批更早的（同样是上一轮的）。从宿主机 rsync
回来的那几个值，浏览器发出去之后服务端一路回登录页——**现象和「会话坏了」
一模一样**，而真相是那个 sid 早就随着清残渣删掉了。查了半小时 cookie 传输、
nginx、CF，而根因只是一个陈旧的文件。

    # 对：从容器里取（值不落屏）
    docker cp carpool:/tmp/walks /tmp/walks-fresh
    # 然后从宿主机的 /tmp/walks-fresh 里取走

**不要**用宿主机的 `/tmp/walks`：它不是权威，而且它不报错，只会给你一个
看起来很正常的旧值。

标签 → 邮箱的对应就是铺场那一套：`walk-<label>@chatshare.invalid`。
**不打印 sid**（它是凭据），只报哪个标签取到了。
"""
from __future__ import annotations

import argparse
import pathlib
import sys

from .config import settings
from .db import Db

# **写在挂在宿主上的 state 目录里，不写 /tmp。** 每一次 `docker compose up -d
# --build` 都会重建容器，而 `/tmp` 跟着清空——偏偏部署之后正是要重跑走查的时候。
# 2026-10-15 一天里因为这个白折腾了三回（文件没了、走查报「库里的会话失效」）。
# `state/` 是挂上去的，跟着库一起活。
DIR = pathlib.Path("/state/walks")


def export(db: Db, labels: list[str], where: pathlib.Path = DIR) -> int:
    where.mkdir(exist_ok=True)
    taken = 0

    def job(conn):
        nonlocal taken
        for label in labels:
            email = f"walk-{label}@chatshare.invalid"
            row = conn.execute(
                """SELECT s.sid FROM sessions s JOIN users u ON u.user_id = s.user_id
                   WHERE u.email = ? AND s.revoked_at = 0
                   ORDER BY s.created_at DESC LIMIT 1""", (email,)).fetchone()
            if row is None:
                print(f"  {label}: 库里没有可用的会话")
                continue
            path = where / f"{label}.sid"
            path.write_text(str(row["sid"]) + "\n")
            path.chmod(0o644)
            taken += 1
            print(f"  {label}: 取到了")
        return taken

    return db.read_now(job)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="把走查用的会话写成文件")
    parser.add_argument("labels", nargs="+")
    args = parser.parse_args(argv)

    db = Db(settings.db_path)
    taken = export(db, args.labels)
    print(f"写好 {taken} 个会话文件（{DIR}）")
    db.close()
    return 0 if taken else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
