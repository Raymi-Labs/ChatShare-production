#!/bin/bash
# 安装/更新宿主侧的槽位 worker 和中继。
#
#   sudo bash install.sh \
#     --db /opt/carpool/state/carpool.db \
#     --relay-socks socks5://172.20.0.1:11180 \
#     --webchat http://127.0.0.1:8792 \
#     --relay-target 127.0.0.1:11080
#
# `--webchat` 可以重复（一台 VM 一条），第一次运行时会把 webchat 的 Bearer key
# 从终端读进来（不回显）。**已有的 config.json 不会被覆盖**：重装时不带
# `--webchat` 就保留原来的。
#
# 中继：把 docker 网桥地址上的一个端口转到槽位的 SOCKS（宿主回环）。
# 镜像容器因此能和槽位的浏览器走同一条出口。
set -euo pipefail

DIR=/opt/chatshare-slot-worker
HERE=$(cd "$(dirname "$0")" && pwd)
DB=""; RELAY_SOCKS=""; RELAY_TARGET=""; WEBCHAT=()
while [ $# -gt 0 ]; do
  case "$1" in
    --db) DB="$2"; shift 2 ;;
    --relay-socks) RELAY_SOCKS="$2"; shift 2 ;;
    --relay-target) RELAY_TARGET="$2"; shift 2 ;;
    --webchat) WEBCHAT+=("$2"); shift 2 ;;
    *) echo "unknown arg $1" >&2; exit 2 ;;
  esac
done

install -d -m 700 "$DIR"
install -m 755 "$HERE/worker.py" "$DIR/worker.py"

if [ ! -f "$DIR/config.json" ]; then
  [ -n "$DB" ] && [ -n "$RELAY_SOCKS" ] || {
    echo "第一次安装要给 --db 和 --relay-socks" >&2; exit 2; }
  python3 - "$DB" "$RELAY_SOCKS" "${WEBCHAT[@]:-}" <<'PY' > "$DIR/config.json"
import json, sys
db, relay = sys.argv[1], sys.argv[2]
webchat = {}
for item in sys.argv[3:]:
    if item:
        base = item.rstrip('/')
        import getpass
        webchat[base] = getpass.getpass(f"{base} 的 Bearer key（不回显）：")
print(json.dumps({"db": db, "relay_socks": relay, "webchat": webchat}, indent=2))
PY
  chmod 600 "$DIR/config.json"
fi

# 中继单元按配置生成（listen 端口从 relay_socks 里取，target 由 --relay-target
# 指定；缺省 127.0.0.1:11080）。
python3 - "$DIR/config.json" "$RELAY_TARGET" <<'PY' > /etc/systemd/system/chatshare-slot-relay.service
import json, sys
from urllib.parse import urlsplit
config = json.load(open(sys.argv[1]))
socks = urlsplit(config["relay_socks"])
target = sys.argv[2] or "127.0.0.1:11080"
port = socks.port
if not port or not socks.hostname:
    raise SystemExit("relay_socks 必须是 socks5://host:port")
print(f"""[Unit]
Description=ChatShare slot egress relay ({socks.hostname}:{port} -> {target})
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/bin/socat TCP4-LISTEN:{port},bind={socks.hostname},reuseaddr,fork TCP:{target}
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target""")
PY

install -m 644 "$HERE/chatshare-slot-worker.service" /etc/systemd/system/
install -m 644 "$HERE/chatshare-slot-worker.timer" /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now chatshare-slot-relay.service
systemctl enable --now chatshare-slot-worker.timer
systemctl start chatshare-slot-worker.service
echo "已安装。状态：systemctl status chatshare-slot-worker.timer chatshare-slot-relay.service"
