#!/usr/bin/env bash
# ============================================================
# chat-mirror -- one-command deploy / rollback from the workstation
# ============================================================
#   ./deploy/deploy.sh deploy      # sync source, rebuild image, restart, verify
#   ./deploy/deploy.sh rollback    # put the previous image back
#   ./deploy/deploy.sh status      # what is running on the server right now
#   ./deploy/deploy.sh verify      # re-run the post-deploy checks
#   ./deploy/deploy.sh bootstrap-key   # one-time: install a deploy SSH key
#   ./deploy/deploy.sh logs        # tail container logs
#   ./deploy/deploy.sh sync [--dry-run] [--paths "deploy docs"]
#
# `--paths` syncs only the named subdirectories and drops --delete, so the
# deploy tooling itself can be staged without touching application code.
#
# Why a rebuild is always required, and what rollback actually restores, is
# documented in docs/DEPLOY.md. The short version: the Dockerfile does
# `COPY . /app`, so the source is baked into the image and `docker compose up`
# alone keeps running the previous code.
#
# Configuration (first match wins):
#   1. command-line flags
#   2. environment variables
#   3. ~/.chatshare-ops/deploy.env      (kept outside the repo on purpose)
#
# Recognised variables:
#   DEPLOY_HOST            server IP / hostname            (required)
#   DEPLOY_USER            ssh user                        (default: root)
#   DEPLOY_PORT            ssh port                        (default: 22)
#   REMOTE_DIR             app dir on the server           (default: /opt/chat-mirror)
#   DEPLOY_SSH_KEY         private key for deploys         (default: ~/.ssh/chatshare_deploy)
#   DEPLOY_SSH_PASSWORD    password, only for bootstrap-key
#   DEPLOY_HEALTH_PORT     app port on the server          (default: 60403)
#
# Flags for `deploy`:
#   --no-sync        do not rsync; rebuild whatever source is already on the server
#   --no-restart     build the image but leave the running container alone
#   --plan-only      print the sync plan and stop (a dry run of the whole deploy)
#   --force-sync     allow an unusually large number of file deletions
#   --yes            skip the confirmation prompt
# ============================================================
set -euo pipefail

C_RESET="\033[0m"; C_INFO="\033[1;34m"; C_OK="\033[1;32m"
C_WARN="\033[1;33m"; C_ERR="\033[1;31m"
log()  { echo -e "${C_INFO}[*]${C_RESET} $*"; }
ok()   { echo -e "${C_OK}[ok]${C_RESET} $*"; }
warn() { echo -e "${C_WARN}[!]${C_RESET} $*"; }
err()  { echo -e "${C_ERR}[x]${C_RESET} $*" >&2; }
die()  { err "$*"; exit 1; }

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd -P)"

# ----- configuration -----
CONF_FILE="${DEPLOY_CONF:-$HOME/.chatshare-ops/deploy.env}"
if [ -f "$CONF_FILE" ]; then
    # shellcheck disable=SC1090
    . "$CONF_FILE"
fi

DEPLOY_HOST="${DEPLOY_HOST:-}"
DEPLOY_USER="${DEPLOY_USER:-root}"
DEPLOY_PORT="${DEPLOY_PORT:-22}"
REMOTE_DIR="${REMOTE_DIR:-/opt/chat-mirror}"
DEPLOY_SSH_KEY="${DEPLOY_SSH_KEY:-$HOME/.ssh/chatshare_deploy}"
DEPLOY_HEALTH_PORT="${DEPLOY_HEALTH_PORT:-60403}"
MAX_DELETE="${MAX_DELETE:-50}"

SSH_OPTS=(-o StrictHostKeyChecking=accept-new -o ConnectTimeout=20 -o ServerAliveInterval=15 -o LogLevel=ERROR)

# 通过腾讯跳板机连接 OVH：如果设置了 DEPLOY_JUMP_HOST，则在 SSH/rsync 中追加 -J 选项
if [ -n "${DEPLOY_JUMP_HOST:-}" ]; then
    SSH_OPTS+=(-J "$DEPLOY_JUMP_HOST")
fi

usage() { sed -n '3,30p' "$0" | sed 's/^# \{0,1\}//'; exit "${1:-0}"; }

# ------------------------------------------------------------
# SSH plumbing
# ------------------------------------------------------------
key_mode_available() {
    [ -f "$DEPLOY_SSH_KEY" ] || return 1
    ssh -i "$DEPLOY_SSH_KEY" -p "$DEPLOY_PORT" "${SSH_OPTS[@]}" -o BatchMode=yes \
        "$DEPLOY_USER@$DEPLOY_HOST" true >/dev/null 2>&1
}

