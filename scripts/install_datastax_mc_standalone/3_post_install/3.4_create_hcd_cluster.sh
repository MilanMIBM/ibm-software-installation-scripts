#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

SECONDS=0
trap '(( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
# --- Config target: only configs/datastax_mc_config/datastax_mc_vars.sh is in scope ---
export ENV_TARGET="${ENV_TARGET:-datastax_mc}"
# --- Universal env load: walk up to repo root (env_bootstrap.sh), source it once ---
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; source "${_b}/env_bootstrap.sh"; unset _b
source "${_CP4D_REPO_ROOT}/src/helpers/datastax_mc_helpers.sh"   # mc_render_mcc, mc_*
mc_require_config

usage() {
    cat <<'EOF'
Create an HCD database cluster (a MissionControlCluster with one datacenter) in a
Mission Control project, the way the Mission Control UI does. Same sizing profiles
and CR as the watsonx.data script 4_5_provision_datastax_hcd.sh (shared renderer
mc_render_mcc). HCD 2.0 or newer only.

  3.4_create_hcd_cluster.sh [options]

Options:
  --project NS        Project namespace (default: MC_BASE_PROJECT). If it is not a
                      Mission Control project yet, 3.1_prepare_mc_projects.sh --create
                      prepares it first.
  --name NAME         Cluster name (default: hcd)
  --dc DC             Datacenter name (default: db); the DC resource is <name>-<dc>
  --size N            Nodes in the datacenter (default: 1)
  --version X.Y.Z     HCD server version (default: that of an existing datacenter
                      in the cluster, else 2.0.8)
  --profile P         Small | Medium | Large | custom (default: Small)
                      Small=4 CPU/24Gi/8Gi heap, Medium=16/60/16, Large=16/60/31;
                      override with DS_CPU, DS_MEMORY_GI, DS_HEAP_GI
  --storage-gi N      Data volume size (default: 10)
  --storage-class SC  Storage class (default: MC_STORAGE_CLASS)
  --no-auth           Do not enable authentication (default: on)
  --wait              Wait until the cluster is Ready (about 15-20 minutes)
  --dry-run           Render and validate (server dry run); change nothing
  --remove            Delete a cluster this script created (typed confirmation,
                      or --yes); its volumes and data go with it
  --yes               Skip the --remove confirmation
  -h, --help          Show this help

Exit 3: no Mission Control operator can reconcile the project (nothing created).

Writes configs/datastax_mc_config/datastax_mc_hcd_<name>_instance_details.sh
(in-cluster contact point, datacenter, superuser secret). Safe to re-run: an
existing cluster of that name is never re-applied.
EOF
}

PROJECT="" NAME="hcd" DC="db" SIZE=1 VERSION="" PROFILE="Small" STORAGE_GI=10 STORAGE_CLASS=""
AUTH=true WAIT=false DRY_RUN=false REMOVE=false YES=false
while (( $# )); do
    case "$1" in
        --project)       PROJECT="${2:?--project needs a namespace}"; shift 2 ;;
        --name)          NAME="${2:?--name needs a value}"; shift 2 ;;
        --dc)            DC="${2:?--dc needs a value}"; shift 2 ;;
        --size)          SIZE="${2:?--size needs a number}"; shift 2 ;;
        --version)       VERSION="${2:?--version needs a value}"; shift 2 ;;
        --profile)       PROFILE="${2:?--profile needs a value}"; shift 2 ;;
        --storage-gi)    STORAGE_GI="${2:?--storage-gi needs a number}"; shift 2 ;;
        --storage-class) STORAGE_CLASS="${2:?--storage-class needs a value}"; shift 2 ;;
        --no-auth)       AUTH=false; shift ;;
        --wait)          WAIT=true; shift ;;
        --dry-run)       DRY_RUN=true; shift ;;
        --remove)        REMOVE=true; shift ;;
        --yes)           YES=true; shift ;;
        -h|--help)       usage; exit 0 ;;
        *) mc_die "Unknown option: $1 (see --help)" ;;
    esac
done

