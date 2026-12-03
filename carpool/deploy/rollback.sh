#!/usr/bin/env bash
# Validate by default. A rollback requires the complete compatible release set.
# Usage: rollback.sh release.json --environment staging [--apply]
set -euo pipefail
exec python3 "$(dirname "$0")/release_set.py" "$@"