# expect-driven password ssh, used only for bootstrap-key.
# The password is passed through the environment, never as an argv value.
ssh_with_password() {
    local remote_cmd="$1"
    [ -n "${DEPLOY_SSH_PASSWORD:-}" ] || die "DEPLOY_SSH_PASSWORD is not set (needed for password auth)"
    command -v expect >/dev/null 2>&1 || die "expect is not installed; install it or use bootstrap-key with a key instead"

    local exp; exp="$(mktemp)"
    cat > "$exp" <<'EXPECT'
#!/usr/bin/expect -f
# argv: <port> <user@host> <remote command>
# expect's own option parser rejects values starting with "-", so the ssh
# options live here rather than being passed in.
set timeout 300
set port [lindex $argv 0]
set target [lindex $argv 1]
set cmd [lindex $argv 2]
set pw $env(DEPLOY_SSH_PASSWORD)
log_user 0
spawn ssh -p $port -o StrictHostKeyChecking=accept-new -o ConnectTimeout=20 \
    -o LogLevel=ERROR -o PreferredAuthentications=password \
    -o PubkeyAuthentication=no $target $cmd
expect {
    -re "(?i)assword:" { send "$pw\r"; log_user 1; exp_continue }
    -re "(?i)permission denied" { log_user 1; puts stderr "AUTH_FAILED"; exit 2 }
    eof
}
catch wait result
log_user 1
exit [lindex $result 3]
EXPECT
    chmod +x "$exp"
    local rc=0
    "$exp" "$DEPLOY_PORT" "$DEPLOY_USER@$DEPLOY_HOST" "$remote_cmd" || rc=$?
    rm -f "$exp"
    return $rc
}

# Run a command on the server, preferring the key.
ssh_run() {
    if [ -f "$DEPLOY_SSH_KEY" ]; then
        ssh -i "$DEPLOY_SSH_KEY" -p "$DEPLOY_PORT" "${SSH_OPTS[@]}" \
            "$DEPLOY_USER@$DEPLOY_HOST" "$@"
    else
        ssh_with_password "$1"
    fi
}

RSYNC_SSH="ssh -p $DEPLOY_PORT -o StrictHostKeyChecking=accept-new -o LogLevel=ERROR"

# ------------------------------------------------------------
# Preflight
# ------------------------------------------------------------
need_host() {
    [ -n "$DEPLOY_HOST" ] || die "DEPLOY_HOST is not set. Put it in $CONF_FILE or pass DEPLOY_HOST=..."
}

preflight() {
    need_host
    log "target: ${DEPLOY_USER}@${DEPLOY_HOST}:${REMOTE_DIR} (port ${DEPLOY_PORT})"
    if [ ! -f "$DEPLOY_SSH_KEY" ]; then
        die "deploy key $DEPLOY_SSH_KEY not found. Run: $0 bootstrap-key"
    fi
    key_mode_available || die "key auth to ${DEPLOY_USER}@${DEPLOY_HOST} failed. Re-run: $0 bootstrap-key"
    ok "ssh key auth ok"
    ssh_run 'command -v docker >/dev/null || { echo "docker missing"; exit 1; }; docker compose version >/dev/null || { echo "docker compose missing"; exit 1; }' \
        || die "docker / docker compose missing on the server"
    ssh_run "test -d '$REMOTE_DIR' || { echo 'missing $REMOTE_DIR'; exit 1; }" \
        || die "app dir $REMOTE_DIR does not exist on the server"
    ok "server prerequisites ok"
}

# ------------------------------------------------------------
# bootstrap-key
# ------------------------------------------------------------
cmd_bootstrap_key() {
    need_host
    if [ ! -f "$DEPLOY_SSH_KEY" ]; then
        log "generating deploy key $DEPLOY_SSH_KEY"
        mkdir -p "$(dirname "$DEPLOY_SSH_KEY")"
        ssh-keygen -t ed25519 -N '' -C "chatshare-deploy@$(hostname -s)" -f "$DEPLOY_SSH_KEY" >/dev/null
        ok "key generated"
    else
        ok "deploy key already exists: $DEPLOY_SSH_KEY"
    fi

    local pub; pub="$(cat "${DEPLOY_SSH_KEY}.pub")"
    if key_mode_available; then
        ok "key auth already works; nothing to install"
        return 0
    fi

    [ -n "${DEPLOY_SSH_PASSWORD:-}" ] || die "DEPLOY_SSH_PASSWORD not set and key auth is not active yet"
    log "installing public key on the server (authorized_keys is backed up first)"
    local remote_cmd
    remote_cmd="set -e
mkdir -p ~/.ssh && chmod 700 ~/.ssh
touch ~/.ssh/authorized_keys
if ! grep -qxF '$pub' ~/.ssh/authorized_keys; then
  cp -n ~/.ssh/authorized_keys ~/.ssh/authorized_keys.bak-\$(date -u +%Y%m%dT%H%M%SZ) 2>/dev/null || true
  printf '%s\n' '$pub' >> ~/.ssh/authorized_keys
  echo INSTALLED
else
  echo ALREADY_PRESENT
fi
chmod 600 ~/.ssh/authorized_keys"
    ssh_with_password "$remote_cmd"
    key_mode_available || die "key install reported success but key auth still fails"
    ok "key auth is now active: $DEPLOY_SSH_KEY"
}

