#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

SECONDS=0
trap '(( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
# --- Config target: only configs/janusgraph_config/janusgraph_vars.sh is in scope ---
export ENV_TARGET="${ENV_TARGET:-janusgraph}"
# --- Universal env load: walk up to repo root (env_bootstrap.sh), source it once ---
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; source "${_b}/env_bootstrap.sh"; unset _b
source "${_CP4D_REPO_ROOT}/src/helpers/janusgraph_helpers.sh"
jg_require_config


usage() {
    cat <<'USAGE'
Toggle access to Gremlin Server from outside the cluster. Each run flips the current state:
  Route absent   -> create the edge-TLS Route (wss://<host>/gremlin), then check that an
                    unauthenticated request is rejected (401/403). If the server would answer
                    without credentials, the Route is removed again and the script fails.
  Route present  -> delete the Route (in-cluster Service only).
Afterwards the instance details file is refreshed (JANUSGRAPH_GREMLIN_PUBLIC_URL set or cleared).

Clients always need the Gremlin user and password from the instance details file.
This changes the live cluster only. JANUSGRAPH_ENDPOINT_MODE in janusgraph_vars.sh is not edited,
so re-running 2.3_expose_gremlin.sh (or the install chain) applies that setting again.

  3.2_toggle_external_access.sh [--on | --off | --status] [--backend wxd|mc|external] [--dry-run]
    --on      expose, whatever the current state (no flip)
    --off     unexpose, whatever the current state (no flip)
    --status  print the current state and change nothing
USAGE
}
jg_parse_args "$@"
FORCE=toggle
for _a in "${JG_ARGS[@]}"; do
    case "${_a}" in
        -h|--help) usage; exit 0 ;;
        --on)      FORCE=on ;;
        --off)     FORCE=off ;;
        --status)  FORCE=status ;;
        *) usage >&2; jg_die "Unknown option: ${_a}" ;;
    esac
done

eval "${OC_LOGIN}"
jg_defaults
N="${JANUSGRAPH_NAME}"; NS="${JANUSGRAPH_NAMESPACE}"
OURS="app.kubernetes.io/managed-by=janusgraph-scripts,app.kubernetes.io/instance=${N}"

# Current state: "<managed-by>|<host>" of the Route named like the instance; empty = no Route.
_state="$(oc get route "${N}" -n "${NS}" --ignore-not-found \
    -o jsonpath='{.metadata.labels.app\.kubernetes\.io/managed-by}{"|"}{.spec.host}' 2>/dev/null || true)"
HOST=""
if [[ -n "${_state}" ]]; then
    [[ "${_state%%|*}" == janusgraph-scripts ]] \
        || jg_die "Route ${N} in ${NS} exists but was not created by these scripts - not touching it."
    HOST="${_state#*|}"
fi

if [[ "${FORCE}" == status ]]; then
    if [[ -n "${_state}" ]]; then
        jg_info "External access: ON  - wss://${HOST}/gremlin  (https://${HOST})"
    else
        jg_info "External access: OFF - in-cluster only: ws://${N}.${NS}.svc:8182/gremlin"
    fi
    exit 0
fi

if [[ "${FORCE}" == toggle ]]; then
    [[ -n "${_state}" ]] && ACTION=off || ACTION=on
else
    ACTION="${FORCE}"
fi

jg_rendered_dir; OUT="${REPLY}"
BACKEND_ARGS=(); [[ -n "${JANUSGRAPH_BACKEND:-}" ]] && BACKEND_ARGS=(--backend "${JANUSGRAPH_BACKEND}")

if [[ "${ACTION}" == on ]]; then
    if [[ -n "${_state}" ]]; then
        jg_info "Route already present (wss://${HOST}/gremlin) - re-applying it"
    fi
    if [[ ! -f "${OUT}/route.yaml" ]]; then
        jg_info "No rendered route.yaml yet - running 2.1_render_manifests.sh"
        ${JG_DRY_RUN} && { jg_info "(dry run) would render the manifests, apply ${OUT}/route.yaml and check authentication"; exit 0; }
        "${SCRIPT_DIR}/../2_deploy_janusgraph/2.1_render_manifests.sh" "${BACKEND_ARGS[@]}"
        [[ -f "${OUT}/route.yaml" ]] || jg_die "2.1 did not produce ${OUT}/route.yaml."
    fi
    if ${JG_DRY_RUN}; then
        oc apply --dry-run=server -f "${OUT}/route.yaml" >/dev/null 2>&1 || true
        jg_info "(dry run) would apply ${OUT}/route.yaml and check authentication"; exit 0
    fi
    oc apply -f "${OUT}/route.yaml" >/dev/null
    HOST="$(oc get route "${N}" -n "${NS}" -o jsonpath='{.spec.host}')"
    [[ -n "${HOST}" ]] || jg_die "Route ${N} has no host yet: oc get route ${N} -n ${NS} -o yaml"

    # The password check: no credentials must never get an answer. -k only because no secret is sent.
    code=""; _try=0
    while (( _try < 6 )); do
        _try=$(( _try + 1 ))
        code="$(curl -sk -m 15 -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' \
            -d '{"gremlin":"1"}' "https://${HOST}/" 2>/dev/null || true)"
        [[ "${code}" == (401|403|2[0-9][0-9]) ]] && break
        jg_info "Waiting for the router to serve https://${HOST} (HTTP ${code:-none}, try ${_try}/6)"
        sleep 5
    done
    case "${code}" in
        401|403) jg_info "Password check passed: a request without credentials got HTTP ${code}" ;;
        2[0-9][0-9])
            oc delete route -n "${NS}" -l "${OURS}" --ignore-not-found >/dev/null
            jg_die "A request WITHOUT credentials was answered (HTTP ${code}) - the server is not enforcing authentication. Route removed." ;;
        *) jg_warn "Could not confirm that unauthenticated requests are rejected (last HTTP ${code:-none}). Check: curl -sk -X POST https://${HOST}/ -d '{\"gremlin\":\"1\"}'" ;;
    esac
    jg_info "External access: ON  - wss://${HOST}/gremlin  (https://${HOST})"
else
    if ${JG_DRY_RUN}; then jg_info "(dry run) would delete Route ${N} (${OURS})"; exit 0; fi
    oc delete route -n "${NS}" -l "${OURS}" --ignore-not-found
    jg_info "External access: OFF - in-cluster only: ws://${N}.${NS}.svc:8182/gremlin"
fi

# Keep the instance details file in step with the Route.
"${SCRIPT_DIR}/../2_deploy_janusgraph/2.4_get_instance_details.sh" "${BACKEND_ARGS[@]}"
