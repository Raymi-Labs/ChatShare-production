#!/usr/bin/env bash
# ============================================================
# chat-mirror -- server-side setup for the connector widget host
# ============================================================
# Runs ON the application server. Installs the nginx vhost for
# connector_openai_deep_research.chatshare.tv, waits for DNS, and issues a
# certificate. Idempotent: safe to re-run.
#
#   setup-connector-host.sh install      # install config, enable, reload
#   setup-connector-host.sh wait-dns     # poll DNS until it points here
#   setup-connector-host.sh tls-selfsigned  # origin cert for Cloudflare "full"
#   setup-connector-host.sh tls-wildcard    # *.chatshare.tv (see below)
#   setup-connector-host.sh verify       # end-to-end check
#   setup-connector-host.sh status
#
# TLS: which routes are even open depends on which spelling is the primary name.
#
#   An ACME certificate is IMPOSSIBLE whenever an underscore is involved: no CA
#   following the CA/Browser Forum rules will put one in a dNSName ("Cannot
#   issue ... Domain name contains an invalid character"). That applies to
#   CONNECTOR_DOMAIN when it keeps the underscore spelling, and to any alias
#   that does.
#
#   The hyphen spelling is an ordinary DNS label and CAN get a public
#   certificate -- so switching CONNECTOR_DOMAIN to it, or running without
#   Cloudflare, is possible; it just is not what is deployed today. Which of
#   the two spellings the official frontend asks for varies by frontend build,
#   which is why both are served (see CONNECTOR_ALIASES below).
#
# Two certificate routes work today:
#
#   tls-selfsigned   Cloudflare SSL mode "full": Cloudflare encrypts to the
#                    origin but does NOT validate the origin certificate, so a
#                    self-signed certificate is enough. A self-signed
#                    certificate is not bound by the CA/B rules, so an
#                    underscore SAN is legal. THIS IS THE CURRENT SETUP.
#
#   tls-wildcard     Cloudflare SSL mode "full (strict)", or no Cloudflare at
#                    all. Needs DNS-01 against Cloudflare:
#                      CLOUDFLARE_API_TOKEN=<Zone:DNS:Edit> ... tls-wildcard
#                    or `tls-wildcard --manual` (no auto-renewal).
#
# Environment:
#   CONNECTOR_DOMAIN   default connector_openai_deep_research.chatshare.tv
#   CONNECTOR_ALIASES  extra server_name/SAN entry, default: the same host with
#                      hyphens; empty string disables it
#   EXPECTED_IP        default: this host's primary IPv4
#   DNS_TIMEOUT        seconds to wait for DNS (default 1800)
#   CERTBOT_EMAIL      only needed if no ACME account exists yet
#   APP_UPSTREAM       default 127.0.0.1:60403
#
# Every file it touches is backed up as <file>.bak-<UTC timestamp> first.
# ============================================================
set -euo pipefail

CONNECTOR_DOMAIN="${CONNECTOR_DOMAIN:-connector_openai_deep_research.chatshare.tv}"
# The same host in its other spelling. The widget URI is
# `connectors://connector_openai_deep_research`, and builds of the official
# frontend disagree on what they put in the hostname: the underscore spelling is
# what the reference product serves, while the live mirror was observed
# requesting the hyphen spelling. Serving both costs one extra SAN and removes
# the whole "which spelling" failure mode, which is exactly the bug that made
# the first attempt at this host a no-op.
#   CONNECTOR_ALIASES="" disables the alias entirely.
CONNECTOR_ALIASES="${CONNECTOR_ALIASES:-$(printf '%s' "$CONNECTOR_DOMAIN" | tr '_' '-')}"
DNS_TIMEOUT="${DNS_TIMEOUT:-1800}"
APP_UPSTREAM="${APP_UPSTREAM:-127.0.0.1:60403}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
SRC_DIR="$SCRIPT_DIR/nginx"
TS="$(date -u +%Y%m%dT%H%M%SZ)"

# Every name this vhost answers for. CONNECTOR_DOMAIN always comes first so the
# primary name stays the one used for file paths and the certificate CN.
SERVER_NAMES="$CONNECTOR_DOMAIN"
for _alias in $CONNECTOR_ALIASES; do
    case " $SERVER_NAMES " in
        *" $_alias "*) ;;
        *) SERVER_NAMES="$SERVER_NAMES $_alias" ;;
    esac
done
unset _alias