PROJECT="${PROJECT:-${MC_BASE_PROJECT:-}}"
[[ -n "${PROJECT}" ]] || mc_die "No project: pass --project (MC_BASE_PROJECT is empty)."
for v in NAME DC; do
    [[ "${(P)v}" =~ '^[a-z]([a-z0-9-]{0,28}[a-z0-9])?$' ]] || mc_die "--${v:l} '${(P)v}' is not a valid name (lower-case letters, digits, '-'; max 30)."
done
[[ "${SIZE}" == <1-> && "${STORAGE_GI}" == <1-> ]] || mc_die "--size and --storage-gi must be positive numbers."
if [[ -n "${VERSION}" ]]; then
    [[ "${VERSION}" =~ '^[0-9]+\.[0-9]+\.[0-9]+$' ]] || mc_die "--version '${VERSION}' is not X.Y.Z."
    (( ${VERSION%%.*} >= 2 )) || mc_die "HCD ${VERSION} is not supported: HCD 2.0 or newer only."
fi

eval "${OC_LOGIN}"

MCC_RES=missioncontrolclusters.missioncontrol.datastax.com
PROJECT_LABEL="mission-control.datastax.com/is-project"
OWNER_LABEL="app.kubernetes.io/managed-by=datastax-mc-scripts"
DETAILS="${MC_CONFIG_DIR}/datastax_mc_hcd_${NAME}_instance_details.sh"

# --- Remove --------------------------------------------------------------------------------
if ${REMOVE}; then
    owner="$(oc get ${MCC_RES} "${NAME}" -n "${PROJECT}" -o jsonpath='{.metadata.labels.app\.kubernetes\.io/managed-by}' 2>/dev/null || true)"
    [[ -n "${owner}" ]] || mc_die "MissionControlCluster ${PROJECT}/${NAME} not found."
    [[ "${owner}" == datastax-mc-scripts ]] \
        || mc_die "${PROJECT}/${NAME} was not created by this script (no ${OWNER_LABEL} label) - delete it in the Mission Control UI."
    mc_warn "This deletes cluster ${PROJECT}/${NAME}, its datacenter and ALL its data volumes."
    if ! ${YES}; then
        printf 'Type the cluster name (%s) to confirm: ' "${NAME}"
        read -r reply
        [[ "${reply}" == "${NAME}" ]] || mc_die "Not confirmed - nothing deleted."
    fi
    oc delete ${MCC_RES} "${NAME}" -n "${PROJECT}"
    rm -f "${DETAILS}"
    mc_info "Cluster ${PROJECT}/${NAME} removed."
    exit 0
fi

# --- Project --------------------------------------------------------------------------------
oc get namespace "${PROJECT}" >/dev/null 2>&1 || mc_die "Namespace '${PROJECT}' not found."
if [[ "$(oc get namespace "${PROJECT}" -o jsonpath="{.metadata.labels.${PROJECT_LABEL//./\\.}}" 2>/dev/null || true)" != true ]]; then
    if ${DRY_RUN}; then
        mc_warn "${PROJECT} is not a Mission Control project yet - a real run would call 3.1_prepare_mc_projects.sh --create ${PROJECT} first."
    else
        mc_info "${PROJECT} is not a Mission Control project yet - preparing it (3.1)."
        "${SCRIPT_DIR}/3.1_prepare_mc_projects.sh" --create "${PROJECT}"
    fi
fi

# --- Guard: operators must reconcile this namespace -------------------------------------------
# The standalone chart runs one operator Deployment (<release>) with WATCH_NAMESPACE:
# empty ("" or unset) = every namespace, otherwise a comma list.
watched="$(oc get deploy "${MC_RELEASE_NAME}" -n "${MC_NAMESPACE}" \
    -o jsonpath='{range .spec.template.spec.containers[0].env[?(@.name=="WATCH_NAMESPACE")]}{.value}{end}' 2>/dev/null || true)"
watched="${watched//\"/}"
if [[ -n "${watched}" && ",${watched}," != *",${PROJECT},"* ]]; then
    mc_warn "The Mission Control operator watches only: ${watched}; '${PROJECT}' is not reconciled."
    mc_warn "A cluster created there is accepted and then ignored. Add it to global.watchNamespaces and upgrade the release."
    exit 3
fi
mc_info "Operator scope: ${watched:-all namespaces} - '${PROJECT}' is reconciled."

# --- Settings the renderer reads (DS_* names, shared with 4.5) -----------------------------------
case "${PROFILE:l}" in
    small)  _cpu=4;  _mem=24; _heap=8  ;;
    medium) _cpu=16; _mem=60; _heap=16 ;;
    large)  _cpu=16; _mem=60; _heap=31 ;;
    custom) _cpu=4;  _mem=24; _heap=8  ;;
    *) mc_die "--profile '${PROFILE}' is not valid. Use: Small | Medium | Large | custom" ;;
