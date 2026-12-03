#!/bin/bash
# M5 rollback drill, COMMERCIAL stack. Throwaway lv2drill-* containers only.
#
# One loopback-only network namespace (holder --network none; members join it).
# Nothing is published on the host; state is fresh under $D; env NAMES and command
# lines are the production ones, every value synthetic. Images = what production runs.
#
#   fake upstream  127.0.0.1:18983  (commercial mirror tests/fake_upstream.py of the prod commit)
#   loopback proxy 127.0.0.1:18984  (only forwards to 127.0.0.1:18983)
#   mirror         127.0.0.1:18980  (chatshare-mirror:v4.0.0-production.20261102.4)
#   site           127.0.0.1:8920   (chatshare-site:v4.0.0-production.20261027.11; port is hard-coded in __main__)
#   control        127.0.0.1:18982  (chatshare-control:v4.0.0-production.20261102.4)
#
#   com_stack.sh up | status
set -euo pipefail
S=/home/ubuntu/lv2drill/bin2
D=/home/ubuntu/lv2drill/commercial
TAGP=v4.0.0-production.20261102.4
MIRROR_IMG=chatshare-mirror:$TAGP
CONTROL_IMG=chatshare-control:$TAGP
SITE_IMG=chatshare-site:v4.0.0-production.20261027.11
P=lv2drill-commercial
CONTROL_ORIGIN=https://control.lv2drill.invalid
MIRROR_ORIGIN=https://mirror.lv2drill.invalid
SITE_ORIGIN=https://site.lv2drill.invalid

case "${1:-up}" in
  status) docker ps -a --filter name=^/$P- --format '{{.Names}} {{.Status}} {{.Image}}'; exit 0;;
  up) ;;
  *) echo "usage: $0 up|status"; exit 2;;
esac
for c in $P-holder $P-upstream $P-proxy $P-control $P-mirror $P-site; do
  if docker inspect $c >/dev/null 2>&1; then echo "refusing: $c already exists"; exit 1; fi
done
install -d -m 700 $D $D/control-state $D/mirror-state $D/upstream
# The site image runs as uid 10001 (chatshare); production's business-state dir is 10001:10001 0700.
install -d -m 700 -o 10001 -g 10001 $D/business-state
[ -z "$(ls -A $D/control-state)" ] || { echo "control-state not empty, refusing"; exit 1; }
install -m 644 $S/commercial_fake_upstream.py $D/upstream/fake_upstream.py
umask 077
if [ ! -f $D/keys.env ]; then
  key=$(python3 -I -c 'import secrets;print(secrets.token_urlsafe(32))')
  sec=$(python3 -I -c 'import secrets;print(secrets.token_urlsafe(32))')
  ses=$(python3 -I -c 'import secrets;print(secrets.token_urlsafe(48))')
  epk=$(python3 -I -c 'import secrets;print(secrets.token_urlsafe(24))')
  {
    echo "MIRROR_INTERNAL_KEY=$key"
    echo "MIRROR_CONTROL_KEY=$key"
    echo "MIRROR_CLIENTS_JSON={\"lv2drill-site\":{\"secret\":\"$sec\",\"tiers\":[\"plus\"],\"max_ttl\":2592000}}"
    echo "CHATSHARE_MIRROR_CLIENT_ID=lv2drill-site"
    echo "CHATSHARE_MIRROR_SECRET=$sec"
    echo "CHATSHARE_SESSION_SECRET=$ses"
    echo "CHATSHARE_EPAY_KEY=$epk"
  } > $D/keys.env
