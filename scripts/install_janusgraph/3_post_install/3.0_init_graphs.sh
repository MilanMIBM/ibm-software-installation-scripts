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
Initialise the graphs of a running JanusGraph: close stale instances, create or update
the ConfiguredGraphFactory template (set up server-side, no password in a request), then
create every graph in JANUSGRAPH_GRAPHS (one request per graph, about 30 s each, existing
graphs are skipped), check the replication of the keyspaces, and run optional schema
files ${JANUSGRAPH_CONFIG_DIR}/schema/<graph>/*.groovy (binding graphName).

  3.0_init_graphs.sh [--graphs a,b] [--backend wxd|mc|external] [--dry-run]

Exit 3: no HCD datacenter yet.
USAGE
}
GRAPHS_OVERRIDE=""
jg_parse_args "$@"
set -- "${JG_ARGS[@]}"
while (( $# )); do
    case "$1" in
        --graphs) GRAPHS_OVERRIDE="${2:?--graphs needs a comma list}"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; jg_die "Unknown option: $1" ;;
    esac
done
[[ -n "${GRAPHS_OVERRIDE}" ]] && export JANUSGRAPH_GRAPHS="${GRAPHS_OVERRIDE}"

eval "${OC_LOGIN}"
jg_load_target
jg_rendered_dir; OUT="${REPLY}"
if [[ ! -f "${OUT}/template-extra.properties" ]]; then
    jg_render "${JG_TEMPLATES}/template-extra.properties.j2" "${OUT}/template-extra.properties"
fi
EXTRA="$(grep -v -E '^[[:space:]]*(#|$)' "${OUT}/template-extra.properties" \
    | jq -Rn '[inputs | capture("^(?<k>[^=]+)=(?<v>.*)$")] | map({(.k): .v}) | add // {}' -c)"
GRAPHS=(${(s:,:)JANUSGRAPH_GRAPHS}); GRAPHS=("${(@)GRAPHS// /}")

if ${JG_DRY_RUN}; then
    jg_info "(dry run) would close stale instances, set the graph template (${EXTRA}),"
    jg_info "(dry run) create graph(s): ${GRAPHS[*]}, check replication NTS {${JG_NTS_DC}: ${JG_RF}}, run schema files in ${JG_CONFIG_DIR}/schema/"
    exit 0
fi

_jg_first_pod; POD="${REPLY}"
jg_info "Closing stale instances"
jg_close_stale >/dev/null
_jg_groovy init_template
jg_info "Graph template: $(jg_gremlin "${POD}" "${REPLY}" "$(jq -cn --arg e "${EXTRA}" '{extraJson: $e}')" | jq -r '.[0] // empty')"

n=${#GRAPHS}; i=0
for g in "${GRAPHS[@]}"; do
    (( ++i ))
    jg_info "Graph ${g} (${i}/${n}, $(( i * 100 / n ))%)"
    jg_graph_create "${g}"
done
jg_keyspace_rf_check || true

SCHEMA_DIR="${JG_CONFIG_DIR}/schema"
for g in "${GRAPHS[@]}"; do
    for f in "${SCHEMA_DIR}/${g}"/*.groovy(N); do
        jg_info "Schema ${g}: ${f:t}"
        jg_gremlin "${POD}" "${f}" "$(jq -cn --arg g "${g}" '{graphName: $g}')" >/dev/null
    done
done
jg_info "Graphs ready: ${GRAPHS[*]}"
