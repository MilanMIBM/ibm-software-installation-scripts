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
Write the instance details file (endpoints, Gremlin credentials, graphs, traversal
names) and print a Python connection example. The file is 0600; with the wxd backend it
goes through the CP4D instance-details store (and the vault, when enabled).

  2.4_get_instance_details.sh [--backend wxd|mc|external] [--dry-run]
USAGE
}
jg_parse_args "$@"
for _a in "${JG_ARGS[@]}"; do case "${_a}" in -h|--help) usage; exit 0 ;; *) usage >&2; jg_die "Unknown option: ${_a}" ;; esac; done

eval "${OC_LOGIN}"
jg_defaults
N="${JANUSGRAPH_NAME}"; NS="${JANUSGRAPH_NAMESPACE}"
INTERNAL="ws://${N}.${NS}.svc:8182/gremlin"
HTTP="http://${N}.${NS}.svc:8182"
PUBLIC=""; PUBLIC_HTTP=""
HOST="$(oc get route "${N}" -n "${NS}" -o jsonpath='{.spec.host}' 2>/dev/null || true)"
# The Route itself is the truth (3.2_toggle_external_access.sh can add or remove it regardless of the configured mode).
[[ -n "${HOST}" ]] && { PUBLIC="wss://${HOST}/gremlin"; PUBLIC_HTTP="https://${HOST}"; }
USER_="$(jg_secret "${N}-gremlin" username)"; PASS_="$(jg_secret "${N}-gremlin" password)"
GRAPHS="${JANUSGRAPH_GRAPHS}"
if ! ${JG_DRY_RUN} && [[ -n "$(jg_pods 2>/dev/null)" ]]; then
    LIVE="$(jg_graph_names 2>/dev/null | paste -sd, - || true)"; [[ -n "${LIVE}" ]] && GRAPHS="${LIVE}"
fi
TRAVERSALS="${(j:,:)${(@)${(s:,:)GRAPHS}/%/_traversal}}"

KV=("JANUSGRAPH_GREMLIN_INTERNAL_URL=${INTERNAL}" "JANUSGRAPH_GREMLIN_HTTP_URL=${HTTP}"
    "JANUSGRAPH_GREMLIN_PUBLIC_URL=${PUBLIC}" "JANUSGRAPH_GREMLIN_PUBLIC_HTTP_URL=${PUBLIC_HTTP}"
    "JANUSGRAPH_GREMLIN_USER=${USER_}" "JANUSGRAPH_GREMLIN_PASSWORD=${PASS_}"
    "JANUSGRAPH_GRAPHS=${GRAPHS}" "JANUSGRAPH_TRAVERSALS=${TRAVERSALS}"
    "JANUSGRAPH_INSTANCE_NAMESPACE=${NS}" "JANUSGRAPH_INSTANCE_KEYSPACE_PREFIX=${JANUSGRAPH_KEYSPACE_PREFIX}"
    "JANUSGRAPH_INSTANCE_CQL_USER=${JANUSGRAPH_CQL_USER}" "JANUSGRAPH_INSTANCE_VERSION=${JANUSGRAPH_VERSION}")
if ${JG_DRY_RUN}; then
    jg_info "(dry run) would write instance details:"
    printf '    %s\n' "${(@)KV:#JANUSGRAPH_GREMLIN_PASSWORD=*}"
else
    jg_write_instance_details "${KV[@]}"
    jg_info "Instance details: ${REPLY#${_CP4D_REPO_ROOT}/}"
fi
FIRST="${${(s:,:)GRAPHS}[1]}"
cat <<EOF

Connect (Python, pip install gremlinpython==3.8.*; use the per-graph traversal source ${FIRST}_traversal;
tokens work over HTTP only, WebSocket clients use username/password):

  from gremlin_python.driver.client import Client
  from gremlin_python.driver.serializer import GraphBinarySerializersV1
  c = Client("${PUBLIC:-${INTERNAL}}", "${FIRST}_traversal", username="<JANUSGRAPH_GREMLIN_USER>", password="<JANUSGRAPH_GREMLIN_PASSWORD>",
             message_serializer=GraphBinarySerializersV1())
  print(c.submit("${FIRST}_traversal.V().count()").all().result())

Graphs: ${GRAPHS}   (traversal sources: ${TRAVERSALS})
EOF
