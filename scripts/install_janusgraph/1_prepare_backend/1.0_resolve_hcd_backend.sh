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
Resolve the HCD datacenter JanusGraph will use and print what was found: backend,
namespace, cluster, data center, version, size, replication factor, CQL host and
route. Checks that HCD (2.0+) and JanusGraph (1.2+) are a supported pair. Read-only.

  1.0_resolve_hcd_backend.sh [--backend wxd|mc|external] [--dry-run]

Exit 3: no HCD datacenter exists yet (what to do next is printed).
USAGE
}
jg_parse_args "$@"
for _a in "${JG_ARGS[@]}"; do case "${_a}" in -h|--help) usage; exit 0 ;; *) usage >&2; jg_die "Unknown option: ${_a}" ;; esac; done

jg_load_target
print
printf '  %-22s %s\n' \
    "Backend" "${JANUSGRAPH_BACKEND}" \
    "HCD namespace" "${JG_HCD_NS}" \
    "HCD cluster" "${JG_HCD_CLUSTER}" \
    "Datacenter" "${JG_HCD_DC} (name ${JG_HCD_DC_NAME:-?}, NTS ${JG_NTS_DC})" \
    "HCD version" "${JG_HCD_SERVER_TYPE} ${JG_HCD_VERSION:-unknown}, ${JG_HCD_SIZE} node(s)" \
    "Replication factor" "${JG_RF}" \
    "CQL host" "${JG_CQL_HOST}:${JG_CQL_PORT}" \
    "CQL route" "${JANUSGRAPH_CQL_ROUTE} (driver local DC ${JG_LOCAL_DC})" \
    "JanusGraph" "${JANUSGRAPH_VERSION} (${JG_IMAGE})" \
    "Instance" "${JANUSGRAPH_NAME} in ${JANUSGRAPH_NAMESPACE}" \
    "Graphs" "${JANUSGRAPH_GRAPHS}" \
    "Index backend" "${JANUSGRAPH_INDEX_BACKEND}"
print