fi
cat > $D/control.env <<EOF
MIRROR_CONTROL_HOST=127.0.0.1
MIRROR_CONTROL_PORT=18982
MIRROR_CONTROL_STATE=/state
MIRROR_POOL_LOCK=/state/pool.lock
MIRROR_CONTROL_ORIGIN=$CONTROL_ORIGIN
MIRROR_PUBLIC_ORIGIN=$MIRROR_ORIGIN
MIRROR_HEALTH_URL=http://127.0.0.1:18980
EOF
cat > $D/mirror.env <<EOF
MIRROR_HOST=127.0.0.1
MIRROR_PORT=18980
MIRROR_STATE=/state
MIRROR_CONTROL=http://127.0.0.1:18982
MIRROR_CONTROL_PUBLIC=$CONTROL_ORIGIN
MIRROR_PUBLIC_ORIGIN=$MIRROR_ORIGIN
MIRROR_ENTRY_URL=$SITE_ORIGIN/app
MIRROR_RUNNER_PUBLIC=runner.lv2drill.invalid
MIRROR_SEAT_PAGE=0
MIRROR_UPSTREAM=http://127.0.0.1:18983
MIRROR_WS_ORIGIN=ws://127.0.0.1:18983
EOF
cat > $D/site.env <<EOF
CHATSHARE_BASE_URL=$SITE_ORIGIN
CHATSHARE_MIRROR_URL=http://127.0.0.1:18982
CHATSHARE_MIRROR_ENTRY_ORIGIN=$MIRROR_ORIGIN
CHATSHARE_EPAY_URL=https://pay.lv2drill.invalid
CHATSHARE_EPAY_PID=lv2drill
CHATSHARE_SECURE_COOKIES=true
CHATSHARE_TESTING=false
CHATSHARE_SMTP_HOST=smtp.lv2drill.invalid
CHATSHARE_SMTP_PORT=587
CHATSHARE_SMTP_SSL=false
CHATSHARE_SMTP_USER=drill
CHATSHARE_SMTP_PASSWORD=drill-not-a-secret
CHATSHARE_SMTP_FROM=drill@lv2drill.invalid
PYTHONUNBUFFERED=1
EOF
lim=(--cpus 0.5 --pids-limit 256 --cpu-shares 128)
docker run -d --name $P-holder --network none --cpus 0.05 --memory 32m --entrypoint python $MIRROR_IMG \
  -c 'import time; time.sleep(86400)' >/dev/null
net=(--network container:$P-holder)
docker run -d --name $P-upstream "${net[@]}" "${lim[@]}" --memory 256m -v $D/upstream:/upstream:ro -v $S:/drill:ro \
  --entrypoint python $MIRROR_IMG -I /drill/com_fake_upstream_server.py --port 18983 >/dev/null
docker run -d --name $P-proxy "${net[@]}" --cpus 0.25 --memory 64m -v $S:/drill:ro \
  --entrypoint python $MIRROR_IMG -I /drill/loopback_proxy.py --port 18984 --allow 127.0.0.1:18983 >/dev/null
# Seed control's own NEW database (one synthetic account, fake credentials, loopback egress).
docker run --rm "${net[@]}" "${lim[@]}" --memory 512m --env-file $D/keys.env --env-file $D/control.env \
  -e DRILL_PROXY=http://127.0.0.1:18984 -v $D/control-state:/state -v $S:/drill:ro -w /app -e PYTHONPATH=/app \
  --entrypoint python $CONTROL_IMG /drill/seed_commercial_control.py
docker run -d --name $P-control "${net[@]}" "${lim[@]}" --memory 512m --restart unless-stopped \
  --env-file $D/keys.env --env-file $D/control.env -v $D/control-state:/state $CONTROL_IMG >/dev/null
docker run -d --name $P-mirror "${net[@]}" "${lim[@]}" --memory 1g --restart unless-stopped \
  --env-file $D/keys.env --env-file $D/mirror.env -v $D/mirror-state:/state $MIRROR_IMG >/dev/null
# Site: production runs `python -m chatshare_site` on 0.0.0.0:8920 (hard-coded); inside the
# drill netns that is still only loopback-reachable. The drill probes it on 127.0.0.1:8920.
docker run -d --name $P-site "${net[@]}" "${lim[@]}" --memory 512m --restart unless-stopped --user chatshare \
  --env-file $D/keys.env --env-file $D/site.env -v $D/business-state:/state $SITE_IMG >/dev/null
echo '{"stack":"up","stack_name":"commercial"}'
