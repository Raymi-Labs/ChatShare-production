#!/bin/bash
# DEPRECATED 2026-11-03 (M4): the acceptance Vector now selects containers by name
# through /opt/logging-v2-acceptance/links (refresh_links.py + timer). Kept only so
# the pre-M4 stack can be restored from its backup; do not use for new installs.
# Generate allowlist.env for Vector: acceptance containers only, by full id.
# Refuses if any selected name contains "production". Run on OVH as root.
set -euo pipefail
OUT=${1:-/opt/logging-v2-acceptance/allowlist.env}
NAMES=(commercial-acceptance-site commercial-acceptance-mirror commercial-acceptance-control
       chatshare-public-benefit-site-1 chatshare-public-benefit-mirror-1 chatshare-public-ingress
       logging-v2-sim-control-sim-1 logging-v2-sim-mirror-sim-1 logging-v2-sim-fake-upstream-1)
umask 077
tmp=$(mktemp)
i=0
for n in "${NAMES[@]}"; do
  case "$n" in *production*) echo "refused: $n" >&2; exit 1;; esac
  id=$(docker inspect -f '{{.Id}}' "$n")
  i=$((i+1))
  echo "ACCEPTANCE_LOG_GLOB_$i=/var/lib/docker/containers/$id/$id-json.log*" >> "$tmp"
  echo "NAME_${id:0:12}=$n" >> "$tmp"
done
mv "$tmp" "$OUT"
chmod 600 "$OUT"
# Render the include list into vector.yaml (env interpolation is not used for paths).
CONF=${2:-/opt/logging-v2-acceptance/vector.yaml}
paths=$(grep '^ACCEPTANCE_LOG_GLOB_' "$OUT" | cut -d= -f2- | sed 's/.*/"&"/' | paste -sd, -)
python3 -I - "$CONF" "$paths" <<'PY'
import sys, re
conf, paths = sys.argv[1], sys.argv[2]
s = open(conf).read()
new = re.sub(r'include: \[[^\]]*__ACCEPTANCE_LOG_PATHS__[^\]]*\]|include: \["/var/lib/docker/containers/[^\]]*\]',
             'include: [' + paths + ']', s, count=1)
assert new != s or ('include: [' + paths + ']') in s, "include list not rendered"
open(conf, 'w').write(new)
PY
echo "allowlist: $i containers -> $OUT, include rendered into $CONF"
