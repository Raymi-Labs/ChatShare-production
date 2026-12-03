#!/bin/bash
# Snapshot every ACCEPTANCE audit store that exists. Missing stores are skipped
# (they appear once that service writes its first audit row). Exit non-zero if any
# chain is broken so the unit shows failed.
set -u
TOOLS=/opt/logging-v2-acceptance/tools
SNAP=/opt/logging-v2-acceptance/audit-snapshots
ARCH=/opt/logging-v2-acceptance/audit-archive
STATUS=0
declare -A STORES=(
  [commercial-site]=/opt/chatshare-commercial-staging/e9b6d0161f931b0bec84667be7790ee8276051c1/business-state/audit.sqlite3
  [commercial-control]=/opt/chatshare-commercial-staging/e9b6d0161f931b0bec84667be7790ee8276051c1/state/audit.sqlite3
  [public-site]=/home/ubuntu/chatshare-public-benefit/runtime/site-state/audit.sqlite3
)
for name in "${!STORES[@]}"; do
  db=${STORES[$name]}
  case "$db" in *production*) echo "{\"store\":\"$name\",\"status\":\"refused_production_path\"}"; STATUS=1; continue;; esac
  if [ ! -e "$db" ]; then echo "{\"store\":\"$name\",\"status\":\"absent\"}"; continue; fi
  out=$(/usr/bin/python3 -I "$TOOLS/audit_snapshot.py" "$db" "$SNAP/$name" --keep 14 --rotate-archive "$ARCH/$name")
  rc=$?
  echo "{\"store\":\"$name\",\"result\":$out}"
  [ $rc -ne 0 ] && STATUS=$rc
done
exit $STATUS