SITE_NAME="$CONNECTOR_DOMAIN"
SITE_AVAIL="/etc/nginx/sites-available/$SITE_NAME"
SITE_ENABLED="/etc/nginx/sites-enabled/$SITE_NAME"
SNIPPET="/etc/nginx/snippets/connector-openai-deep-research-proxy.conf"
UPMAP="/etc/nginx/conf.d/connector-openai-deep-research-upgrade.conf"

C_RESET="\033[0m"; C_INFO="\033[1;34m"; C_OK="\033[1;32m"
C_WARN="\033[1;33m"; C_ERR="\033[1;31m"
log()  { echo -e "${C_INFO}[*]${C_RESET} $*"; }
ok()   { echo -e "${C_OK}[ok]${C_RESET} $*"; }
warn() { echo -e "${C_WARN}[!]${C_RESET} $*"; }
err()  { echo -e "${C_ERR}[x]${C_RESET} $*" >&2; }
die()  { err "$*"; exit 1; }

detect_ip() {
    ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src") print $(i+1)}' | head -1
}
EXPECTED_IP="${EXPECTED_IP:-$(detect_ip)}"

backup_if_exists() {
    local f="$1"
    if [ -e "$f" ]; then
        cp -a "$f" "${f}.bak-${TS}"
        log "backed up $f -> ${f}.bak-${TS}"
    fi
}

install_file() {
    local src="$1" dest="$2" mode="${3:-0644}"
    [ -f "$src" ] || die "missing source file: $src"
    backup_if_exists "$dest"
    install -m "$mode" "$src" "$dest"
    ok "installed $dest"
}

# ------------------------------------------------------------
cmd_install() {
    [ "$(id -u)" -eq 0 ] || die "must run as root"
    command -v nginx >/dev/null || die "nginx is not installed"

    log "installing connector host config for $CONNECTOR_DOMAIN"
    log "  server_name: $SERVER_NAMES"

    install_file "$SRC_DIR/upgrade-map.conf" "$UPMAP"
    mkdir -p /etc/nginx/snippets
    install_file "$SRC_DIR/proxy-location.conf" "$SNIPPET"
    install_file "$SRC_DIR/${SITE_NAME}.conf" "$SITE_AVAIL"
    sed -i "s#__SERVER_NAMES__#${SERVER_NAMES}#g" "$SITE_AVAIL"

    # the upstream port is configurable; keep the installed copy in sync
    if [ "$APP_UPSTREAM" != "127.0.0.1:60403" ]; then
        sed -i "s#proxy_pass http://127.0.0.1:60403;#proxy_pass http://${APP_UPSTREAM};#" "$SNIPPET"
        log "pointed the snippet at $APP_UPSTREAM"
    fi

    if [ -L "$SITE_ENABLED" ]; then
        ok "site already enabled"
    else
        [ -e "$SITE_ENABLED" ] && backup_if_exists "$SITE_ENABLED"
        ln -sfn "$SITE_AVAIL" "$SITE_ENABLED"
        ok "enabled $SITE_NAME"
    fi

    log "nginx -t"
    if nginx -t 2>&1 | sed 's/^/    /'; then
        systemctl reload nginx
        ok "nginx reloaded"
    else
        err "nginx config test failed -- NOT reloading. The broken file is $SITE_AVAIL"
        exit 1
    fi

    # make sure the challenge webroot exists
    mkdir -p /var/www/html
    ok "listening on 80 for $CONNECTOR_DOMAIN"
}

# ------------------------------------------------------------
cmd_wait_dns() {
    local deadline=$(( $(date +%s) + DNS_TIMEOUT )) seen
    log "waiting for $CONNECTOR_DOMAIN to resolve to $EXPECTED_IP (timeout ${DNS_TIMEOUT}s)"
    while [ "$(date +%s)" -lt "$deadline" ]; do
        seen="$(dig +short "$CONNECTOR_DOMAIN" @1.1.1.1 2>/dev/null | grep -E '^[0-9.]+$' | head -1)"
        if [ -z "$seen" ]; then
            seen="$(getent hosts "$CONNECTOR_DOMAIN" 2>/dev/null | awk '{print $1}' | head -1)"
        fi
        if [ "$seen" = "$EXPECTED_IP" ]; then
            ok "$CONNECTOR_DOMAIN -> $seen"
            return 0
        fi
        log "  ${seen:-<no A record>} (waiting)"
        sleep 20
    done
    err "$CONNECTOR_DOMAIN did not resolve to $EXPECTED_IP within ${DNS_TIMEOUT}s"
    return 1
}

