#!/bin/bash
# M5 drill: the BRIDGE-network clone path (what production uses: a named network with a
# service alias). One public site container on an --internal Docker network (no route out,
# nothing published on the host), fresh synthetic state, production command line.
#   bridge_drill.sh up | run TAG
set -euo pipefail
B=/home/ubuntu/lv2drill/bin2
E=/home/ubuntu/lv2drill/evidence
D=/home/ubuntu/lv2drill/bridge
NET=lv2drill-bridge
SITE=chatshare-public-site:f636a353c1dad75ef1603a6b9d6259a5dd94284d
V2=aa9417090fb2e7a0b253ed6783bca969131a8c74
N=lv2drill-bridge-site
case $1 in
  up)
    docker network inspect $NET >/dev/null 2>&1 || docker network create --internal $NET >/dev/null
    docker inspect $N >/dev/null 2>&1 && { echo "refusing: $N exists"; exit 1; }
    install -d -m 700 $D $D/site-state
    [ -z "$(ls -A $D/site-state)" ] || { echo "site-state not empty"; exit 1; }
    umask 077
    k=$(python3 -I -c 'import secrets;print(secrets.token_urlsafe(32))')
    printf 'CARPOOL_ENTRY_KEY=%s\nMIRROR_CARPOOL_KEY=%s\n' "$k" "$k" > $D/keys.env
    sed -e 's/^CARPOOL_HOST=.*/CARPOOL_HOST=0.0.0.0/' -e 's/^CARPOOL_PORT=.*/CARPOOL_PORT=8900/' /home/ubuntu/lv2drill/public/site.env > $D/site.env
    docker run --rm --network none --cpus 0.25 --memory 512m --env-file $D/keys.env --env-file $D/site.env \
      -e DRILL_PROXY=http://127.0.0.1:18973 -e PYTHONPATH=/app -e PYTHON_DOTENV_DISABLED=1 -w /app \
      -v $D/site-state:/public-state -v $B:/drill:ro --entrypoint python $SITE /drill/seed_public_site.py
    docker run -d --name $N --network $NET --network-alias site --cpus 0.5 --cpu-shares 128 --memory 768m \
      --restart unless-stopped --env-file $D/keys.env --env-file $D/site.env -v $D/site-state:/public-state $SITE \
      python -m uvicorn carpool.public_web:application --factory --host 0.0.0.0 --port 8900 --no-access-log >/dev/null
    sleep 6; docker ps --filter name=^/$N\$ --format '{{.Names}} {{.Status}}'
    ;;
  run)
    tag=$2; plan=$B/plan-bridge-$tag.json
    cat > $plan <<EOF
{"tag": "lv2drill-$tag", "stage": "drill", "release_dir": "/home/ubuntu/lv2drill/releases/bridge-$tag",
 "services": [{"name": "$N", "image": "chatshare-public-site:lv2prod-$V2", "revision": "$V2",
   "health": {"port": 8900, "path": "/", "statuses": [200], "host": "site.lv2drill.invalid"}}],
 "drain": {"kind": "public-gate", "tool": "/opt/chatshare-manager/current/public-slots/drain.py",
           "database": "$D/site-state/public.sqlite3", "owner": "lv2drill-$tag", "start_below": 0, "max_wait": 30, "timeout": 30}}
EOF
    snap() { docker inspect $N | python3 -I -c "
import json,sys; sys.path.insert(0,'$B'); import release_swap as rs
c=json.load(sys.stdin)[0]; n=rs.normalize(c)
print(json.dumps({'normalized':n,'aliases':n['Networks'],'ip_assigned':bool(c['NetworkSettings']['Networks']['$NET']['IPAddress'])}))"; }
    probe() { docker run --rm --network $NET --cpus 0.25 --memory 64m --entrypoint python $SITE -I -c "
import hashlib,http.client,json
out=[]
for path in ('/','/capacity','/static/app.css','/lv2drill-nope'):
    c=http.client.HTTPConnection('site',8900,timeout=10); c.request('GET',path,headers={'host':'site.lv2drill.invalid','accept':'text/html'})
    r=c.getresponse(); b=r.read(); out.append([path,r.status,hashlib.sha256(b).hexdigest()[:16],len(r.getheader('x-request-id') or '')])
print(json.dumps(out))"; }
    echo "## [bridge $tag] BEFORE $(date -u +%FT%TZ)"; snap > $E/bridge-$tag-before-inspect.json; probe | tee $E/bridge-$tag-before-probe.json
    nice -n 10 python3 -I $B/release_swap.py apply $plan --drill
    python3 -I $B/release_swap.py verify $plan --drill
    echo "## [bridge $tag] on v2 (alias 'site' resolves to the new container; request id length 32 = v2):"; probe
    nice -n 10 python3 -I $B/release_swap.py rollback $plan --drill
    python3 -I $B/release_swap.py verify $plan --drill
    echo "## [bridge $tag] AFTER $(date -u +%FT%TZ)"; snap > $E/bridge-$tag-after-inspect.json; probe | tee $E/bridge-$tag-after-probe.json
    python3 -I -c "
import json
a=json.load(open('$E/bridge-$tag-before-inspect.json')); b=json.load(open('$E/bridge-$tag-after-inspect.json'))
pa=json.load(open('$E/bridge-$tag-before-probe.json')); pb=json.load(open('$E/bridge-$tag-after-probe.json'))
print(json.dumps({'inspect_identical': a['normalized']==b['normalized'], 'aliases': b['aliases'], 'probes_identical': pa==pb}))"
    ;;
esac
