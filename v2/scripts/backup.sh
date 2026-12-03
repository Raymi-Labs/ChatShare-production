#!/usr/bin/env bash
# 数据库备份。
#
# 用 SQLite 自己的**在线备份 API**，不用 cp：库跑在 WAL 模式下，直接拷
# chatshare.db 会漏掉还在 WAL 里没落盘的事务 —— 拷出来是一个「看起来完好」的旧库，
# 这种备份比没有备份更危险。备份 API 由 SQLite 保证一次拿到一致快照，
# 而且不需要停服务（方案 1.6）。
#
# 快照在应用容器里生成（Python 标准库自带 sqlite3，宿主机不需要装任何东西），
# 经 stdout 交到宿主机落盘 —— 因此不必为了备份再多挂一个卷。
#
# 用法：
#   scripts/backup.sh [输出目录]        # 默认 ./backups
#
# 每天跑一次，例如 cron（时间随你，避开交易高峰）：
#   30 4 * * * cd /opt/chatshare && bash scripts/backup.sh >> logs/backup.log 2>&1
#
# 容器没在跑时这个脚本会直接失败 —— 这是有意的：它要的正是运行中那个库的
# 一致快照，而不是一个来路不明的文件。
set -euo pipefail

cd "$(dirname "$0")/.."
out_dir="${1:-./backups}"
retain_days=7
stamp="$(date -u +%Y%m%dT%H%M%SZ)"
target="$out_dir/chatshare-$stamp.db"

mkdir -p "$out_dir"

docker compose exec -T site python - <<'PY' > "$target"
import os, sqlite3, sys, tempfile

src_path = os.path.join(os.environ.get("CHATSHARE_DATA_DIR", "/app/data"), "chatshare.db")
tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
tmp.close()

src = sqlite3.connect(src_path)
dst = sqlite3.connect(tmp.name)
src.backup(dst)
src.close()
dst.close()

with open(tmp.name, "rb") as fh:
    while chunk := fh.read(1 << 20):
        sys.stdout.buffer.write(chunk)
os.unlink(tmp.name)
PY

# 校验文件头。一个被截断的备份「看起来是成功的」，这一步专门拦它。
magic="$(head -c 16 "$target")"
if [[ "$magic" != "SQLite format 3"* ]]; then
    echo "备份文件头不对，已删除：$target" >&2
    rm -f "$target"
    exit 1
fi

# 清理超过保留期的备份（默认 7 天）。
find "$out_dir" -maxdepth 1 -name 'chatshare-*.db' -mtime "+$retain_days" -delete

echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) 备份完成 $target（$(du -h "$target" | cut -f1)）"
echo "提示：备份要另存一份到这台机器之外（方案 1.6 的备份要求里写着）。"
