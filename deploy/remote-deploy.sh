#!/usr/bin/env bash
# ============================================================
# chat-mirror -- server-side deploy engine
# ============================================================
# This script runs ON the application server, inside the app directory
# (default /opt/chat-mirror). It is normally invoked over SSH by
# deploy/deploy.sh from the workstation, but it is safe to run by hand.
#
# WHY THIS EXISTS
#   The Dockerfile bakes the source into the image (`COPY . /app`). A code
#   change therefore does NOT take effect until the image is rebuilt. Running
#   `docker compose up -d` alone silently keeps running the old code -- the
#   container is healthy, the site answers, and the fix is simply not there.
#   This script makes the rebuild mandatory and *verifies* it happened by
#   comparing a build stamp baked into the image with the stamp written just
#   before the build.
#
# ROLLBACK
#   Before every build the currently-deployed image is tagged
#   `chat-mirror:rollback-<UTC timestamp>`. Rolling back re-points
#   `chat-mirror:local` at that image and recreates the container. Because the
#   compose file pins `image: chat-mirror:local`, retagging is all that is
#   needed -- no compose edits, no rebuild.
#
# Usage:
#   remote-deploy.sh build [--no-restart]
#   remote-deploy.sh rollback [tag]
#   remote-deploy.sh status
#   remote-deploy.sh verify
#   remote-deploy.sh fingerprint
# ============================================================
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/chat-mirror}"
COMPOSE_FILE="${COMPOSE_FILE:-compose.deploy.yml}"
IMAGE="${IMAGE:-chat-mirror:local}"
SERVICE="${SERVICE:-chat-mirror}"
CONTAINER="${CONTAINER:-chat-mirror}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:60403/}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-180}"
BUILD_TIMEOUT="${BUILD_TIMEOUT:-1800}"
KEEP_ROLLBACK="${KEEP_ROLLBACK:-5}"
IMAGE_NAME="${IMAGE%%:*}"
# The build stamp has to live inside the build context: `COPY . /app` is how it
# gets baked into the image. It is rewritten on every build, so losing it is
# harmless.
STAMP_FILE="deploy/.build-stamp"
# The deploy history must NOT live inside the app directory. Anyone else's
# `rsync --delete` into $APP_DIR silently removes it -- observed during this
# work when another operator synced the tree mid-session. Keep it outside.
HISTORY_FILE="${HISTORY_FILE:-/var/lib/chat-mirror-deploy/deploy-history}"

# Application source that gets baked into the image. Kept as an explicit list so
# the fingerprint is computed over exactly the same files on the host and inside
# the container. `deploy/` is deliberately excluded: it is tooling and churns on
# every change to this script, which would raise a false "stale image" alarm.
# Freshness of the image itself is proven by the build stamp, not by this hash.
FINGERPRINT_PATHS="app.py requirements.txt version.txt api chatgpt gateway harvester utils templates scripts"
FINGERPRINT_EXCLUDES="-not -name .build-stamp -not -name .deploy-history -not -name *.pyc -not -path */__pycache__/*"

C_RESET="\033[0m"; C_INFO="\033[1;34m"; C_OK="\033[1;32m"
C_WARN="\033[1;33m"; C_ERR="\033[1;31m"
log()  { echo -e "${C_INFO}[*]${C_RESET} $*"; }
ok()   { echo -e "${C_OK}[ok]${C_RESET} $*"; }
warn() { echo -e "${C_WARN}[!]${C_RESET} $*"; }
err()  { echo -e "${C_ERR}[x]${C_RESET} $*" >&2; }
utc()  { date -u +%Y%m%dT%H%M%SZ; }

cd "$APP_DIR" || { err "app dir not found: $APP_DIR"; exit 1; }

require_compose() {
    if [ ! -f "$COMPOSE_FILE" ]; then
        err "compose file missing: $APP_DIR/$COMPOSE_FILE"
        err "install it first: cp $APP_DIR/deploy/compose.deploy.template.yml $APP_DIR/$COMPOSE_FILE"
        exit 1
    fi
    if ! docker compose version >/dev/null 2>&1; then
        err "docker compose plugin not available"
        exit 1
    fi
}

