#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

SECONDS=0
trap '(( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
export ENV_TARGET="${ENV_TARGET:-janusgraph}"
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; source "${_b}/env_bootstrap.sh"; unset _b
source "${_CP4D_REPO_ROOT}/src/helpers/janusgraph_helpers.sh"
source "${_CP4D_REPO_ROOT}/src/helpers/janusgraph_util_helpers.sh"

usage() {
    cat <<'USAGE'
Show the state of a JanusGraph instance (read-only).

  x_janusgraph_status.sh [--once] [--backend wxd|mc|external]

Prints: pods (ready, restarts, image), endpoints, graphs, open instances vs running pods
(stale ones block index changes: fix with x_janusgraph_admin.sh --close-stale), keyspace
replication against the expected NetworkTopologyStrategy settings, and Lucene volume usage.
--once is accepted for symmetry with the other dashboards (this script never loops).
USAGE
}
while (( $# )); do
    case "$1" in
        --once) shift ;;
        --backend) export JANUSGRAPH_BACKEND="${2:?--backend needs wxd, mc or external}"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) jg_die "Unknown option: $1 (see --help)" ;;
    esac
done
jg_require_config
eval "${OC_LOGIN}"
NS="${JANUSGRAPH_NAMESPACE}" N="${JANUSGRAPH_NAME}"

print -r -- "== Pods (${NS}, instance ${N})"
oc get pods -n "${NS}" -l "${JG_INSTANCE_SELECTOR}" -o json | jq -r '
    (.items // []) | if length == 0 then "  none" else .[] |
    "  \(.metadata.name)  ready=\(any(.status.conditions[]?; .type == "Ready" and .status == "True"))  restarts=\([.status.containerStatuses[]?.restartCount] | add // 0)  image=\((.spec.containers[0].image // "?") | split("/") | last | .[0:60])" end'
read -r DESIRED READY <<<"$(oc get deployment "${N}" -n "${NS}" -o jsonpath='{.spec.replicas} {.status.readyReplicas}' 2>/dev/null || true)"
print -r -- "  deployment: ${READY:-0}/${DESIRED:-?} ready"

print -r -- "== Endpoints"
print -r -- "  internal: ws://${N}.${NS}.svc:8182/gremlin  (http://${N}.${NS}.svc:8182)"
ROUTE="$(oc get route "${N}" -n "${NS}" -o jsonpath='{.spec.host}' 2>/dev/null || true)"
print -r -- "  public:   ${ROUTE:+https://${ROUTE}}${ROUTE:-none (endpoint mode local)}"

POD="$(jg_pods | head -1)"
if [[ -z "${POD}" ]]; then
    jg_warn "No ready pod - graphs, instances and index checks skipped."
else
    print -r -- "== Graphs"
    jg_graph_names | while read -r g; do print -r -- "  ${g}  (binding: ${g}_traversal)"; done
    print -r -- "== Open instances vs running pods"
    LIVE="$(jg_pods | jq -Rsc 'split("\n") | map(select(length > 0))')"
    _jg_groovy open_instances
    jg_gremlin "${POD}" "${REPLY}" "$(jq -cn --argjson l "${LIVE}" '{live: $l}')" | jq -r '
        .[0] | to_entries[] | "  \(.key): \(.value.open | length) open, \(.value.stale | length) stale" + (if (.value.stale | length) > 0 then "  <-- run x_janusgraph_admin.sh --close-stale" else "" end)'
    if oc get pvc "${N}-index" -n "${NS}" >/dev/null 2>&1; then
        print -r -- "== Lucene index volume"
        oc exec -n "${NS}" "${POD}" -- df -h "${JG_INDEX_DIR_ROOT}" 2>/dev/null | sed 's/^/  /' || jg_warn "df failed"
    fi
fi

print -r -- "== Keyspaces (replication)"
if ( jg_resolve_backend >/dev/null; jg_discover_local_dc >/dev/null; jg_rf >/dev/null
     [[ -n "${POD}" ]] && JANUSGRAPH_GRAPHS="$(jg_graph_names | paste -sd, -)"
     jg_keyspace_rf_check ); then :; else
    jg_warn "HCD backend not reachable with this config - replication check skipped."
fi
