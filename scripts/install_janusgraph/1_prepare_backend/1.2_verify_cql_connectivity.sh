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
Check that the JanusGraph CQL role works: log in as it, read the data center, and
create and drop a probe keyspace (<prefix>_probe) with the replication JanusGraph
will use. With the gateway route (JANUSGRAPH_CQL_ROUTE=gateway) it also builds the
gateway's Secure Connect Bundle into Secret <name>-scb in the JanusGraph namespace.

  1.2_verify_cql_connectivity.sh [--backend wxd|mc|external] [--dry-run]
USAGE
}
jg_parse_args "$@"
for _a in "${JG_ARGS[@]}"; do case "${_a}" in -h|--help) usage; exit 0 ;; *) usage >&2; jg_die "Unknown option: ${_a}" ;; esac; done

eval "${OC_LOGIN}"
jg_load_target
SECRET="${JANUSGRAPH_NAME}-cql"
PROBE="${JANUSGRAPH_KEYSPACE_PREFIX}_probe"
WORK="$(h_private_tmpdir "${JG_CONFIG_DIR}")"
trap 'rm -rf "${WORK}"; (( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

cat > "${WORK}/q.cql" <<CQL
SELECT data_center FROM system.local;
CREATE KEYSPACE IF NOT EXISTS ${PROBE} WITH replication = {'class': 'NetworkTopologyStrategy', '${JG_NTS_DC}': ${JG_RF}};
DROP KEYSPACE ${PROBE};
CQL

if [[ "${JANUSGRAPH_CQL_ROUTE}" == gateway ]]; then
    jg_gateway_name; GW="${REPLY}"
    if ${JG_DRY_RUN}; then
        jg_info "(dry run) would build the Secure Connect Bundle of gateway ${JG_HCD_NS}/${GW} into Secret ${JANUSGRAPH_NAME}-scb"
    else
        oc get cqlconnectivities.missioncontrol.datastax.com "${GW}" -n "${JG_HCD_NS}" >/dev/null 2>&1 \
            || jg_die "No CQL gateway ${JG_HCD_NS}/${GW}. Create it first (MC: 3_post_install/3.3_create_cql_gateway.sh, wxd: 5_2_prep_datastax_hcd_cql_gateway.sh) or set JANUSGRAPH_CQL_GATEWAY_NAME."
        META_HOST="$(oc get route -n "${JG_HCD_NS}" -o json | jq -r --arg g "${GW}" \
            '.items[] | select(.metadata.labels["missioncontrol.datastax.com/cql-connectivity"] == $g and (.spec.host | startswith("metadata."))) | .spec.host' | head -1)"
        [[ -n "${META_HOST}" ]] || jg_die "No metadata Route for gateway ${GW} in ${JG_HCD_NS}."
        mc_cql_gateway_scb "${JG_HCD_NS}" "${GW}" "${META_HOST}" "${WORK}/scb.zip" "${WORK}"
        GW_DC="${REPLY}"
        [[ "${GW_DC}" == "${JG_LOCAL_DC}" ]] || jg_warn "Gateway local DC is '${GW_DC}', config says '${JG_LOCAL_DC}': set JG_GATEWAY_LOCAL_DC=${GW_DC} in janusgraph_vars.sh."
        jg_ensure_namespace
        oc create secret generic "${JANUSGRAPH_NAME}-scb" -n "${JANUSGRAPH_NAMESPACE}" --from-file=scb.zip="${WORK}/scb.zip" \
            --dry-run=client -o yaml \
            | oc label --local -f - app.kubernetes.io/managed-by=janusgraph-scripts "app.kubernetes.io/instance=${JANUSGRAPH_NAME}" \
                app.kubernetes.io/part-of=janusgraph -o yaml \
            | oc apply -f - >/dev/null
        jg_info "Secret ${JANUSGRAPH_NAME}-scb written (bundle host ${MC_CQL_GATEWAY_BUNDLE_HOST:-?})"
    fi
fi

if ${JG_DRY_RUN}; then
    jg_info "(dry run) would run as role ${JANUSGRAPH_CQL_USER}:"; sed 's/^/    /' "${WORK}/q.cql"; exit 0
fi
oc get secret "${SECRET}" -n "${JANUSGRAPH_NAMESPACE}" >/dev/null 2>&1 || jg_die "Secret ${SECRET} not found - run 1.1_prepare_hcd_role.sh."
OUT="$(jg_cql_exec "${JANUSGRAPH_NAMESPACE}" "${SECRET}" "${WORK}/q.cql")" \
    || jg_die "Login or probe keyspace failed for role ${JANUSGRAPH_CQL_USER} (is the role created? 1.1_prepare_hcd_role.sh)."
print -r -- "${OUT}" | grep -qw "${JG_NTS_DC}" || jg_die "Probe did not report data center ${JG_NTS_DC}:\n${OUT}"
jg_info "CQL OK as ${JANUSGRAPH_CQL_USER}: data center ${JG_NTS_DC}, keyspace creation with NTS {${JG_NTS_DC}: ${JG_RF}} works"