# ------------------------------------------------------------
# Fingerprints and stamps
# ------------------------------------------------------------
host_fingerprint() {
    # shellcheck disable=SC2086
    find $FINGERPRINT_PATHS -type f $FINGERPRINT_EXCLUDES 2>/dev/null \
        | LC_ALL=C sort | xargs -r sha256sum | sha256sum | cut -c1-12
}

container_fingerprint() {
    # shellcheck disable=SC2016
    docker exec "$CONTAINER" sh -c '
        cd /app || exit 1
        find app.py requirements.txt version.txt api chatgpt gateway harvester utils templates scripts \
            -type f -not -name .build-stamp -not -name .deploy-history \
            -not -name "*.pyc" -not -path "*/__pycache__/*" 2>/dev/null \
            | LC_ALL=C sort | xargs -r sha256sum | sha256sum | cut -c1-12
    ' 2>/dev/null || true
}

image_stamp() {
    docker exec "$CONTAINER" cat "/app/$STAMP_FILE" 2>/dev/null || true
}

image_id() {
    docker image inspect --format '{{.Id}}' "$IMAGE" 2>/dev/null || true
}

running_image_id() {
    docker inspect --format '{{.Image}}' "$CONTAINER" 2>/dev/null || true
}

record() {
    local dir; dir="$(dirname "$HISTORY_FILE")"
    [ -d "$dir" ] || mkdir -p "$dir" 2>/dev/null || true
    printf '%s|%s|%s|%s|%s\n' "$(utc)" "$1" "${2:-}" "${3:-}" "${4:-}" >> "$HISTORY_FILE" 2>/dev/null || true
}

# ------------------------------------------------------------
# Backup / rollback bookkeeping
# ------------------------------------------------------------
list_rollback_tags() {
    # Newest first, ordered by the image's creation time rather than by tag
    # name. Tags are not all created by this script -- a manual
    # `docker tag ... :rollback-something` sorts differently from the
    # timestamped ones, and picking the wrong "latest" would roll back to the
    # wrong image.
    docker images --format '{{.Tag}}	{{.CreatedAt}}' \
        --filter "reference=${IMAGE_NAME}:rollback-*" 2>/dev/null \
        | LC_ALL=C sort -k2 -r | cut -f1
}

backup_current_image() {
    local id; id="$(image_id)"
    if [ -z "$id" ]; then
        warn "no local image $IMAGE yet -- nothing to back up (first deploy)"
        return 0
    fi
    local ts tag
    ts="$(utc)"
    tag="${IMAGE_NAME}:rollback-${ts}"
    if docker image inspect "$tag" >/dev/null 2>&1; then
        tag="${IMAGE_NAME}:rollback-${ts}-$$"
    fi
    docker tag "$IMAGE" "$tag"
    ok "previous image saved as $tag"
    printf '%s\n' "$tag"
}

prune_rollback_tags() {
    local keep="$1" i=0 tag
    while IFS= read -r tag; do
        [ -n "$tag" ] || continue
        i=$((i + 1))
        if [ "$i" -gt "$keep" ]; then
            docker rmi "${IMAGE_NAME}:${tag}" >/dev/null 2>&1 \
                && log "pruned old rollback image ${IMAGE_NAME}:${tag}" \
                || warn "could not prune ${IMAGE_NAME}:${tag} (still referenced?)"
        fi
    done <<< "$(list_rollback_tags)"
}

# ------------------------------------------------------------
# Health
# ------------------------------------------------------------
wait_healthy() {
    local deadline=$(( $(date +%s) + HEALTH_TIMEOUT )) status
    while [ "$(date +%s)" -lt "$deadline" ]; do
        status="$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}' "$CONTAINER" 2>/dev/null || echo missing)"
        case "$status" in
            healthy) ok "container healthy"; return 0 ;;
            unhealthy)
                err "container reported unhealthy"
                docker logs --tail 40 "$CONTAINER" 2>&1 | sed 's/^/    /' || true
                return 1 ;;
            missing)
                err "container $CONTAINER does not exist"
                return 1 ;;
        esac
        sleep 3
    done
    err "container did not become healthy within ${HEALTH_TIMEOUT}s (last status: ${status:-unknown})"
    docker logs --tail 40 "$CONTAINER" 2>&1 | sed 's/^/    /' || true
    return 1
}

