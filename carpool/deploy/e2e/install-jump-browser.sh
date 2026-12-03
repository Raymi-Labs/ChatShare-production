#!/usr/bin/env bash
# 在跳板上装一个按需使用的 headless 浏览器（给 `run_e2e.py --browser jump`）。
#
#   ssh -i /tmp/jumpkey root@155.103.118.155 'bash -s' < deploy/e2e/install-jump-browser.sh
#
# 为什么是 Chrome 的官方 deb：Ubuntu 24.04 的 `chromium-browser` 是个 snap 壳，
# 没有 snapd 的 VPS 上装完也跑不起来（实测过）。这个脚本只装浏览器本身，
# **不常驻**进程、不开 systemd 服务：`run_e2e.py` 每次用的时候拉起、用完杀。
set -euo pipefail

USER_NAME="${E2E_JUMP_USER:-e2e}"
PROFILE_DIR="${E2E_JUMP_PROFILE:-/var/lib/e2e}"

if [[ "$(uname -m)" != "x86_64" ]]; then
    echo "这个脚本只处理 amd64；当前是 $(uname -m)" >&2
    exit 1
fi

if ! command -v google-chrome >/dev/null 2>&1; then
    install -d -m 0755 /etc/apt/keyrings
    curl -fsSL https://dl.google.com/linux/linux_signing_key.pub \
        | gpg --dearmor -o /etc/apt/keyrings/google-chrome.gpg
    cat >/etc/apt/sources.list.d/google-chrome.list <<'EOF'
deb [arch=amd64 signed-by=/etc/apt/keyrings/google-chrome.gpg] https://dl.google.com/linux/chrome/deb/ stable main
EOF
    apt-get update -y
    DEBIAN_FRONTEND=noninteractive apt-get install -y google-chrome-stable
fi

if ! id "$USER_NAME" >/dev/null 2>&1; then
    useradd --create-home --shell /usr/sbin/nologin "$USER_NAME"
fi

install -d -m 0755 -o "$USER_NAME" -g "$USER_NAME" "$PROFILE_DIR"
echo "ok: $(google-chrome --version) / user=$USER_NAME / profile=$PROFILE_DIR"
