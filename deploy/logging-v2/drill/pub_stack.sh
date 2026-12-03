#!/bin/bash
# M5 rollback drill, PUBLIC stack. Throwaway lv2drill-* containers only.
#
# Everything shares ONE network namespace that only has loopback (holder runs
# --network none, the rest join it with --network container:). Nothing is
# published on the host; nothing can reach the internet, production or the shared
# acceptance containers. State lives in fresh directories under $D. Env NAMES and
# command lines are the production ones; every value is synthetic.
#
#   fake upstream 127.0.0.1:18970  (public mirror-mvp tests/fake_upstream.py of the prod mirror commit)
#   site          127.0.0.1:18971  (same image as production site: f636a353)
#   mirror        127.0.0.1:18972  (same image as production mirror: oomfix-241ce338)
#   loopback proxy 127.0.0.1:18973 (only forwards to 127.0.0.1:18970)
#
#   pub_stack.sh up | status
# No "down": the drill leaves stopped containers in place for inspection (deletion is not ours to run).
set -euo pipefail
S=/home/ubuntu/lv2drill/bin2           # drill scripts (read-only mounts)
D=/home/ubuntu/lv2drill/public              # fresh state for this drill
SITE_IMG=chatshare-public-site:f636a353c1dad75ef1603a6b9d6259a5dd94284d
MIRROR_IMG=chatshare-public-mirror:oomfix-241ce338da202af70bd9a5e858a086dce9114051
UPSTREAM_SRC=$S/public_fake_upstream.py     # git show 241ce338:mirror-mvp/tests/fake_upstream.py
P=lv2drill-public
ORIGIN=https://site.lv2drill.invalid
MIRROR_ORIGIN=https://mirror.lv2drill.invalid

case "${1:-up}" in
  status) docker ps -a --filter name=^/$P- --format '{{.Names}} {{.Status}} {{.Image}}'; exit 0;;
  up) ;;
  *) echo "usage: $0 up|status"; exit 2;;
esac
for c in $P-holder $P-upstream $P-proxy $P-site $P-mirror; do
  if docker inspect $c >/dev/null 2>&1; then echo "refusing: $c already exists"; exit 1; fi
done
install -d -m 700 $D $D/site-state $D/mirror-state $D/upstream
[ -z "$(ls -A $D/site-state)" ] || { echo "site-state not empty, refusing"; exit 1; }
install -m 644 $UPSTREAM_SRC $D/upstream/fake_upstream.py
umask 077
if [ ! -f $D/keys.env ]; then
  k=$(python3 -I -c 'import secrets;print(secrets.token_urlsafe(32))')
  printf 'CARPOOL_ENTRY_KEY=%s\nMIRROR_CARPOOL_KEY=%s\n' "$k" "$k" > $D/keys.env
fi
# site.env / mirror.env: the production env NAMES with synthetic values.
cat > $D/site.env <<EOF
CARPOOL_DB=/public-state/public.sqlite3
CARPOOL_PUBLIC_STATE_DIR=/public-state
CARPOOL_HOST=127.0.0.1
CARPOOL_PORT=18971
CARPOOL_ORIGIN=$ORIGIN
CARPOOL_MIRROR_ORIGIN=$MIRROR_ORIGIN
FORWARDED_ALLOW_IPS=127.0.0.1
SMTP_HOST=smtp.lv2drill.invalid
SMTP_PORT=465
SMTP_SSL=true
SMTP_USER=drill
SMTP_PASSWORD=drill-not-a-secret
SMTP_FROM=drill@lv2drill.invalid
EOF
cat > $D/mirror.env <<EOF
MIRROR_HOST=127.0.0.1
MIRROR_PORT=18972
MIRROR_STATE=/public-state
MIRROR_PUBLIC_BENEFIT=1
MIRROR_PUBLIC_ORIGIN=$MIRROR_ORIGIN
MIRROR_CARPOOL_PUBLIC=$ORIGIN
MIRROR_CARPOOL=http://127.0.0.1:18971
MIRROR_RUNNER_PUBLIC=runner.lv2drill.invalid
MIRROR_SEAT_PAGE=0
MIRROR_UPSTREAM=http://127.0.0.1:18970
MIRROR_WS_ORIGIN=ws://127.0.0.1:18970
EOF
lim=(--cpus 0.5 --pids-limit 256 --cpu-shares 128)
docker run -d --name $P-holder --network none --cpus 0.05 --memory 32m --entrypoint python $MIRROR_IMG \
  -c 'import time; time.sleep(86400)' >/dev/null
net=(--network container:$P-holder)
docker run -d --name $P-upstream "${net[@]}" "${lim[@]}" --memory 256m -v $D/upstream:/upstream:ro -v $S:/drill:ro \
  --entrypoint python $MIRROR_IMG -I /drill/pub_fake_upstream_server.py --port 18970 >/dev/null
docker run -d --name $P-proxy "${net[@]}" --cpus 0.25 --memory 64m -v $S:/drill:ro \
  --entrypoint python $MIRROR_IMG -I /drill/loopback_proxy.py --port 18973 --allow 127.0.0.1:18970 >/dev/null
docker run --rm "${net[@]}" "${lim[@]}" --memory 768m --env-file $D/keys.env --env-file $D/site.env \
  -e DRILL_PROXY=http://127.0.0.1:18973 -e PYTHONPATH=/app -e PYTHON_DOTENV_DISABLED=1 -w /app \
  -v $D/site-state:/public-state -v $S:/drill:ro --entrypoint python $SITE_IMG /drill/seed_public_site.py
# Same command line and memory limits as production (site 768 MiB, mirror 2 GiB / swap 4 GiB).
docker run -d --name $P-site "${net[@]}" "${lim[@]}" --memory 768m --restart unless-stopped \
  --env-file $D/keys.env --env-file $D/site.env -v $D/site-state:/public-state $SITE_IMG \
  python -m uvicorn carpool.public_web:application --factory --host 127.0.0.1 --port 18971 --no-access-log >/dev/null
docker run -d --name $P-mirror "${net[@]}" --cpus 0.5 --cpu-shares 128 --pids-limit 512 --memory 2g --memory-swap 4g \
  --restart unless-stopped --env-file $D/keys.env --env-file $D/mirror.env -v $D/mirror-state:/public-state $MIRROR_IMG >/dev/null
echo '{"stack":"up","stack_name":"public"}'