esac
export DS_CPU="${DS_CPU:-${_cpu}}" DS_MEMORY_GI="${DS_MEMORY_GI:-${_mem}}" DS_HEAP_GI="${DS_HEAP_GI:-${_heap}}"
(( DS_HEAP_GI < DS_MEMORY_GI )) || mc_die "DS_HEAP_GI (${DS_HEAP_GI}Gi) must be less than DS_MEMORY_GI (${DS_MEMORY_GI}Gi)."

if [[ -z "${VERSION}" ]]; then
    VERSION="$(oc get cassandradatacenters.cassandra.datastax.com -A \
        -o jsonpath='{range .items[?(@.spec.serverType=="hcd")]}{.spec.serverVersion}{"\n"}{end}' 2>/dev/null | sort -V | tail -1 || true)"
    VERSION="${VERSION:-2.0.8}"
    (( ${VERSION%%.*} >= 2 )) || VERSION="2.0.8"
fi
STORAGE_CLASS="${STORAGE_CLASS:-${MC_STORAGE_CLASS:-}}"
[[ -n "${STORAGE_CLASS}" ]] || mc_die "No storage class: pass --storage-class or set MC_STORAGE_CLASS."
oc get storageclass "${STORAGE_CLASS}" >/dev/null 2>&1 || mc_die "Storage class '${STORAGE_CLASS}' does not exist on this cluster."

export DS_CLUSTER_NAME="${NAME}" DS_DATACENTER_NAME="${DC}" DS_DC_RESOURCE_NAME="${NAME}-${DC}" DS_NAMESPACE="${PROJECT}" DS_RACK_NAME="${DS_RACK_NAME:-rack1}"
export DS_SERVER_TYPE=hcd DS_SERVER_VERSION="${VERSION}" DS_SIZE="${SIZE}"
export DS_STORAGE_GI="${STORAGE_GI}" DS_STORAGE_CLASS="${STORAGE_CLASS}"
export DS_AUTH_ENABLED="${AUTH}" DS_ENCRYPTION_ENABLED="${DS_ENCRYPTION_ENABLED:-true}" DS_REAPER_ENABLED="${DS_REAPER_ENABLED:-true}"
export DS_PRODUCT_VERSION="${DS_PRODUCT_VERSION:-${MC_VERSION}}" DS_CLOUDPAK_INSTANCE_ID=""

mc_info "Cluster    : ${NAME} (datacenter ${DC}, resource ${NAME}-${DC}) in ${PROJECT}"
mc_info "Server     : hcd ${VERSION}, ${SIZE} node(s), ${DS_CPU} CPU / ${DS_MEMORY_GI}Gi / ${DS_HEAP_GI}Gi heap (${PROFILE})"
mc_info "Storage    : ${STORAGE_GI}Gi on ${STORAGE_CLASS}"

# --- Guard: never re-apply over an existing cluster -----------------------------------------------
if oc get ${MCC_RES} "${NAME}" -n "${PROJECT}" >/dev/null 2>&1; then
    cur_status="$(oc get ${MCC_RES} "${NAME}" -n "${PROJECT}" -o jsonpath='{.status.status}' 2>/dev/null || echo unknown)"
    mc_info "MissionControlCluster ${PROJECT}/${NAME} already exists (status: ${cur_status:-unknown}) - not re-applied."
    SKIP_APPLY=true
else
    SKIP_APPLY=false
