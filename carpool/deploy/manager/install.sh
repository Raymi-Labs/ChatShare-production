#!/bin/sh
# Install only the management command. Never starts or modifies application containers.
set -eu
if [ "$(id -u)" -ne 0 ]; then
  echo '请使用 sudo 运行安装器。' >&2
  exit 1
fi
command -v python3 >/dev/null
command -v docker >/dev/null
docker compose version >/dev/null
script_dir=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
python3 "$script_dir/install_cli.py" "$@"