check_http() {
    local code
    if ! code="$(curl -s -o /dev/null -m 10 -w '%{http_code}' "$HEALTH_URL" 2>/dev/null)"; then
        err "no HTTP response from $HEALTH_URL"
        return 1
    fi
    case "$code" in
        200|204|301|302|303|307|308) ;;
        *) err "unexpected HTTP $code from $HEALTH_URL"; return 1 ;;
    esac
    ok "HTTP $code from $HEALTH_URL"
    return 0
}

# ------------------------------------------------------------
# Recreate
# ------------------------------------------------------------
# `docker compose up -d` recreates the container because the image ID changed.
# While recreating, compose renames the previous container to
# `<hash>_<NAME>`; an interrupted recreate can leave that name behind, and the
# next attempt then dies with
#   Conflict. The container name "/<hash>_chat-mirror" is already in use
# (observed on this host with Docker Compose v5.3.1). Rather than let a stale
# leftover block every future deploy, retry with progressively stronger cleanup.
cleanup_leftovers() {
    local mode="${1:-soft}" id name state
    while IFS='|' read -r id name state; do
        [ -n "$id" ] || continue
        case "$name" in
            *_${CONTAINER}) ;;
            *) continue ;;
        esac
        [ "$name" = "$CONTAINER" ] && continue
        if [ "$mode" = "soft" ] && [ "$state" = "running" ]; then
            warn "leftover $name is running -- leaving it alone on the soft pass"
            continue
        fi
        warn "removing stale leftover container $name ($id)"
        docker rm -f "$id" >/dev/null 2>&1 || true
    done <<< "$(docker ps -a --format '{{.ID}}|{{.Names}}|{{.State}}')"
}

compose_up() {
    local attempt out rc
    for attempt in 1 2 3; do
        rc=0
        out="$(docker compose -f "$COMPOSE_FILE" up -d 2>&1)" || rc=$?
        printf '%s\n' "$out" | sed 's/^/    /'
        [ "$rc" -eq 0 ] && return 0

        case "$out" in
            *"is already in use"*)
                case "$attempt" in
                    1)
                        warn "container-name conflict -- clearing stale leftovers and retrying"
                        cleanup_leftovers soft
                        ;;
                    2)
                        warn "still conflicting -- forcing the named container out of the way"
                        docker rm -f "$CONTAINER" >/dev/null 2>&1 || true
                        cleanup_leftovers hard
                        ;;
                    *)
                        err "container-name conflict persists after cleanup"
                        return 1
                        ;;
                esac
                ;;
            *)
                err "docker compose up failed"
                return 1
                ;;
        esac
    done
    return 1
}

# ------------------------------------------------------------
# build
# ------------------------------------------------------------
do_build() {
    local restart=1
    [ "${1:-}" = "--no-restart" ] && restart=0
    require_compose

    echo "============================================================"
    echo " chat-mirror deploy @ $(utc)  ($(hostname))"
    echo "============================================================"

    # 1. verify the code that is about to be baked into the image
    local fp stamp prev_tag
    fp="$(host_fingerprint)"
    stamp="$(utc)-${fp}"
    printf '%s\n' "$stamp" > "$STAMP_FILE"
    ok "source fingerprint ${fp} (${APP_DIR})"

    # 2. keep the currently deployed image so a bad build can be undone
    prev_tag="$(backup_current_image | tail -1)"

    # 3. rebuild -- this is the step people skip
    log "building image ${IMAGE} from ${APP_DIR} (COPY . /app -> rebuild is mandatory)"
    local build_log; build_log="$(mktemp)"
    if ! timeout "$BUILD_TIMEOUT" docker build --progress=plain -t "$IMAGE" . >"$build_log" 2>&1; then
        err "docker build failed; last 40 lines:"
        tail -40 "$build_log" | sed 's/^/    /' >&2
        rm -f "$build_log"
        err "nothing was deployed -- the running container is untouched"
        record "build-failed" "$prev_tag" "$(image_id)" "$stamp"
        exit 1
    fi
    tail -3 "$build_log" | sed 's/^/    /'
    rm -f "$build_log"
    ok "image built: $(image_id | cut -c1-19)"

    if [ "$restart" -eq 0 ]; then
        warn "--no-restart: image rebuilt but the container was NOT recreated"
        record "build-only" "$prev_tag" "$(image_id)" "$stamp"
        echo "rollback tag: ${prev_tag:-none}"
        return 0
    fi

    # 4. recreate the container
    log "recreating container via docker compose -f ${COMPOSE_FILE} up -d"
    if ! compose_up; then
        err "compose up failed -- rolling back"
        if rollback_to "$prev_tag"; then
            record "up-failed-rolled-back" "$prev_tag" "$(image_id)" "$stamp"
        else
            record "rollback-failed" "$prev_tag" "$(image_id)" "$stamp"
        fi
        exit 1
    fi

    # 5. verify: healthy + answers HTTP + the stamp inside the image matches
    if ! wait_healthy || ! check_http; then
        err "post-deploy verification failed -- rolling back"
        if rollback_to "$prev_tag"; then
            record "verify-failed-rolled-back" "$prev_tag" "$(image_id)" "$stamp"
        else
            record "rollback-failed" "$prev_tag" "$(image_id)" "$stamp"
        fi
        exit 1
    fi

    if ! verify_stamp "$stamp"; then
        err "the running image does NOT contain the build stamp we just wrote."
        err "This is the stale-image failure mode: the container is running old code."
        err "rolling back"
        if rollback_to "$prev_tag"; then
            record "stale-image-rolled-back" "$prev_tag" "$(image_id)" "$stamp"
        else
            record "rollback-failed" "$prev_tag" "$(image_id)" "$stamp"
        fi
        exit 1
    fi

    verify_fingerprint || warn "fingerprint mismatch reported above -- review before trusting this deploy"

    record "deployed" "$prev_tag" "$(image_id)" "$stamp"
    prune_rollback_tags "$KEEP_ROLLBACK"

    echo
    ok "deploy complete: $(image_id | cut -c1-19)  stamp=${stamp}"
    echo "   rollback with: ./remote-deploy.sh rollback"
    echo "   previous tag:  ${prev_tag:-none}"
}