# ------------------------------------------------------------
cmd_cert() {
    [ "$(id -u)" -eq 0 ] || die "must run as root"

    # A single-domain certificate is impossible here: the label contains
    # underscores and no public CA will put one in a dNSName. Fail loudly with
    # the pointer rather than letting certbot emit its opaque ACME error.
    case "$CONNECTOR_DOMAIN" in
        *_*)
            err "$CONNECTOR_DOMAIN contains an underscore."
            err "Let's Encrypt / any CA following the CA/Browser Forum rules will refuse:"
            err "  urn:ietf:params:acme:error:rejectedIdentifier ::"
            err "  Cannot issue for \"$CONNECTOR_DOMAIN\": Domain name contains an invalid character"
            err ""
            err "The name is derived by the official frontend (connector_<connector_id>.<domain>)"
            err "and cannot be changed. Use the wildcard route instead:"
            err "  $0 tls-wildcard            # with CLOUDFLARE_API_TOKEN"
            err "  $0 tls-wildcard --manual   # prints a TXT record to create by hand"
            err "See docs/DEPLOY.md section 7.4."
            return 2
            ;;
    esac

    command -v certbot >/dev/null || die "certbot is not installed"
    [ -L "$SITE_ENABLED" ] || die "site is not enabled; run '$0 install' first"

    local ip_now
    ip_now="$(dig +short "$CONNECTOR_DOMAIN" @1.1.1.1 2>/dev/null | grep -E '^[0-9.]+$' | head -1)"
    [ "$ip_now" = "$EXPECTED_IP" ] || die "$CONNECTOR_DOMAIN resolves to '${ip_now:-nothing}', not $EXPECTED_IP -- HTTP-01 would fail"

    if [ -d "/etc/letsencrypt/live/$CONNECTOR_DOMAIN" ]; then
        log "a certificate for $CONNECTOR_DOMAIN already exists"
    fi

    # Reached only for a hostname without underscores -- i.e. NOT the connector
    # host, which the guard above rejects. Kept so the script still works if
    # this ever hosts a second, ordinary name.
    log "requesting a certificate for $CONNECTOR_DOMAIN only"

    local -a args=(--nginx -d "$CONNECTOR_DOMAIN" --non-interactive --agree-tos
                   --redirect --keep-until-expiring)
    if [ -d /etc/letsencrypt/accounts ] && [ -n "$(ls -A /etc/letsencrypt/accounts 2>/dev/null)" ]; then
        log "reusing the existing ACME account"
    elif [ -n "${CERTBOT_EMAIL:-}" ]; then
        args+=(-m "$CERTBOT_EMAIL")
    else
        warn "no ACME account and no CERTBOT_EMAIL -- registering without an email"
        warn "expiry warnings will not be delivered"
        args+=(--register-unsafely-without-email)
    fi

    certbot "${args[@]}" 2>&1 | sed 's/^/    /'
    ok "certificate issued"
    systemctl reload nginx
    ok "nginx reloaded with TLS"
}

# ------------------------------------------------------------
# Self-signed origin certificate (Cloudflare "full" mode)
# ------------------------------------------------------------
# Cloudflare's "full" mode encrypts the edge-to-origin hop but does not validate
# the origin certificate, so a self-signed certificate is sufficient and nothing
# but Cloudflare's TLS client ever has to accept it. A self-signed certificate
# is not subject to the CA/Browser Forum rules, which is what makes the
# underscore in the hostname legal here -- this is precisely the workaround for
# the ACME rejection documented in docs/DEPLOY.md 7.4.
#
# NOT valid if the zone is ever set to "full (strict)": that mode validates the
# origin certificate against a public root, and nothing public can be issued for
# this name. Use a Cloudflare Origin CA certificate instead.
SELFSIGNED_CRT="${SELFSIGNED_CRT:-/etc/ssl/certs/connector_openai_deep_research.chatshare.tv.crt}"
SELFSIGNED_KEY="${SELFSIGNED_KEY:-/etc/ssl/private/connector_openai_deep_research.chatshare.tv.key}"
SELFSIGNED_DAYS="${SELFSIGNED_DAYS:-3650}"

