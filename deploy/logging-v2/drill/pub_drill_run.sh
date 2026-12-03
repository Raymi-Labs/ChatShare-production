#!/bin/bash
# M5 drill (public): two controlled runs that separate "what v2 leaves behind" from
# "what any restart or traffic changes".
#
#   pub_drill_run.sh control  BEFORE -> restart mirror+site on the SAME old images -> AFTER
#   pub_drill_run.sh v2 TAG   BEFORE -> release_swap apply (v2) -> probes only -> rollback -> AFTER
#
# No journeys inside either run, so the only writers are the services themselves
# (startup, background loops) and the fixed probe set that capture.py sends.
set -euo pipefail
B=/home/ubuntu/lv2drill/bin2
E=/home/ubuntu/lv2drill/evidence
P=/home/ubuntu/lv2drill/public
IMG=chatshare-public-mirror:oomfix-241ce338da202af70bd9a5e858a086dce9114051
SITE=chatshare-public-site:f636a353c1dad75ef1603a6b9d6259a5dd94284d
mode=$1; tag=${2:-}
settle() {
  docker run --rm --network container:lv2drill-public-holder --cpus 0.25 --memory 64m --env-file $P/keys.env \
    -v $P/site-state:/s:ro -v $B:/drill:ro --entrypoint python $IMG -I /drill/pub_finish_tasks.py
  docker run --rm --network none --cpus 0.25 --memory 256m -v $P/site-state:/public-state -v $B:/drill:ro \
    -e PYTHONPATH=/app -e PYTHON_DOTENV_DISABLED=1 -w /app --entrypoint python $SITE /drill/pub_release_seats.py
  sleep 20   # let background loops (task pending poll, telemetry flush) reach a quiet point
}
case $mode in
  control)
    settle
    echo "## [control] BEFORE $(date -u +%FT%TZ)"; python3 -I $B/capture.py public $E/public-control-before.json
    t0=$(date +%s.%N)
    docker restart -t 60 lv2drill-public-mirror >/dev/null; docker restart -t 60 lv2drill-public-site >/dev/null
    for i in $(seq 40); do
      docker exec lv2drill-public-site python -c "import urllib.request;urllib.request.urlopen('http://127.0.0.1:18971/capacity',timeout=3)" 2>/dev/null && break; sleep 1
    done
    echo "## [control] restarted in $(python3 -c "print(round($(date +%s.%N)-$t0,1))") s"
    sleep 20
    echo "## [control] AFTER $(date -u +%FT%TZ)"; python3 -I $B/capture.py public $E/public-control-after.json
    python3 -I $B/compare.py $E/public-control-before.json $E/public-control-after.json > $E/public-control-compare.jsonl || true
    tail -1 $E/public-control-compare.jsonl
    ;;
  v2)
    plan=$B/plan-public-$tag.json
    python3 -I - "$B/plan-public.json" "$plan" "$tag" <<'PY'
import json, sys
p = json.load(open(sys.argv[1])); tag = sys.argv[3]
p["tag"] = "lv2drill-" + tag
p["release_dir"] = "/home/ubuntu/lv2drill/releases/public-" + tag
p["drain"]["owner"] = p["tag"]
json.dump(p, open(sys.argv[2], "w"), indent=1)
PY
    settle
    echo "## [v2 $tag] BEFORE $(date -u +%FT%TZ)"; python3 -I $B/capture.py public $E/public-$tag-before.json
    echo "## [v2 $tag] APPLY $(date -u +%FT%TZ)"; nice -n 10 python3 -I $B/release_swap.py apply $plan --drill
    python3 -I $B/release_swap.py verify $plan --drill
    docker run --rm --network container:lv2drill-public-holder --cpus 0.25 --memory 64m --entrypoint python $IMG -I -c "
import http.client
c=http.client.HTTPConnection('127.0.0.1',18971,timeout=10); c.request('GET','/lv2drill-nope',headers={'host':'site.lv2drill.invalid','accept':'text/html'})
r=c.getresponse(); b=r.read(); rid=r.getheader('x-request-id') or ''
print('v2 live: site 404 rid32hex', len(rid)==32 and all(x in '0123456789abcdef' for x in rid), 'rid_in_page', rid.encode() in b)"
    sleep 20
    echo "## [v2 $tag] ROLLBACK $(date -u +%FT%TZ)"; nice -n 10 python3 -I $B/release_swap.py rollback $plan --drill
    python3 -I $B/release_swap.py verify $plan --drill
    sleep 20
    echo "## [v2 $tag] AFTER $(date -u +%FT%TZ)"; python3 -I $B/capture.py public $E/public-$tag-after.json
    python3 -I $B/compare.py $E/public-$tag-before.json $E/public-$tag-after.json > $E/public-$tag-compare.jsonl || true
    tail -1 $E/public-$tag-compare.jsonl
    ;;
  *) echo "usage: $0 control | v2 TAG"; exit 2;;
esac
