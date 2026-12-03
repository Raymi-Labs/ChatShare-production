#!/bin/bash
# Install and start the logging-v2 simulator on OVH (acceptance only). Idempotent.
# Generates fresh simulator-only secrets (never printed), seeds control-sim's own
# new database, starts the stack. Refuses if any sim port is already in use by
# something else, or if the target dir would collide with other services.
set -euo pipefail
SRC=${1:?source dir with simulator files}
D=/opt/logging-v2-acceptance/sim
install -d -m 700 "$D" "$D/simbin" "$D/mirror-state"
for p in 18950 18951 18952 18953; do
  if ss -ltn | grep -qE "127.0.0.1:$p "; then
    owner=$(docker ps --filter label=com.docker.compose.project=logging-v2-sim -q | head -1)
    [ -n "$owner" ] || { echo "port $p busy (not ours), refusing"; exit 1; }
  fi
done
install -m 644 "$SRC/compose.yaml" "$D/compose.yaml"
install -m 644 "$SRC/fake_upstream.py" "$SRC/fake_upstream_server.py" "$SRC/loopback_proxy.py" "$D/simbin/"
install -m 644 "$SRC/seed_sim_control.py" "$SRC/sim_journey.py" "$D/simbin/"
if [ ! -f "$D/sim.env" ]; then
  umask 077
  key=$(python3 -I -c 'import secrets;print(secrets.token_urlsafe(32))')
  sec=$(python3 -I -c 'import secrets;print(secrets.token_urlsafe(32))')
  {
    echo "MIRROR_INTERNAL_KEY=$key"
    echo "MIRROR_CONTROL_KEY=$key"
    echo "MIRROR_CLIENTS_JSON={\"sim-site\":{\"secret\":\"$sec\",\"tiers\":[\"plus\"],\"max_ttl\":2592000}}"
  } > "$D/sim.env"
  chmod 600 "$D/sim.env"
fi
# control-state must be empty or already provisioned for environment.initialize.
CS=$D/control-state
docker run --rm --network none --env-file "$D/sim.env" \
  -e MIRROR_CONTROL_STATE=/state \
  -e MIRROR_CONTROL_ORIGIN=https://sim-control.acceptance.chat.chatshare.tv \
  -e MIRROR_PUBLIC_ORIGIN=https://sim.acceptance.chat.chatshare.tv \
  -v "$CS:/state" -v "$D/simbin:/sim:ro" -w /app -e PYTHONPATH=/app \
  --entrypoint python chatshare-control:v4.0.0-logging-v2.28f88ebba9949691dfc2965c251b303de437532a \
  /sim/seed_sim_control.py
docker compose --project-directory "$D" -f "$D/compose.yaml" -p logging-v2-sim up -d
