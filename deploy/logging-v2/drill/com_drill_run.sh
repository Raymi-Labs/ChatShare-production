#!/bin/bash
# M5 drill (commercial): same two runs as pub_drill_run.sh.
#   com_drill_run.sh control  BEFORE -> restart control+mirror+site on the SAME images -> AFTER
#   com_drill_run.sh v2 TAG   BEFORE -> release_swap apply (v2) -> one audited journey -> rollback -> AFTER
# The v2-window journey writes business rows (session, order) on purpose: it proves v2 was live
# (audit rows) and shows what a rollback does NOT undo (data written meanwhile).
set -euo pipefail
B=/home/ubuntu/lv2drill/bin2
E=/home/ubuntu/lv2drill/evidence
D=/home/ubuntu/lv2drill/commercial
SITE_OLD=chatshare-site:v4.0.0-production.20261027.11
mode=$1; tag=${2:-}
health() {
  for i in $(seq 40); do
    docker exec lv2drill-commercial-site python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:8920/healthz',timeout=3)" 2>/dev/null && return 0; sleep 1
  done; return 1
}
case $mode in
  control)
    sleep 20
    echo "## [control] BEFORE $(date -u +%FT%TZ)"; python3 -I $B/capture.py commercial $E/commercial-control-before.json
    t0=$(date +%s.%N)
    for c in lv2drill-commercial-control lv2drill-commercial-mirror lv2drill-commercial-site; do docker restart -t 60 $c >/dev/null; done
    health
    echo "## [control] restarted in $(python3 -c "print(round($(date +%s.%N)-$t0,1))") s"
    sleep 20
    echo "## [control] AFTER $(date -u +%FT%TZ)"; python3 -I $B/capture.py commercial $E/commercial-control-after.json
    python3 -I $B/compare.py $E/commercial-control-before.json $E/commercial-control-after.json > $E/commercial-control-compare.jsonl || true
    tail -1 $E/commercial-control-compare.jsonl
    ;;
  v2)
    plan=$B/plan-commercial-$tag.json
    python3 -I - "$B/plan-commercial.json" "$plan" "$tag" <<'PY'
import json, sys
p = json.load(open(sys.argv[1])); tag = sys.argv[3]
p["tag"] = "lv2drill-" + tag
p["release_dir"] = "/home/ubuntu/lv2drill/releases/commercial-" + tag
p["drain"]["owner"] = p["tag"]
json.dump(p, open(sys.argv[2], "w"), indent=1)
PY
    sleep 20
    echo "## [v2 $tag] BEFORE $(date -u +%FT%TZ)"; python3 -I $B/capture.py commercial $E/commercial-$tag-before.json
    echo "## [v2 $tag] APPLY $(date -u +%FT%TZ)"; nice -n 10 python3 -I $B/release_swap.py apply $plan --drill
    python3 -I $B/release_swap.py verify $plan --drill
    if [ "${JOURNEY:-1}" = 1 ]; then
      echo "## [v2 $tag] audited journey on v2 $(date -u +%FT%TZ)"
      docker run --rm --network container:lv2drill-commercial-holder --cpus 0.25 --memory 128m \
        --env-file $D/business-state/drill-user.env -v $B:/drill:ro --entrypoint python $SITE_OLD -I /drill/com_journey.py
      sleep 2
      python3 -I - <<PY
import sqlite3, sys
sys.path.insert(0, "/home/ubuntu/lv2drill/bin2")
c = sqlite3.connect("file:$D/business-state/audit.sqlite3?mode=ro", uri=True); c.row_factory = sqlite3.Row
rows = c.execute("SELECT action, request_id FROM audit_log ORDER BY id").fetchall()
print("audit rows", len(rows), [r["action"] for r in rows], "request_id 32hex", all(len(r["request_id"] or "") == 32 for r in rows))
PY
    fi
    sleep 20
    echo "## [v2 $tag] ROLLBACK $(date -u +%FT%TZ)"; nice -n 10 python3 -I $B/release_swap.py rollback $plan --drill
    python3 -I $B/release_swap.py verify $plan --drill
    sleep 20
    echo "## [v2 $tag] AFTER $(date -u +%FT%TZ)"; python3 -I $B/capture.py commercial $E/commercial-$tag-after.json
    python3 -I $B/compare.py $E/commercial-$tag-before.json $E/commercial-$tag-after.json > $E/commercial-$tag-compare.jsonl || true
    tail -1 $E/commercial-$tag-compare.jsonl
    ;;
  *) echo "usage: $0 control | v2 TAG"; exit 2;;
esac
