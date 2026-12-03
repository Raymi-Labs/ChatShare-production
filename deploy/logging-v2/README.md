# Logging v2 — acceptance-only deployment artifacts

Everything here applies to **commercial acceptance** only. Production files
(`chatshare-commercial-production.conf`, production containers) are untouched.

## nginx

| Repo file | Live path | Host |
| --- | --- | --- |
| `nginx/edge-acceptance.conf` | `/etc/nginx/conf.d/chatshare-commercial-acceptance.conf` | entry `flawless-la-01` |
| `nginx/origin-acceptance.conf` | `/etc/nginx/conf.d/chatshare-commercial-acceptance.conf` | OVH `ovh-rise1` |

Both start from `deploy/commercial-staging/{edge,origin}.conf` (verified identical
to the live files before the change). Install procedure used:

1. back up the live file to `/root/lv2-backup/<name>.<UTC timestamp>`;
2. install the repo file;
3. `nginx -t`; on failure restore the backup and stop;
4. `systemctl reload nginx` (graceful; affects the whole nginx process, so
   production domains are smoke-checked right after).

Rollback: copy the backup back, `nginx -t`, reload.

Request number flow: edge `$request_id` → `X-Request-ID` + `traceparent` +
`X-CS-Trace` → origin trusts them only when mTLS verified (`$edge_verified`)
and sets `X-CS-Edge-Trusted: 1` → apps adopt the number.
Logs: `/var/log/chatshare-edge/acceptance-{edge,origin}.jsonl`, JSON, no IP.

## VictoriaLogs + Vector (step 4) — deployed on OVH acceptance (round 2, 2026-11-03)

`victorialogs/compose.yaml` runs two VictoriaLogs instances (requests 14d on
127.0.0.1:9428, diagnostics 3d on 127.0.0.1:9429) and a Vector shipper that reads
acceptance container logs from disk (no Docker socket) and the origin nginx
JSON log. Images are pinned by digest; memory/CPU/pids limits are set; data lives
in `/opt/logging-v2-acceptance` (root, 0700). Compose project `logging-v2-acceptance`.

Install / refresh (the dir is 0700, so pass it explicitly instead of `cd`):

    D=/opt/logging-v2-acceptance
    sudo install -m 644 compose.yaml vector.yaml $D/; sudo install -m 755 make_allowlist.sh $D/
    sudo bash $D/make_allowlist.sh $D/allowlist.env $D/vector.yaml   # renders container paths
    sudo docker compose --project-directory $D -f $D/compose.yaml -p logging-v2-acceptance up -d

Rerun `make_allowlist.sh` whenever an acceptance container is recreated (its id
changes), then `up -d --force-recreate --no-deps vector`; `restart` does not
reread `env_file`. The script refuses any name containing `production`.

Not shipped: the entry host's `acceptance-edge.jsonl` (another machine); query
it with `--raw --entry`.

Querying one request across layers:

    # with VictoriaLogs
    python3 tools/logging_v2/trace_query.py <32-hex id> --expect edge,origin,site
    # without it (what step 6 used): raw per-layer logs over SSH
    python3 tools/logging_v2/trace_query.py <id> --raw --entry chatshare-entry \
        --key ~/.ssh/id_ed25519 --container commercial-acceptance-site \
        --container commercial-acceptance-mirror --container commercial-acceptance-control \
        --expect edge,origin,site,mirror

## Audit snapshot timer (step 5, installed round 2)

`systemd/logging-v2-audit-snapshot.{service,timer}` + `systemd/run_audit_snapshots.sh`:
daily at 21:30 UTC (inside the measured traffic low) verify each acceptance audit
chain, then take a local snapshot (keep 14). Paths containing `production` are
refused; stores that do not exist yet are skipped. Installed copies:
`/etc/systemd/system/logging-v2-audit-snapshot.*`,
`/opt/logging-v2-acceptance/tools/{run_audit_snapshots.sh,audit_snapshot.py,site/chatshare_site/auditlog.py}`
(the installed `audit_snapshot.py` imports `auditlog` from `tools/site`).

## Simulator (round 2): "enter chat -> upstream" without any real account

`simulator/` runs control-sim + mirror-sim + a local fake upstream + a
loopback-only proxy, all on 127.0.0.1 (ports 18950-18953), compose project
`logging-v2-sim`. control-sim has its own new database with one synthetic
account; the only egress forwards to 127.0.0.1:18950. Install with
`sudo bash simulator/install_sim.sh <dir with these files>`; run the journey with
`sudo python3 -I /opt/logging-v2-acceptance/sim/simbin/sim_journey.py`.
No nginx route is configured for `sim.acceptance.*`; the public path waits for
the traffic low window.

## Public acceptance log rotation

`swap_acceptance.py <container> <same image> <tag> --log-rotate --apply`
recreates an acceptance container with json-file 10m x 3, keeping the old one as
`<name>-before-<tag>`.