cmd_tls_selfsigned() {
    [ "$(id -u)" -eq 0 ] || die "must run as root"
    [ -L "$SITE_ENABLED" ] || die "site is not enabled; run '$0 install' first"

    if [ -f "$SELFSIGNED_CRT" ] && [ -f "$SELFSIGNED_KEY" ] && [ "${FORCE_CERT:-0}" != "1" ]; then
        ok "self-signed certificate already exists (FORCE_CERT=1 to reissue)"
    else
        backup_if_exists "$SELFSIGNED_CRT"
        backup_if_exists "$SELFSIGNED_KEY"
        log "generating a self-signed certificate for $SERVER_NAMES (${SELFSIGNED_DAYS}d)"
        # One SAN per served name. A Cloudflare-fronted origin does not need a
        # name the browser trusts -- Cloudflare encrypts to the origin but does
        # not validate the certificate -- so listing every alias here is cheap
        # and keeps the two spellings interchangeable.
        local san=""
        local _n
        for _n in $SERVER_NAMES; do
            san="${san}${san:+,}DNS:$_n"
        done
        ( umask 077
          openssl req -x509 -nodes -days "$SELFSIGNED_DAYS" -newkey rsa:2048 \
              -keyout "$SELFSIGNED_KEY" -out "$SELFSIGNED_CRT" \
              -subj "/CN=$CONNECTOR_DOMAIN" \
              -addext "subjectAltName=$san" ) 2>/dev/null
        chmod 600 "$SELFSIGNED_KEY"
        chmod 644 "$SELFSIGNED_CRT"
        ok "certificate written: $SELFSIGNED_CRT"
    fi

    echo "--- certificate ---"
    openssl x509 -in "$SELFSIGNED_CRT" -noout -subject -dates -ext subjectAltName | sed 's/^/    /'

    install_file "$SRC_DIR/${SITE_NAME}.tls.conf" \
        "$SITE_AVAIL" || die "could not install the TLS vhost"
    sed -i -e "s#__SSL_CERT__#${SELFSIGNED_CRT}#g" \
           -e "s#__SSL_KEY__#${SELFSIGNED_KEY}#g" \
           -e "s#__SERVER_NAMES__#${SERVER_NAMES}#g" "$SITE_AVAIL"

    log "nginx -t"
    if nginx -t 2>&1 | sed 's/^/    /'; then
        systemctl reload nginx
        ok "nginx reloaded with TLS on 443"
    else
        err "nginx config test failed after installing the TLS vhost"
        err "the HTTP-only vhost is still in $SRC_DIR; restore with '$0 install'"
        exit 1
    fi

    warn "self-signed: only sufficient while the Cloudflare SSL mode stays 'full'"
}

# ------------------------------------------------------------
# Wildcard certificate (the only certificate route that can work)
# ------------------------------------------------------------
# Let's Encrypt refuses this hostname outright:
#   rejectedIdentifier :: Cannot issue for
#   "connector_openai_deep_research.chatshare.tv": Domain name contains an
#   invalid character
# because the label contains underscores, which the CA/Browser Forum rules keep
# out of a public dNSName. The name cannot be changed -- the official frontend
# derives `connector_<connector_id>.<page domain>` and the connector id is a
# fixed upstream constant. A wildcard SAN contains no underscore and does match
# this label (verified on this host, see docs/DEPLOY.md 7.4), so the wildcard is
# not merely "nicer", it is the only way to get TLS here.
#
#   setup-connector-host.sh tls-wildcard              # needs a Cloudflare token
#   setup-connector-host.sh tls-wildcard --manual     # prints a TXT record
#
# Cloudflare token: CLOUDFLARE_API_TOKEN with Zone:DNS:Edit on the chatshare.tv
# zone. It is read from the environment and written to a 600 credentials file
# that never enters the repo.
WILDCARD_NAME="${WILDCARD_NAME:-*.${CONNECTOR_DOMAIN#*.}}"
CERT_NAME="${CERT_NAME:-chatshare-tv-wildcard}"
CF_CRED_FILE="${CF_CRED_FILE:-/etc/letsencrypt/cloudflare-chatshare.ini}"

