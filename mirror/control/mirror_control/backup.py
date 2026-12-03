"""每日备份与恢复演练。

## 备份在哪、留多久

**同一台机器的另一个目录**（`/opt/mirror-backups`，容器里是 `/backups`），
保留 14 天。这个选择的代价是明确的：机器本身没了，备份跟着一起没。
换来的是一天一次、不用凭据、不用网络、出错方式只有一种的备份——
而异地备份要配一套凭据和一个传输，那套东西本身会坏。

真要异地，把那个目录 rsync 到别处即可（这是目录而不是一个文件包的理由：
大小可控、可以只传增量、出问题时看得见里面是什么）。

## 用 SQLite 自己的备份 API，不用 cp

`cp` 一个正在被写的 WAL 库，拿到的是**某一刻的碎片**——它可能缺最新的
事务，也可能拿到一个需要对应 `-wal` 文件才能打开的库。这一步必须用
`Connection.backup()`：它在一个读事务里把页面搬过去，拿到的是一个
自洽的库，而且**不阻塞写**（这正是它存在的意义）。

## 恢复演练是备份的一部分

**从没恢复过的备份不算备份。** 所以 `--drill` 会把最新那份**打开、对账**：
按同一快照的 manifest 核对 SHA-256 和表计数，再检查完整性、外键和业务读取。
快照由独立 .db 和 .manifest.json 两个文件组成，恢复时一并保留。
旧备份缺少 manifest 会拒绝通过，不再与持续变化的线上数据库模糊比较。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path



KEEP_DAYS = 14


def _stamp(at: datetime | None = None) -> str:
    moment = at or datetime.now(timezone.utc)
    return moment.strftime("%Y%m%d-%H%M%S")


def backup_to(source: str | Path, directory: str | Path,
              keep: int = KEEP_DAYS) -> Path:
    """把 `source` 备份进 `directory`，返回那份文件的路径。顺手清理旧的。"""
    directory = Path(directory)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / f"mirror-{_stamp()}.db"

    target.touch(mode=0o600, exist_ok=False)
    src = sqlite3.connect(f"file:{Path(source).resolve()}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(str(target))
        try:
            src.backup(dst)          # 见模块文档
            # **备份文件必须自洽到能单独拿走。** 源库是 WAL 模式，而备份 API
            # 会把页头一起搬过去，于是目标文件也标着 WAL——下一次有人打开它
            # （演练就会）时会在旁边生成 `-wal` / `-shm`。那三个文件一旦被
            # 分开对待（最朴素的恢复就是「复制那一个 .db」），拿到的是一个
            # 缺了最新事务的库。转成 DELETE 之后它就真的是**一个文件**。
            # 实测过：不转的话 /opt/mirror-backups 里会一直躺着两个 -wal/-shm。
            dst.execute("PRAGMA journal_mode=DELETE")
        finally:
            dst.close()
    finally:
        src.close()

    manifest = {"file": target.name, "sha256": _digest(target), "counts": _counts(target)}
    manifest_path=target.with_suffix(".manifest.json")
    manifest_path.touch(mode=0o600, exist_ok=False)
    manifest_path.write_text(json.dumps(manifest, sort_keys=True))
    _prune(directory, keep)
    return target


def _prune(directory: Path, keep: int) -> list[Path]:
    """只留最近 `keep` 份。**按文件名排序**（名字里就是时间戳）。"""
    found = sorted(directory.glob("mirror-*.db"))
    removed = found[:-keep] if keep > 0 else []
    for path in removed:
        path.unlink(missing_ok=True)
        path.with_suffix('.manifest.json').unlink(missing_ok=True)
        # 顺手清掉旧备份的 `-wal` / `-shm`。它们只在有人用**旧的**方式打开
        # 备份时才会生成（现在的备份是 DELETE 模式，不会再造新的），
        # 但留着比清掉危险：一个 0 字节的 `-wal` 会让「这个文件缺东西」这种
        # 疑问多出一个来源。返回的列表仍然只有 .db，调用方按它计数。
        for side in (f"{path}-wal", f"{path}-shm"):
            Path(side).unlink(missing_ok=True)
    return removed


def _counts(path: str | Path) -> dict[str, int]:
    """每张表有多少行。演练的对账就是比这个。"""
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        names = [row[0] for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
            " AND name NOT LIKE 'sqlite_%'").fetchall()]
        return {name: int(conn.execute(
            f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]) for name in names}
    finally:
        conn.close()


def _digest(path: Path) -> str:
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def drill(source: str | Path, directory: str | Path) -> tuple[bool, str]:
    """核验最新快照及隔离业务读取。source 保留以兼容原 CLI。"""
    found = sorted(Path(directory).glob("mirror-*.db"))
    if not found:
        return False, f"{directory} 里没有备份"
    newest = found[-1]
    try:
        manifest = json.loads(newest.with_suffix(".manifest.json").read_text())
        if manifest.get("file") != newest.name or manifest.get("sha256") != _digest(newest):
            return False, "备份快照校验失败"
        theirs = _counts(newest)
        if theirs != manifest.get("counts"):
            return False, "备份行数不符合快照清单"
        with sqlite3.connect(f"file:{newest}?mode=ro", uri=True) as restored:
            restored.row_factory = sqlite3.Row
            if [r[0] for r in restored.execute("PRAGMA integrity_check")] != ["ok"]:
                return False, "备份完整性检查失败"
            if restored.execute("PRAGMA foreign_key_check").fetchall():
                return False, "备份外键检查失败"
            # Run the same read model as a restored dashboard, against this
            # isolated snapshot. No comparison to the changing live database.
            from . import access
            for grant in restored.execute("SELECT client_id,grant_id FROM access_grants LIMIT 100"):
                access.get_on(restored,grant['client_id'],grant['grant_id'])
    except (OSError, ValueError, sqlite3.DatabaseError, KeyError):
        return False, "最新的备份打不开或缺少有效快照清单"
    return True, (f"{newest.name}：{len(theirs)} 张表，"
                  f"账号 {theirs.get('accounts', 0)}，授权 {theirs.get('access_grants', 0)}，"
                  f"任务 {theirs.get('pb_tasks', 0)}")


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="备份业务库，或者演练恢复")
    parser.add_argument("--db", required=True)
    parser.add_argument("--dir", default="/backups")
    parser.add_argument("--keep", type=int, default=KEEP_DAYS)
    parser.add_argument("--drill", action="store_true",
                        help="不备份，只把最新那份打开并对账")
    args = parser.parse_args(argv)

    if args.drill:
        ok, note = drill(args.db, args.dir)
        print(("恢复演练通过：" if ok else "恢复演练**失败**：") + note)
        return 0 if ok else 1

    target = backup_to(args.db, args.dir, args.keep)
    print(f"已备份到 {target}（{target.stat().st_size // 1024} KB）")
    ok, note = drill(args.db, args.dir)
    print(("恢复演练通过：" if ok else "恢复演练**失败**：") + note)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
