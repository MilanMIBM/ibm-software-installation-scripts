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
Create the CQL role JanusGraph connects as (JANUSGRAPH_CQL_USER) and grant it
CREATE on all keyspaces, so JanusGraph creates its own keyspaces (the generated
config always carries NetworkTopologyStrategy and the replication factor).
The role's password is generated once into Secret <name>-cql in the JanusGraph
namespace and kept on re-runs. The role is never a superuser.

  1.1_prepare_hcd_role.sh [--rotate] [--remove [--yes]] [--backend wxd|mc|external] [--dry-run]

  --rotate   new password for the role and the Secret. Graphs store the password:
             when graphs exist, use x_janusgraph_admin.sh --rotate-password cql
  --remove   drop the role and its Secret (keyspaces stay)
  --yes      no confirmation prompt for --remove
USAGE
}
ROTATE=false; REMOVE=false; YES=false
jg_parse_args "$@"
for _a in "${JG_ARGS[@]}"; do
    case "${_a}" in
        --rotate) ROTATE=true ;;
        --remove) REMOVE=true ;;
        --yes)    YES=true ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; jg_die "Unknown option: ${_a}" ;;
    esac
done

eval "${OC_LOGIN}"
jg_load_target
ROLE="${JANUSGRAPH_CQL_USER}"
SECRET="${JANUSGRAPH_NAME}-cql"
WORK="$(h_private_tmpdir "${JG_CONFIG_DIR}")"
trap 'rm -rf "${WORK}"; (( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

if ${REMOVE}; then
    if ! ${YES} && ! ${JG_DRY_RUN}; then
        read -r "ans?Drop CQL role ${ROLE} on ${JG_HCD_NS}/${JG_HCD_DC} and delete Secret ${SECRET}? Keyspaces stay. Type the role name: "
        [[ "${ans}" == "${ROLE}" ]] || jg_die "Not confirmed."
    fi
    print -r -- "DROP ROLE IF EXISTS \"${ROLE}\";" > "${WORK}/q.cql"
    if ${JG_DRY_RUN}; then jg_info "(dry run) would run: $(<"${WORK}/q.cql")"; exit 0; fi
    jg_cql_exec "${JG_HCD_NS}" "${JG_SUPERUSER_SECRET}" "${WORK}/q.cql" >/dev/null
    oc delete secret "${SECRET}" -n "${JANUSGRAPH_NAMESPACE}" --ignore-not-found
    jg_info "Role ${ROLE} dropped"
    exit 0
fi

# The Secret first (it holds the password the CQL below sets); --rotate replaces the value.
jg_ensure_namespace
if ${ROTATE} && ! ${JG_DRY_RUN} && oc get secret "${SECRET}" -n "${JANUSGRAPH_NAMESPACE}" >/dev/null 2>&1; then
    oc delete secret "${SECRET}" -n "${JANUSGRAPH_NAMESPACE}" >/dev/null
    jg_info "Rotating the password of ${ROLE}"
fi
JG_SV_username="${ROLE}" jg_ensure_secret "${SECRET}" username password
if ${JG_DRY_RUN}; then
    PW="<password-from-Secret-${SECRET}>"
else
    PW="$(jg_secret "${SECRET}" password)"
    [[ -n "${PW}" ]] || jg_die "Secret ${SECRET} has no password."
fi

# Create the role if missing, keep its password equal to the Secret's, allow keyspace creation only.
# HCD refuses a second password change on a role within 5 s ("can only be changed every 5000ms"), so a freshly
# created role must not be ALTERed right away: ALTER only a role that already existed.
ROLE_EXISTS=false
if ! ${JG_DRY_RUN}; then
    print -r -- "SELECT role FROM system_auth.roles WHERE role = '${ROLE}';" > "${WORK}/chk.cql"
    _chk="$(jg_cql_exec "${JG_HCD_NS}" "${JG_SUPERUSER_SECRET}" "${WORK}/chk.cql")"
    print -r -- "${_chk}" | grep -qE "^[[:space:]]*${ROLE}[[:space:]]*$" && ROLE_EXISTS=true
fi
{
    if ${ROLE_EXISTS}; then
        print -r -- "ALTER ROLE \"${ROLE}\" WITH PASSWORD = '${PW}' AND LOGIN = true;"
    else
        print -r -- "CREATE ROLE IF NOT EXISTS \"${ROLE}\" WITH PASSWORD = '${PW}' AND LOGIN = true;"
    fi
    print -r -- "GRANT CREATE ON ALL KEYSPACES TO \"${ROLE}\";"
} > "${WORK}/q.cql"
if ${JG_DRY_RUN}; then
    jg_info "(dry run) would run as ${JG_SUPERUSER_SECRET} on ${JG_HCD_NS}/${JG_HCD_DC}:"
    sed -E "s/PASSWORD = '[^']*'/PASSWORD = '***'/" "${WORK}/q.cql" | sed 's/^/    /'
    exit 0
fi
jg_cql_exec "${JG_HCD_NS}" "${JG_SUPERUSER_SECRET}" "${WORK}/q.cql" >/dev/null
jg_info "Role ${ROLE} ready on ${JG_HCD_NS}/${JG_HCD_DC} (CREATE on all keyspaces); password in Secret ${JANUSGRAPH_NAMESPACE}/${SECRET}"
${ROTATE} && jg_warn "Existing graphs store the old password: run x_janusgraph_admin.sh --rotate-password cql, or re-run 2.1/2.2/3.0."
exit 0
