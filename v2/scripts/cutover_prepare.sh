#!/usr/bin/env bash
# ============================================================
# v2 切换准备：从一份**最新**的生产快照建出全新的 v2 库。
#
# 为什么每次都要从零重建而不是增量补：
#   迁移的判据（谁是付费用户、到期时间从哪天算）依赖「此刻的老库长什么样」。
#   增量补会把这些判断混在两个不同时刻的快照上，对账就对不上了。
#
# 用法：
#   scripts/cutover_prepare.sh <快照路径> <目标库路径>
#
# 这个脚本**只读老库**。老系统照常服务，切换前可以随时重跑。
# ============================================================
set -euo pipefail

SNAPSHOT="${1:?需要快照路径}"
TARGET="${2:?需要目标库路径}"
IMAGE="${IMAGE:-chat-mirror:local}"
V2_DIR="${V2_DIR:-/opt/chatshare-v2}"

echo "== 1/4 从快照建全新库 =="
rm -f "$TARGET" "$TARGET-wal" "$TARGET-shm" "$TARGET.migration-summary.json"
docker run --rm \
  -v "$V2_DIR:/v2" -v "$(dirname "$SNAPSHOT"):/src" -v "$(dirname "$TARGET"):/out" \
  -w /v2 "$IMAGE" \
  python scripts/migrate_from_v1.py \
    --source "/src/$(basename "$SNAPSHOT")" --target "/out/$(basename "$TARGET")" \
    --old-root /app --fresh --quiet

echo
echo "== 2/4 导入号池（按指纹证据判定谁能接客）=="
docker run --rm \
  -v "$V2_DIR:/v2" -v "$(dirname "$SNAPSHOT"):/src" -v "$(dirname "$TARGET"):/out" \
  -w /v2 "$IMAGE" \
  python scripts/import_pool.py "/src/$(basename "$SNAPSHOT")" "/out/$(basename "$TARGET")" \
  | tail -8

echo
echo "== 3/4 逐用户对账 =="
docker run --rm \
  -v "$V2_DIR:/v2" -v "$(dirname "$SNAPSHOT"):/src" -v "$(dirname "$TARGET"):/out" \
  -w /v2 "$IMAGE" \
  python scripts/reconcile.py \
    --source "/src/$(basename "$SNAPSHOT")" --target "/out/$(basename "$TARGET")" \
    --old-root /app | tail -6

echo
echo "== 4/4 库现状 =="
docker run --rm \
  -v "$V2_DIR:/v2" -v "$(dirname "$TARGET"):/out" \
  -w /v2 "$IMAGE" python scripts/show_db.py "/out/$(basename "$TARGET")" | tail -22

echo
echo "准备完成：$TARGET"