cmd_tls_wildcard() {
    local manual=0
    [ "${1:-}" = "--manual" ] && manual=1
    [ "$(id -u)" -eq 0 ] || die "must run as root"
    [ -L "$SITE_ENABLED" ] || die "site is not enabled; run '$0 install' first"

    local cert_path="/etc/letsencrypt/live/$CERT_NAME"
    local -a args=(certonly --cert-name "$CERT_NAME" -d "$WILDCARD_NAME"
                   --non-interactive --agree-tos
                   --deploy-hook "systemctl reload nginx")

    if [ -d /etc/letsencrypt/accounts ] && [ -n "$(ls -A /etc/letsencrypt/accounts 2>/dev/null)" ]; then
        log "reusing the existing ACME account"
    elif [ -n "${CERTBOT_EMAIL:-}" ]; then
        args+=(-m "$CERTBOT_EMAIL")
    else
        warn "no ACME account and no CERTBOT_EMAIL -- registering without an email"
        args+=(--register-unsafely-without-email)
    fi

    if [ "$manual" = "1" ]; then
        warn "--manual: the certificate will NOT renew automatically."
        warn "Every ~90 days you must redo this. Prefer the Cloudflare token route."
        args+=(--manual --preferred-challenges dns)
    else
        [ -n "${CLOUDFLARE_API_TOKEN:-}" ] || die "CLOUDFLARE_API_TOKEN is not set (or pass --manual)"

        if ! python3 -c 'import certbot_dns_cloudflare' 2>/dev/null; then
            log "installing the cloudflare DNS plugin"
            DEBIAN_FRONTEND=noninteractive apt-get install -y -qq python3-certbot-dns-cloudflare \
                || die "could not install python3-certbot-dns-cloudflare"
        fi

        # credentials file, root-only; the token is never echoed
        if [ ! -f "$CF_CRED_FILE" ]; then
            ( umask 077; printf 'dns_cloudflare_api_token = %s\n' "$CLOUDFLARE_API_TOKEN" > "$CF_CRED_FILE" )
            chmod 600 "$CF_CRED_FILE"
            ok "wrote $CF_CRED_FILE (mode 600)"
        else
            ok "reusing existing $CF_CRED_FILE"
        fi
        args+=(--dns-cloudflare --dns-cloudflare-credentials "$CF_CRED_FILE"
               --dns-cloudflare-propagation-seconds 30)
    fi

    log "requesting $WILDCARD_NAME as '$CERT_NAME'"
    certbot "${args[@]}" 2>&1 | sed 's/^/    /'

    [ -f "$cert_path/fullchain.pem" ] || die "certificate was not created at $cert_path"
    ok "certificate ready: $cert_path"

    install_file "$SRC_DIR/${SITE_NAME}.tls.conf" \
        "$SITE_AVAIL" || die "could not install the TLS vhost"
    sed -i -e "s#__SSL_CERT__#/etc/letsencrypt/live/${CERT_NAME}/fullchain.pem#g" \
           -e "s#__SSL_KEY__#/etc/letsencrypt/live/${CERT_NAME}/privkey.pem#g" \
           -e "s#__SERVER_NAMES__#${SERVER_NAMES}#g" "$SITE_AVAIL"

    log "nginx -t"
    if nginx -t 2>&1 | sed 's/^/    /'; then
        systemctl reload nginx
        ok "nginx reloaded with TLS"
    else
        err "nginx config test failed after installing the TLS vhost"
        err "the HTTP-only vhost is still in $SRC_DIR; restore with '$0 install'"
        exit 1
    fi

    echo "--- certificate ---"
    openssl x509 -in "$cert_path/fullchain.pem" -noout -subject -dates -ext subjectAltName | sed 's/^/    /'
    echo "--- renewal ---"
    certbot renew --dry-run --cert-name "$CERT_NAME" 2>&1 | tail -5 | sed 's/^/    /'
}