fi

# --- Render + validate -------------------------------------------------------------------------------
if ! ${SKIP_APPLY}; then
    _work="$(mktemp -d)"; chmod 700 "${_work}"
    trap 'rm -rf "${_work}"; (( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT
    CR="${_work}/mcc-${NAME}.yaml"
    mc_render_mcc "${CR}"
    mc_info "Validating against the admission chain (server dry run)..."
    oc apply --dry-run=server -f "${CR}" >/dev/null || mc_die "The rendered CR was rejected by admission. Nothing was created."
    if ${DRY_RUN}; then
        mc_info "--dry-run: validated only. Rendered CR:"
        echo "-------------------------------------------------------------------"
        cat "${CR}"
        echo "-------------------------------------------------------------------"
        exit 0
    fi
    oc apply -f "${CR}" >/dev/null
    oc label ${MCC_RES} "${NAME}" -n "${PROJECT}" "${OWNER_LABEL}" --overwrite >/dev/null
    mc_info "Applied MissionControlCluster/${NAME} in ${PROJECT}."
fi
${DRY_RUN} && exit 0   # (existing cluster + --dry-run: nothing to validate)

# --- Wait ---------------------------------------------------------------------------------------------------
if ${WAIT}; then
    mc_info "Waiting up to 40 minutes for ${NAME} to become Ready..."
    deadline=$(( SECONDS + 2400 )); last=""
    while (( SECONDS < deadline )); do
        st="$(oc get ${MCC_RES} "${NAME}" -n "${PROJECT}" -o jsonpath='{.status.status}' 2>/dev/null || true)"
        pr="$(oc get ${MCC_RES} "${NAME}" -n "${PROJECT}" -o jsonpath='{.status.progress}' 2>/dev/null || true)"
        [[ "${st}|${pr}" != "${last}" ]] && { mc_info "  status=${st:-pending} progress=${pr:-0%} ($((SECONDS/60))m)"; last="${st}|${pr}"; }
        [[ "${st}" == Ready ]] && break
        sleep 20
    done
    [[ "${st:-}" == Ready ]] || mc_die "${NAME} not Ready within 40 minutes: oc get ${MCC_RES} ${NAME} -n ${PROJECT} -o yaml"
    mc_info "Cluster ${NAME} is Ready."
else
    mc_info "Not waiting. Follow with: oc get ${MCC_RES} ${NAME} -n ${PROJECT} -o jsonpath='{.status.progress}'"
fi

# --- Details -----------------------------------------------------------------------------------------------------
SUPER_SECRET="${NAME}-superuser"
q() { print -r -- "${(qq)1}"; }
(umask 077; cat > "${DETAILS}" <<EOF
# Written by $(basename $0) on $(date -u +%Y-%m-%dT%H:%M:%SZ) for hcd cluster ${PROJECT}/${NAME}
[[ "\${ENV_TARGET:-}" == datastax_mc || "\${ENV_TARGET:-}" == *datastax_mc_vars.sh ]] || return 0
#--- DataStax HCD cluster ${NAME} (datacenter ${DC}, resource ${NAME}-${DC}) in project ${PROJECT}
export DATASTAX_HCD_CLUSTER=$(q "${NAME}")
export DATASTAX_HCD_PROJECT=$(q "${PROJECT}")
export DATASTAX_HCD_DC_RESOURCE=$(q "${NAME}-${DC}")
export DATASTAX_HCD_CQL_INTERNAL_CONTACT_POINT=$(q "${NAME}-${NAME}-${DC}-service.${PROJECT}.svc:9042")
export DATASTAX_HCD_CQL_INTERNAL_LOCAL_DC=$(q "${DC}")
export DATASTAX_HCD_SUPERUSER_SECRET=$(q "${SUPER_SECRET}")
EOF
)
mc_info "Details: ${DETAILS#${_CP4D_REPO_ROOT}/}"
mc_info "Superuser secret: ${PROJECT}/${SUPER_SECRET} (oc get secret ${SUPER_SECRET} -n ${PROJECT} -o jsonpath='{.data.password}' | base64 -d)"