verify_stamp() {
    local expected="$1" actual
    actual="$(image_stamp)"
    if [ "$actual" = "$expected" ]; then
        ok "build stamp verified inside the running container: ${actual}"
        return 0
    fi
    err "stamp mismatch: container has '${actual:-<missing>}', expected '${expected}'"
    return 1
}

verify_fingerprint() {
    local host_fp container_fp
    host_fp="$(host_fingerprint)"
    container_fp="$(container_fingerprint)"
    if [ -z "$container_fp" ]; then
        warn "could not compute fingerprint inside the container"
        return 1
    fi
    if [ "$host_fp" = "$container_fp" ]; then
        ok "image contents match the source tree (${host_fp})"
        return 0
    fi
    err "image contents differ from the source tree: host=${host_fp} image=${container_fp}"
    err "the image was built from a different tree than the one now on disk"
    return 1
}

# ------------------------------------------------------------
# rollback
# ------------------------------------------------------------
rollback_to() {
    local tag="${1:-}"
    require_compose
    if [ -z "$tag" ]; then
        tag="$(list_rollback_tags | head -1)"
    fi
    if [ -z "$tag" ]; then
        err "no rollback image available"
        err "create one by deploying at least once with this script"
        return 1
    fi
    case "$tag" in
        *:*) ;;
        *) tag="${IMAGE_NAME}:${tag}" ;;
    esac
    if ! docker image inspect "$tag" >/dev/null 2>&1; then
        err "rollback image not found: $tag"
        echo "available:" >&2
        list_rollback_tags | sed 's/^/    /' >&2
        return 1
    fi

    local target_id
    target_id=$(docker image inspect --format '{{.Id}}' "$tag") || return 1
    [ -n "$target_id" ] || return 1
    log "rolling back to $tag"
    # keep the image we are leaving, in case the rollback target is the broken one
    if [ -n "$(image_id)" ]; then
        docker tag "$IMAGE" "${IMAGE_NAME}:superseded-$(utc)" 2>/dev/null || true
    fi
    docker tag "$target_id" "$IMAGE" || return 1
    ok "retagged $tag -> $IMAGE"
    compose_up || return 1
    if wait_healthy && check_http && [ "$(running_image_id)" = "$target_id" ]; then
        ok "rollback complete: running $(image_id | cut -c1-19)"
        ok "restored from $tag (stamp: $(image_stamp))"
        record "rolled-back" "$tag" "$(image_id)" "$(image_stamp)"
        return 0
    fi
    err "rollback target also failed verification -- manual attention required"
    record "rollback-failed" "$tag" "$(image_id)" "$(image_stamp)"
    return 1
}