# ------------------------------------------------------------
# sync
# ------------------------------------------------------------
RSYNC_EXCLUDES=(
    --exclude '.git/'
    --exclude '.env'
    --exclude '.env.*'
    --exclude 'data/'
    --exclude '__pycache__/'
    --exclude '*.pyc'
    --exclude '.pytest_cache/'
    --exclude '.venv/'
    --exclude '.vscode/'
    --exclude 'compose.deploy.yml'
    --exclude 'deploy/.build-stamp'
    --exclude 'deploy/.deploy-history'
    --exclude 'deploy/multi/generated/'
    # local process documents (see .gitignore): they describe how the work was
    # done, not the product, and .dockerignore does not keep them out of the
    # image -- so they must not be shipped at all.
    --exclude 'REVIEW_PACKET.md'
    --exclude 'EVALUATOR*.md'
    --exclude 'TASK_LEDGER.md'
    --exclude 'KIMI_REVIEW.md'
    --exclude 'KIMI_BRIEF_*.md'
    --exclude 'handoff.md'
    --exclude 'memory.md'
    --exclude 'UPLOAD_PLAN.md'
    --exclude '*.bak-*'
    --exclude '*.log'
)

# cmd_sync <dry-run 0|1> <force 0|1> [path ...]
# With explicit paths, only those subdirectories are synced and --delete is
# dropped: a partial sync must never remove anything it did not look at.
cmd_sync() {
    local dry="$1" force="$2"; shift 2
    local paths=("$@")
    local rsync_flags=(-az --itemize-changes "${RSYNC_EXCLUDES[@]}")
    [ "$dry" = "1" ] && rsync_flags+=(--dry-run)
    if [ "${#paths[@]}" -eq 0 ]; then
        rsync_flags+=(--delete)
    fi

    # Build rsync SSH command, adding jump host if configured
    local rsync_e="ssh -p $DEPLOY_PORT -o StrictHostKeyChecking=accept-new -o LogLevel=ERROR"
    [ -n "${DEPLOY_JUMP_HOST:-}" ] && rsync_e="$rsync_e -J $DEPLOY_JUMP_HOST"

    local out="" src dest part rc=0
    if [ "${#paths[@]}" -eq 0 ]; then
        out="$(rsync "${rsync_flags[@]}" -e "$rsync_e" \
            "$REPO_ROOT/" "$DEPLOY_USER@$DEPLOY_HOST:$REMOTE_DIR/" 2>&1)" || rc=$?
    else
        for part in "${paths[@]}"; do
            [ -e "$REPO_ROOT/$part" ] || die "sync path does not exist locally: $part"
            out+="$(rsync "${rsync_flags[@]}" -e "$rsync_e" \
                "$REPO_ROOT/$part" "$DEPLOY_USER@$DEPLOY_HOST:$REMOTE_DIR/" 2>&1)" || rc=$?
            out+=$'\n'
        done
    fi
    [ "$rc" -eq 0 ] || { err "$out"; die "rsync failed"; }

    local changed deleted
    changed="$(printf '%s\n' "$out" | grep -cE '^[<>ch.][fdLDS]' || true)"
    deleted="$(printf '%s\n' "$out" | grep -c '^\*deleting' || true)"

    if [ "$dry" = "1" ]; then
        printf '%s\n' "$out" | grep -E '^(\*deleting|[<>ch.][fdLDS])' | head -40 | sed 's/^/    /'
        [ "$changed" -gt 40 ] && echo "    ... ($changed changes total)"
        echo "SYNC_CHANGED=$changed"
        echo "SYNC_DELETED=$deleted"
        if [ "$deleted" -gt "$MAX_DELETE" ] && [ "$force" != "1" ]; then
            echo "SYNC_VERDICT=too-many-deletions"
        else
            echo "SYNC_VERDICT=ok"
        fi
        return 0
    fi
    ok "synced: ${changed} path(s) changed, ${deleted} deleted"
}

