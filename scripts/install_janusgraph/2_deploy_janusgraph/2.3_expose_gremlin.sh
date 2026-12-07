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
Expose Gremlin Server according to JANUSGRAPH_ENDPOINT_MODE:
  local    no Route (in-cluster Service only); removes this instance's Route if present
  public   edge-TLS Route (router timeout annotation from JANUSGRAPH_ROUTE_TIMEOUT)
  both     Service and Route
Requires the rendered files from 2.1 for public/both.

  2.3_expose_gremlin.sh [--backend wxd|mc|external] [--dry-run]
USAGE
}
jg_parse_args "$@"
for _a in "${JG_ARGS[@]}"; do case "${_a}" in -h|--help) usage; exit 0 ;; *) usage >&2; jg_die "Unknown option: ${_a}" ;; esac; done

eval "${OC_LOGIN}"
jg_defaults
jg_rendered_dir; OUT="${REPLY}"
case "${JANUSGRAPH_ENDPOINT_MODE}" in
    local)
        if ${JG_DRY_RUN}; then jg_info "(dry run) mode local: would delete Route ${JANUSGRAPH_NAME} if it is ours"; exit 0; fi
        oc delete route -n "${JANUSGRAPH_NAMESPACE}" -l "app.kubernetes.io/managed-by=janusgraph-scripts,app.kubernetes.io/instance=${JANUSGRAPH_NAME}" --ignore-not-found
        jg_info "Endpoint mode local: Gremlin at ws://${JANUSGRAPH_NAME}.${JANUSGRAPH_NAMESPACE}.svc:8182/gremlin (in-cluster only)" ;;
    public|both)
        [[ -f "${OUT}/route.yaml" ]] || jg_die "No ${OUT}/route.yaml - run 2.1_render_manifests.sh first."
        if ${JG_DRY_RUN}; then
            oc apply --dry-run=server -f "${OUT}/route.yaml" >/dev/null 2>&1 || true
            jg_info "(dry run) mode ${JANUSGRAPH_ENDPOINT_MODE}: would apply ${OUT}/route.yaml"; exit 0
        fi
        oc apply -f "${OUT}/route.yaml" >/dev/null
        HOST="$(oc get route "${JANUSGRAPH_NAME}" -n "${JANUSGRAPH_NAMESPACE}" -o jsonpath='{.spec.host}')"
        jg_info "Endpoint mode ${JANUSGRAPH_ENDPOINT_MODE}: https://${HOST}  (WebSocket: wss://${HOST}/gremlin)" ;;
esac