# ------------------------------------------------------------
# status / verify
# ------------------------------------------------------------
do_status() {
    require_compose
    echo "host            : $(hostname)  ($(utc))"
    echo "app dir         : $APP_DIR"
    echo "compose file    : $COMPOSE_FILE"
    echo
    echo "running container:"
    docker ps -a --filter "name=^${CONTAINER}$" \
        --format '  {{.Names}}  {{.Image}}  {{.Status}}  {{.Ports}}' || true
    echo
    echo "image ${IMAGE}:"
    docker image inspect --format '  id={{.Id}}
  created={{.Created}}
  size={{.Size}}' "$IMAGE" 2>/dev/null || echo "  <not present>"
    echo "  running matches image : $([ "$(image_id)" = "$(running_image_id)" ] && echo yes || echo 'NO -- container is running a different image')"
    echo "  build stamp in image  : $(image_stamp || echo '<none>')"
    echo "  host fingerprint      : $(host_fingerprint)"
    echo "  image fingerprint     : $(container_fingerprint)"
    echo
    echo "rollback images (newest first, keep=${KEEP_ROLLBACK}):"
    list_rollback_tags | head -10 | sed 's/^/  /' || true
    [ -n "$(list_rollback_tags)" ] || echo "  <none>"
    echo
    echo "recent deploy history:"
    if [ -f "$HISTORY_FILE" ]; then
        tail -10 "$HISTORY_FILE" | sed 's/^/  /'
    else
        echo "  <none>"
    fi
}

do_check_compose() {
    local tmpl="deploy/compose.deploy.template.yml"
    if [ ! -f "$COMPOSE_FILE" ]; then
        warn "no $COMPOSE_FILE on this host"
        [ -f "$tmpl" ] && log "install it with: cp $tmpl $COMPOSE_FILE"
        return 0
    fi
    [ -f "$tmpl" ] || return 0
    # Compare bodies only: the template carries a comment header explaining the
    # private-image and healthcheck decisions, and comments must not show up as
    # configuration drift on every single deploy.
    if diff -q <(grep -vE '^[[:space:]]*(#|$)' "$tmpl") \
               <(grep -vE '^[[:space:]]*(#|$)' "$COMPOSE_FILE") >/dev/null 2>&1; then
        ok "compose file matches the repo template"
        return 0
    fi
    warn "$COMPOSE_FILE differs from $tmpl (comments ignored) -- the server copy is configuration and is NOT overwritten"
    diff -u <(grep -vE '^[[:space:]]*(#|$)' "$tmpl") \
            <(grep -vE '^[[:space:]]*(#|$)' "$COMPOSE_FILE") 2>/dev/null | head -60 | sed 's/^/    /' || true
    warn "reconcile by hand if the difference is not intentional"
}

do_verify() {
    require_compose
    local rc=0 actual
    wait_healthy || rc=1
    check_http || rc=1

    # An image built before this mechanism existed carries no stamp. That is not
    # a stale-image failure -- it just means this check cannot speak yet. A
    # stamp that is present but different IS a failure and is handled below.
    actual="$(image_stamp)"
    if [ -z "$actual" ]; then
        warn "the running image carries no build stamp (it predates this check)"
        warn "the next deploy will rebuild it and enable the check"
    else
        verify_stamp "$(cat "$STAMP_FILE" 2>/dev/null || echo '<no stamp file>')" || rc=1
    fi
    verify_fingerprint || rc=1
    if [ "$(image_id)" != "$(running_image_id)" ]; then
        err "container is not running the current ${IMAGE} image (stale image)"
        rc=1
    else
        ok "container is running the current ${IMAGE} image"
    fi
    return $rc
}

# ------------------------------------------------------------
# dispatch
# ------------------------------------------------------------
cmd="${1:-build}"
[ $# -gt 0 ] && shift

case "$cmd" in
    build)       do_build "${1:-}" ;;
    rollback)    rollback_to "${1:-}" ;;
    status)      do_status ;;
    verify)      do_verify ;;
    check-compose) do_check_compose ;;
    fingerprint) echo "host=$(host_fingerprint) image=$(container_fingerprint)" ;;
    *)
        err "unknown command: $cmd"
        sed -n '25,32p' "$0" >&2
        exit 2
        ;;
esac