cmd_deploy() {
    local no_sync=0 no_restart=0 force=0 assume_yes=0 plan_only=0
    while [ $# -gt 0 ]; do
        case "$1" in
            --no-sync)    no_sync=1 ;;
            --no-restart) no_restart=1 ;;
            --force-sync) force=1 ;;
            --plan-only)  plan_only=1 ;;
            --yes|-y)     assume_yes=1 ;;
            *) die "unknown flag for deploy: $1" ;;
        esac
        shift
    done

    preflight

    if [ "$no_sync" = "0" ]; then
        log "computing sync plan (dry run)"
        local plan; plan="$(cmd_sync 1 "$force")"
        printf '%s\n' "$plan" | grep -vE '^SYNC_' | sed 's/^/    /'
        local changed deleted verdict
        changed="$(printf '%s\n' "$plan" | sed -n 's/^SYNC_CHANGED=//p')"
        deleted="$(printf '%s\n' "$plan" | sed -n 's/^SYNC_DELETED=//p')"
        verdict="$(printf '%s\n' "$plan" | sed -n 's/^SYNC_VERDICT=//p')"

        if [ "$verdict" = "too-many-deletions" ]; then
            err "the sync would delete ${deleted} files (limit ${MAX_DELETE})."
            err "That usually means the wrong source path. Review the list above,"
            err "then re-run with --force-sync if it is genuinely intended."
            exit 1
        fi
        if [ "$changed" = "0" ]; then
            warn "no source changes to sync -- the server already matches $REPO_ROOT"
            warn "the rebuild still runs, because a rebuild is the only way to be sure."
        fi
        if [ "$plan_only" = "1" ]; then
            ok "plan only -- nothing was changed"
            echo "  changed=${changed} deleted=${deleted} verdict=${verdict}"
            echo "  re-run without --plan-only to apply"
            exit 0
        fi
        if [ "$assume_yes" = "0" ] && [ -t 0 ]; then
            printf 'Apply and redeploy? [y/N] '
            read -r reply
            case "$reply" in y|Y|yes|YES) ;; *) die "aborted" ;; esac
        fi
        cmd_sync 0 "$force"
    else
        warn "--no-sync: rebuilding from the source already on the server"
    fi

    # stage the deploy engine, then run it
    log "checking the server compose file against the repo template"
    ssh_run "cd '$REMOTE_DIR' && APP_DIR='$REMOTE_DIR' bash deploy/remote-deploy.sh check-compose" || true

    log "running server-side deploy engine"
    local engine_args="build"
    [ "$no_restart" = "1" ] && engine_args="build --no-restart"
    ssh_run "cd '$REMOTE_DIR' && APP_DIR='$REMOTE_DIR' HEALTH_URL='http://127.0.0.1:${DEPLOY_HEALTH_PORT}/' bash deploy/remote-deploy.sh $engine_args"
}

cmd_rollback() {
    preflight
    local tag="${1:-}"
    log "rolling back${tag:+ to $tag}"
    ssh_run "cd '$REMOTE_DIR' && APP_DIR='$REMOTE_DIR' HEALTH_URL='http://127.0.0.1:${DEPLOY_HEALTH_PORT}/' bash deploy/remote-deploy.sh rollback $tag"
}

cmd_status() {
    preflight
    ssh_run "cd '$REMOTE_DIR' && APP_DIR='$REMOTE_DIR' HEALTH_URL='http://127.0.0.1:${DEPLOY_HEALTH_PORT}/' bash deploy/remote-deploy.sh status"
}

cmd_verify() {
    preflight
    ssh_run "cd '$REMOTE_DIR' && APP_DIR='$REMOTE_DIR' HEALTH_URL='http://127.0.0.1:${DEPLOY_HEALTH_PORT}/' bash deploy/remote-deploy.sh verify"
}

cmd_logs() {
    preflight
    ssh_run "docker logs --tail 200 -f chat-mirror"
}

cmd_sync_cli() {
    local s_dry=0 s_force=0 part
    local -a s_paths=()
    while [ $# -gt 0 ]; do
        case "$1" in
            --dry-run|-n) s_dry=1 ;;
            --force-sync) s_force=1 ;;
            --paths)      shift; s_paths=($1) ;;
            *)            die "unknown flag for sync: $1" ;;
        esac
        shift
    done
    for part in "${s_paths[@]+"${s_paths[@]}"}"; do
        [ -e "$REPO_ROOT/$part" ] || die "sync path does not exist locally: $part"
    done
    preflight
    cmd_sync "$s_dry" "$s_force" "${s_paths[@]+"${s_paths[@]}"}"
}

# ------------------------------------------------------------
cmd="${1:-}"; [ $# -gt 0 ] && shift
case "$cmd" in
    deploy|update) cmd_deploy "$@" ;;
    rollback)      cmd_rollback "$@" ;;
    status)        cmd_status "$@" ;;
    verify)        cmd_verify "$@" ;;
    logs)          cmd_logs "$@" ;;
    bootstrap-key) cmd_bootstrap_key "$@" ;;
    sync)          cmd_sync_cli "$@" ;;
    ''|-h|--help|help) usage 0 ;;
    *) err "unknown command: $cmd"; usage 2 ;;
esac
