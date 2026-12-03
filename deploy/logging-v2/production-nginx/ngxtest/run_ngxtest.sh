#!/bin/bash
# M2 verification in a THROWAWAY nginx (runs on OVH, nothing shared with the host nginx).
#   * container nginx:stable-alpine, --network none, --rm, 0.5 CPU / 128 MiB, name lv2prod-ngx-<host>-<variant>
#   * four trees: {ovh,entry} x {live,patched}; nginx -t, then forged-header requests over https
#   * the echo backend inside the same container prints what the app would receive
# Writes only under /tmp/lv2prod-ngx. Usage: run_ngxtest.sh /tmp/lv2prod-ngx
set -u
W=${1:-/tmp/lv2prod-ngx}
IMG=nginx:stable-alpine
for host in ovh entry; do
  for v in live patched; do
    n=lv2prod-ngx-$host-$v
    echo "### $host $v"
    sudo -n docker run --rm --name $n --network none --sysctl net.ipv6.conf.all.disable_ipv6=0 \
      --cpus 0.5 --memory 128m -v $W/$host-$v:/ngx --entrypoint sh $IMG -c '
        nginx -t -c /ngx/nginx.conf 2>&1 | sed "s/^/  nginx-t: /"
        nginx -c /ngx/nginx.conf || exit 1
        sleep 1
        . /ngx/probes.sh
        nginx -s quit -c /ngx/nginx.conf' 2>&1
  done
done
