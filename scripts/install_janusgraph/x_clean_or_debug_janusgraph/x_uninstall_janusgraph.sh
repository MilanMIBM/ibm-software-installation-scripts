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
Remove a JanusGraph instance. Never touches HCD or its custom resources.

  x_uninstall_janusgraph.sh [--purge-data] [--delete-namespace] [--yes] [--dry-run] [--backend ...]

Deletes every object labelled app.kubernetes.io/managed-by=janusgraph-scripts and
app.kubernetes.io/instance=<name> in the instance's namespace (Deployment, Service, Route, PDB,
PVC, Secrets), plus the CQL allow-NetworkPolicy the install created in the HCD namespace.

  --purge-data         ALSO drop every HCD keyspace the instance's CQL role owns (configmgmt,
                       credentials, all graphs, probe) and the role itself. All graph data is lost.
                       Lists them first and asks you to type the instance name.
  --delete-namespace   Delete the namespace too, only when it carries our label.
  --yes                Skip the typed confirmation of --purge-data.
  --dry-run            Print what would be removed.
Without --purge-data your graph data stays in HCD and a re-install picks it up again.
USAGE
}
PURGE=false DELNS=false YES=false DRY=false
while (( $# )); do
    case "$1" in
        --purge-data) PURGE=true; shift ;;
        --delete-namespace) DELNS=true; shift ;;
        --yes) YES=true; shift ;;
        --dry-run) DRY=true; shift ;;
        --backend) export JANUSGRAPH_BACKEND="${2:?--backend needs wxd, mc or external}"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) jg_die "Unknown option: $1 (see --help)" ;;
    esac
done
jg_require_config
eval "${OC_LOGIN}"
NS="${JANUSGRAPH_NAMESPACE}" N="${JANUSGRAPH_NAME}"
SEL="app.kubernetes.io/managed-by=janusgraph-scripts,app.kubernetes.io/instance=${N}"
ROLE="${JANUSGRAPH_CQL_USER:-${JANUSGRAPH_KEYSPACE_PREFIX}}"

# Keyspaces owned by the role: gathered before anything is removed.
KSS=()
if ${PURGE}; then
    jg_resolve_backend
    T="$(h_private_tmpdir "${TMPDIR:-/tmp}")"; trap 'rm -rf "${T}"' EXIT
    print -r -- "LIST ALL PERMISSIONS OF \"${ROLE}\";" > "${T}/list.cql"
    KSS=(${(u)${(f)"$(jg_cql_exec "${JG_HCD_NS}" "${JG_SUPERUSER_SECRET}" "${T}/list.cql" 2>/dev/null \
        | grep -o '<keyspace [A-Za-z0-9_]*>' | sed 's/<keyspace \(.*\)>/\1/')"}})
    KSS=(${KSS:#(system*|reaper_db|data_endpoint_auth)})
fi

jg_info "Objects of instance ${N} in ${NS}:"
oc get deploy,svc,route,pdb,pvc,secret -n "${NS}" -l "${SEL}" -o name 2>/dev/null | sed 's/^/  /' || true
NPS="$(oc get networkpolicy -A -l "${SEL}" -o json 2>/dev/null | jq -r '.items[]? | "\(.metadata.namespace) \(.metadata.name)"' || true)"
[[ -n "${NPS}" ]] && print -r -- "${NPS}" | sed 's/^/  networkpolicy /'
if ${PURGE}; then
    print -r -- "  HCD role: ${ROLE}"
    (( ${#KSS} )) && print -r -- "  HCD keyspaces to DROP: ${KSS[*]}" || print -r -- "  HCD keyspaces to DROP: none"
fi
if ${DRY}; then jg_info "[dry-run] nothing changed."; exit 0; fi

${PURGE} && ju_confirm_typed "This DROPS the keyspaces above with all graph data, and the role ${ROLE}." "${N}" "${YES}"

oc delete deploy,svc,route,pdb,pvc,secret -n "${NS}" -l "${SEL}" --ignore-not-found
if [[ -n "${NPS}" ]]; then
    print -r -- "${NPS}" | while read -r nns nname; do oc delete networkpolicy "${nname}" -n "${nns}" --ignore-not-found; done
fi
if ${DELNS}; then
    if [[ "$(oc get namespace "${NS}" -o jsonpath='{.metadata.labels.app\.kubernetes\.io/managed-by}' 2>/dev/null)" == janusgraph-scripts ]]; then
        oc delete namespace "${NS}" --wait=false
    else
        jg_warn "Namespace ${NS} is not labelled managed-by=janusgraph-scripts - left in place."
    fi
fi
if ${PURGE}; then
    n=0
    for ks in "${KSS[@]}"; do
        n=$(( n + 1 )); jg_info "[${n}/${#KSS}] DROP KEYSPACE ${ks}"
        print -r -- "DROP KEYSPACE IF EXISTS \"${ks}\";" > "${T}/drop.cql"
        # A DROP KEYSPACE can hit the client-side timeout while the schema change still completes:
        # retry, and treat "keyspace gone" as success.
        _dropped=false
        for _try in 1 2 3 4; do
            jg_cql_exec "${JG_HCD_NS}" "${JG_SUPERUSER_SECRET}" "${T}/drop.cql" >/dev/null 2>&1 && { _dropped=true; break; }
            print -r -- "SELECT keyspace_name FROM system_schema.keyspaces WHERE keyspace_name = '${ks}';" > "${T}/chk.cql"
            _chk="$(jg_cql_exec "${JG_HCD_NS}" "${JG_SUPERUSER_SECRET}" "${T}/chk.cql" 2>/dev/null || true)"
            if [[ -n "${_chk}" && "${_chk}" != *"${ks}"* ]]; then _dropped=true; break; fi
            sleep 15
        done
        ${_dropped} || jg_die "Could not drop keyspace ${ks} after 4 attempts."
    done
    print -r -- "DROP ROLE IF EXISTS \"${ROLE}\";" > "${T}/droprole.cql"
    jg_cql_exec "${JG_HCD_NS}" "${JG_SUPERUSER_SECRET}" "${T}/droprole.cql" >/dev/null
    jg_info "Dropped ${#KSS} keyspace(s) and role ${ROLE}."
else
    jg_info "HCD keyspaces and the role ${ROLE} were kept (use --purge-data to drop them)."
fi
jg_info "Instance ${N} removed."
