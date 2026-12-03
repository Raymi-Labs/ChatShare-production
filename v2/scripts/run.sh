#!/usr/bin/env bash
# 应用启动入口。容器和本机都用它起服务，只有这里知道两个应用各自怎么起。
#
#   scripts/run.sh site   主站       chatshare.site.app:create_app          :8000
#   scripts/run.sh chat   聊天域     chatshare.site.routes_chat:create_chat_app  :8001
#
# 端口写死在这里，不从环境变量读：.env 的变量名以 chatshare/config.py 为准，
# 多一个部署侧变量就多一处会和代码对不上的地方。要改端口，nginx 和 compose
# 也要一起改，三处本来就得同时改。
#
# ---- 为什么固定单 worker（不传 --workers，uvicorn 默认就是 1）----
#   1. SQLite 只有一个写者，写锁是进程内的（chatshare/db.py 的 `_write_lock`）。
#   2. 闸口的**在途计数是进程内存**（chatshare/upstream/gate.py），它管着
#      「同一个用户在一个号上最多同时几条生成」。多 worker 等于每个 worker
#      各自记一份：上限被放大成 worker 数那么多倍，同一个号会被并发放行多次。
#      这是语义错误，不是性能取舍。（冷却状态不在此列 —— 它在库里的状态卡上，
#      每个请求现读，所以多进程读到的冷却是一致的。）
# 这条理由在 deploy/README.md 里也写着，改这里之前先读那一段。
set -euo pipefail

role="${1:-}"
case "$role" in
    site) port=8000; app="chatshare.site.app:create_app" ;;
    chat) port=8001; app="chatshare.site.routes_chat:create_chat_app" ;;
    *)    echo "usage: $0 site|chat" >&2; exit 2 ;;
esac

# 从仓库根目录起，`chatshare` 才是可导入的包。
cd "$(dirname "$0")/.."

# --forwarded-allow-ips=* 的理由：nginx 在宿主机上，连的是 compose 发布的端口，
# 容器看到的对端是 docker 网桥网关，不是 127.0.0.1 —— 而 uvicorn 默认只信
# 127.0.0.1，于是它会把所有请求都当成来自网桥，request.client.host 全站同一个值
# （登录失败限流、重置密码限流按来源分桶，这样就全挤在一个桶里）。
# 信这个头在这里是安全的：nginx 侧用 `proxy_set_header X-Forwarded-For $remote_addr`
# **覆盖**这个头（见 deploy/nginx-chat.conf 的说明），客户端自己带的值到不了应用；
# 而 8000/8001 只发布在宿主机回环上，只有本机 nginx 能连。
#
# exec：让 uvicorn 直接成为容器里的 1 号进程。docker stop 发的 SIGTERM 才会到它手里，
# 走它自己的优雅退出（停止接新请求、等的连接结束），而不是被 bash 挡下来等 SIGKILL。
exec python -m uvicorn --factory "$app" \
    --host 0.0.0.0 --port "$port" \
    --proxy-headers --forwarded-allow-ips='*'