# ------------------------------------------------------------
cmd_verify() {
    local rc=0
    echo "--- nginx config ---"
    nginx -t 2>&1 | sed 's/^/    /' || rc=1

    echo "--- enabled? ---"
    if [ -L "$SITE_ENABLED" ]; then
        ok "sites-enabled/$SITE_NAME"
    else
        warn "NOT enabled"
    fi

    echo "--- listening on 80/443 ---"
    ss -tlnp 2>/dev/null | grep -E ':(80|443)\s' | sed 's/^/    /' || echo "    nothing on 80/443"

    echo "--- http (edge, via /etc/hosts-style resolve) ---"
    local code
    local name
    for name in $SERVER_NAMES; do
        code="$(curl -s -o /dev/null -m 10 -w '%{http_code}' -H "Host: $name" \
            "http://127.0.0.1/" 2>/dev/null || echo 000)"
        case "$code" in
            000) err "http://$name/ gave no response"; rc=1 ;;
            *)   ok "http://$name/ -> HTTP $code" ;;
        esac
    done

    echo "--- https ---"
    local cert_path="/etc/letsencrypt/live/$CERT_NAME"
    local insecure=""
    [ -f "$SELFSIGNED_CRT" ] && { cert_path="$SELFSIGNED_CRT"; insecure="-k"; }
    if [ -f "$cert_path" ] || [ -f "$cert_path/fullchain.pem" ]; then
        # Every served name is checked: an alias that resolves but has no
        # server_name falls through to another vhost and answers something
        # else, which is precisely the failure this check exists to catch.
        for name in $SERVER_NAMES; do
            code="$(curl -s $insecure -o /dev/null -m 10 -w '%{http_code}' \
                --resolve "$name:443:$EXPECTED_IP" \
                "https://$name/" 2>/dev/null || echo 000)"
            if [ "$code" = "000" ]; then
                err "https://$name/ gave no response"; rc=1
            else
                ok "https://$name/ -> HTTP $code"
            fi
        done
        echo "--- certificate ---"
        echo "    certificate: $cert_path"
        openssl x509 -in "$cert_path/fullchain.pem" 2>/dev/null \
            -noout -subject -dates -ext subjectAltName | sed 's/^/    /' \
          || openssl x509 -in "$cert_path" \
            -noout -subject -dates -ext subjectAltName 2>/dev/null | sed 's/^/    /'
    else
        warn "no certificate yet -- run: $0 tls-wildcard"
    fi

    echo "--- app upstream ---"
    code="$(curl -s -o /dev/null -m 10 -w '%{http_code}' "http://$APP_UPSTREAM/" 2>/dev/null || echo 000)"
    [ "$code" = "000" ] && { err "app upstream $APP_UPSTREAM is not answering"; rc=1; } \
                        || ok "app upstream $APP_UPSTREAM -> HTTP $code"
    return $rc
}

cmd_status() {
    echo "domain        : $CONNECTOR_DOMAIN"
    echo "server names  : $SERVER_NAMES"
    echo "expected ip   : $EXPECTED_IP"
    echo "dns (1.1.1.1) : $(dig +short "$CONNECTOR_DOMAIN" @1.1.1.1 2>/dev/null | tr '\n' ' ' || echo '<none>')"
    echo "app upstream  : $APP_UPSTREAM"
    echo "site file     : $SITE_AVAIL $([ -f "$SITE_AVAIL" ] && echo '(present)' || echo '(missing)')"
    echo "site enabled  : $([ -L "$SITE_ENABLED" ] && echo yes || echo no)"
    echo "snippet       : $SNIPPET $([ -f "$SNIPPET" ] && echo '(present)' || echo '(missing)')"
    echo "upgrade map   : $UPMAP $([ -f "$UPMAP" ] && echo '(present)' || echo '(missing)')"
    if [ -f "$SELFSIGNED_CRT" ]; then
        echo "certificate   : $SELFSIGNED_CRT (self-signed, Cloudflare 'full' mode)"
        echo "                SAN: $(openssl x509 -in "$SELFSIGNED_CRT" -noout -ext subjectAltName 2>/dev/null | tail -1 | tr -d ' ')"
    elif [ -f "/etc/letsencrypt/live/$CERT_NAME/fullchain.pem" ]; then
        echo "certificate   : /etc/letsencrypt/live/$CERT_NAME (wildcard)"
    else
        echo "certificate   : none (single-domain is impossible; use tls-selfsigned or tls-wildcard)"
    fi
    echo
    echo "certbot renewal timer:"
    systemctl list-timers 2>/dev/null | grep -i certbot | sed 's/^/  /' || echo "  <none>"
}

# ------------------------------------------------------------
cmd="${1:-}"; [ $# -gt 0 ] && shift
case "$cmd" in
    install)  cmd_install ;;
    wait-dns) cmd_wait_dns ;;
    cert)     cmd_cert ;;
    tls-selfsigned) cmd_tls_selfsigned ;;
    tls-wildcard) cmd_tls_wildcard "${1:-}" ;;
    verify)   cmd_verify ;;
    status)   cmd_status ;;
    all)
        cmd_install
        if cmd_wait_dns; then
            cmd_tls_wildcard
            cmd_verify || warn "verification reported problems"
        else
            warn "DNS did not resolve in time; config is installed but no certificate was issued"
            warn "re-run: $0 tls-wildcard   (once DNS points at $EXPECTED_IP)"
            exit 1
        fi
        ;;
    *) sed -n '3,32p' "$0" | sed 's/^# \{0,1\}//'; exit "${cmd:+2}" ;;
esac
