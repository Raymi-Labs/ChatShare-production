#!/bin/sh
# Certbot deploy hook, installed as /etc/letsencrypt/renewal-hooks/deploy/50-chatshare-research.
set -eu
if [ "${RENEWED_LINEAGE:-}" = /etc/letsencrypt/live/chatshare-research ]; then
    /usr/sbin/nginx -t
    /usr/bin/systemctl reload nginx
fi
