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
Prepare the JanusGraph namespace: create it (labelled), create Secret <name>-gremlin
(Gremlin Server user, password and token secret; generated once, kept on re-runs),
and, only when a NetworkPolicy in the HCD namespace selects the database pods, add an
allow-rule for CQL (9042) from the JanusGraph namespace. No SCC grant is needed: the
pod runs under restricted-v2.

  2.0_prepare_namespace.sh [--remove-policy] [--backend wxd|mc|external] [--dry-run]
USAGE
}
REMOVE_POLICY=false
jg_parse_args "$@"
for _a in "${JG_ARGS[@]}"; do
    case "${_a}" in
        --remove-policy) REMOVE_POLICY=true ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; jg_die "Unknown option: ${_a}" ;;
    esac
done

eval "${OC_LOGIN}"
jg_load_target
POLICY="allow-janusgraph-cql-${JANUSGRAPH_NAME}"
if ${REMOVE_POLICY}; then
    oc delete networkpolicy "${POLICY}" -n "${JG_HCD_NS}" --ignore-not-found
    exit 0
fi

jg_ensure_namespace
JG_SV_username="${JANUSGRAPH_GREMLIN_USER}" jg_ensure_secret "${JANUSGRAPH_NAME}-gremlin" username password hmacSecret

[[ "${JANUSGRAPH_IMAGE_SOURCE}" == public ]] \
    || jg_warn "JANUSGRAPH_IMAGE_SOURCE=${JANUSGRAPH_IMAGE_SOURCE}: the cluster pull secret must cover ${JANUSGRAPH_PRIVATE_REGISTRY_HOST:-the registry} (private_registry_mirroring 3.x)."

# A NetworkPolicy that isolates the Cassandra pods (empty selector, or one that names the Cassandra cluster label)
# would block 9042 from our namespace. Creating our own allow-policy in the HCD namespace is dangerous when nothing
# isolates the pods yet: a policy that selects pods blocks every ingress it does not list (Data API, CQL router, cqlsh).
# So it is opt-in: JANUSGRAPH_ALLOW_CQL_NETWORKPOLICY=true. Without it this step only warns.
if [[ "${JANUSGRAPH_BACKEND}" != external ]] && oc get networkpolicy -n "${JG_HCD_NS}" -o json 2>/dev/null \
    | jq -e '[.items[]? | select((.spec.policyTypes // []) | index("Ingress"))
        | select((.spec.podSelector | (. == null or . == {})) or (.spec.podSelector.matchLabels // {} | has("cassandra.datastax.com/cluster"))
                 or ([.spec.podSelector.matchExpressions[]? | .key] | index("cassandra.datastax.com/cluster")))] | length > 0' >/dev/null; then
    jg_rendered_dir; OUT="${REPLY}"
    jg_render "${JG_TEMPLATES}/k8s/networkpolicy-allow-cql.yaml.j2" "${OUT}/networkpolicy-allow-cql.yaml"
    if [[ "${JANUSGRAPH_ALLOW_CQL_NETWORKPOLICY:-false}" == true ]] && ! ${JG_DRY_RUN}; then
        oc apply -f "${OUT}/networkpolicy-allow-cql.yaml" >/dev/null
        jg_info "NetworkPolicy ${JG_HCD_NS}/${POLICY} allows CQL from ${JANUSGRAPH_NAMESPACE}"
    else
        jg_warn "A NetworkPolicy in ${JG_HCD_NS} isolates the database pods; CQL from ${JANUSGRAPH_NAMESPACE} may be blocked."
        jg_warn "Review ${OUT}/networkpolicy-allow-cql.yaml, then apply it, or re-run with JANUSGRAPH_ALLOW_CQL_NETWORKPOLICY=true."
    fi
else
    jg_info "No NetworkPolicy isolates the HCD pods in ${JG_HCD_NS} - CQL needs no allow-rule (none created)"
fi
