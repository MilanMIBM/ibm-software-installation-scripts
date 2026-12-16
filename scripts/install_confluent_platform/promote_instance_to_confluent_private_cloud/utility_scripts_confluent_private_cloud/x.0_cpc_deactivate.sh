#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

SECONDS=0
trap '(( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
: "${ENV_TARGET:=confluent}"
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; source "${_b}/env_bootstrap.sh"; unset _b
source "${_CP4D_REPO_ROOT}/src/helpers/common_helpers.sh"
source "${_CP4D_REPO_ROOT}/src/helpers/confluent_helpers.sh"
[[ -f "${_CP4D_REPO_ROOT}/src/helpers/confluent_cpc_helpers.sh" ]] && source "${_CP4D_REPO_ROOT}/src/helpers/confluent_cpc_helpers.sh"
source "${SCRIPT_DIR}/../cpc_scripts_lib.sh"

# ==============================================================================
# Confluent Private Cloud (CPC) - deactivate (back to Confluent Platform)
# ------------------------------------------------------------------------------
# Turns a promoted cluster back into plain Confluent Platform:
#
#   [1/4] tenants (operator mode): LogicalKafkaClusters block disabling
#         Multi-Tenancy. They are listed and the script stops, unless
#         --decommission-tenants: then they are deleted (IRREVERSIBLE: their
#         topics and ACLs are gone; you type DECOMMISSION to confirm) and the
#         script waits until they are gone
#   [2/4] gateway removed (unless --keep-gateway)
#   [3/4] CONFLUENT_PRIVATE_CLOUD_ENABLED=false saved to confluent_vars.sh
#         (the rest of the CPC block stays, so a later promote reuses it)
#   [4/4] ../1.1_confluent_install.sh re-run: the brokers ROLL back to
#         CONFLUENT_LICENSE_KEY, Intelligent Replication off (the default),
#         Multi-Tenancy removed. Topic data is kept.
#
# With CONFLUENT_LICENSE_KEY empty the brokers fall back to the license stored
# in the cluster or the trial - the script warns loudly.
#
# Usage:
#   ./x.0_cpc_deactivate.sh [--dry-run] [--yes] [--decommission-tenants] [--keep-gateway]
#
# Options:
#   --dry-run                report the plan only, change nothing
#   --yes                    no "Continue?" prompt (the DECOMMISSION confirmation
#                            stays unless --force is given too)
#   --force                  with --yes: no typed DECOMMISSION confirmation
#   --decommission-tenants   delete every tenant first (irreversible)
#   --keep-gateway           leave the gateway running
#   --skip-platform          save the setting, do not re-run the platform installer
#   -h, --help               this text
# ==============================================================================

DRY_RUN=false ASSUME_YES=false FORCE=false DECOMMISSION=false KEEP_GATEWAY=false SKIP_PLATFORM=false
while (( $# > 0 )); do
    case "$1" in
        --dry-run)              DRY_RUN=true; shift ;;
        --yes|-y)               ASSUME_YES=true; shift ;;
        --force)                FORCE=true; shift ;;
        --decommission-tenants) DECOMMISSION=true; shift ;;
        --keep-gateway)         KEEP_GATEWAY=true; shift ;;
        --skip-platform)        SKIP_PLATFORM=true; shift ;;
        -h|--help)              cpcl_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done
export DRY_RUN

cpcl_require_helpers
cpcl_defaults
cpc_configured || { echo "[ERROR] Confluent Private Cloud is not configured (no CPC block in confluent_vars.sh) - nothing to deactivate." >&2; exit 1; }
eval "${OC_LOGIN:-true}"
NS="${PROJECT_CONFLUENT_SERVER:-}"
MODE="$(cpcl_mode)"
oc get namespace "${NS}" >/dev/null 2>&1 || { echo "[ERROR] Project '${NS}' does not exist." >&2; exit 1; }
cpcl_vars_file; VARS_FILE="${REPLY}"

_tenants=()
[[ "${MODE}" == operator ]] && _tenants=(${(f)"$(cpcl_lkc_names "${NS}")"})
_gw_present=false
cpcl_gateway_present "${NS}" && _gw_present=true

echo "=============================================================================="
echo " Confluent Private Cloud deactivate - project '${NS}' (${MODE} mode)"
echo "=============================================================================="
printf '  %-22s %s\n' \
    "currently" "CONFLUENT_PRIVATE_CLOUD_ENABLED=${CONFLUENT_PRIVATE_CLOUD_ENABLED:-}" \
    "tenants" "${#_tenants} $( (( ${#_tenants} )) && print -r -- "(${(j:, :)_tenants})")" \
    "gateway" "$(${_gw_present} && { ${KEEP_GATEWAY} && print -r -- 'present - kept (--keep-gateway)' || print -r -- 'present - removed'; } || print -r -- 'none')" \
    "vars file" "${VARS_FILE}" \
    "brokers" "$(${SKIP_PLATFORM} && print -r -- 'not touched (--skip-platform)' || print -r -- 'ROLL back to CONFLUENT_LICENSE_KEY, IR off, Multi-Tenancy off')"
echo ""

if [[ -z "${CONFLUENT_LICENSE_KEY:-}" ]]; then
    echo "------------------------------------------------------------------------------"
    echo " LICENSE WARNING"
    echo "------------------------------------------------------------------------------"
    echo "[WARN] CONFLUENT_LICENSE_KEY is empty. After the roll the brokers no longer get"
    echo "[WARN] the CPC key and fall back to the license stored in the cluster, or the"
    echo "[WARN] 30-day TRIAL. Commercial features (RBAC/MDS, ...) stop when it expires."
    echo "[WARN] Set CONFLUENT_LICENSE_KEY in confluent_vars.sh first for anything beyond evaluation."
    echo "------------------------------------------------------------------------------"
    echo ""
fi

if (( ${#_tenants} )) && ! ${DECOMMISSION}; then
    echo "[ERROR] ${#_tenants} tenant(s) still use Multi-Tenancy; CFK refuses to disable it while they exist:" >&2
    for _t in "${_tenants[@]}"; do echo "[ERROR]   ${_t}" >&2; done
    echo "[ERROR] Delete them one by one with x.2_cpc_tenant.sh --delete NAME, or re-run with" >&2
    echo "[ERROR] --decommission-tenants (IRREVERSIBLE: their topics and ACLs are deleted)." >&2
    ${DRY_RUN} && echo "[INFO] --dry-run: plan stops here."
    exit 1
fi

if ${DRY_RUN}; then
    echo "[INFO] --dry-run plan:"
    (( ${#_tenants} )) && echo "  [1/4] delete ${#_tenants} tenant(s): ${(j:, :)_tenants} (typed DECOMMISSION confirmation)" \
        || echo "  [1/4] no tenants"
    if ${_gw_present} && ! ${KEEP_GATEWAY}; then
        echo "  [2/4] remove the gateway ${CONFLUENT_CPC_GATEWAY_NAME}:"
        cpcl_gateway_delete "${NS}"
    else
        echo "  [2/4] gateway: nothing to do"
    fi
    echo "  [3/4] save CONFLUENT_PRIVATE_CLOUD_ENABLED=false to ${VARS_FILE##*/}"
    if ${SKIP_PLATFORM}; then
        echo "  [4/4] platform installer not run (--skip-platform)"
    else
        echo "  [4/4] re-run ../1.1_confluent_install.sh with CONFLUENT_PRIVATE_CLOUD_ENABLED=false (brokers roll)"
    fi
    echo "[INFO] --dry-run: nothing was changed."
    exit 0
fi

if ! ${ASSUME_YES}; then
    echo "This removes the CPC features and restarts every broker, one at a time (topic data is kept)."
    cf_continue_or_abort
fi

# ------------------------------------------------------------------------------
echo "[1/4] Tenants"
if (( ${#_tenants} )); then
    echo "------------------------------------------------------------------------------"
    echo " DECOMMISSIONING ${#_tenants} TENANT(S) IS IRREVERSIBLE: topics, data and ACLs are removed."
    echo "------------------------------------------------------------------------------"
    if ${ASSUME_YES} && ${FORCE}; then
        echo "[INFO] --yes --force: no typed confirmation."
    elif ! cpcl_typed_confirm DECOMMISSION "Tenants: ${(j:, :)_tenants}"; then
        echo "[INFO] Aborted - nothing changed."
        exit 0
    fi
    for _t in "${_tenants[@]}"; do
        oc delete "${CPCL_CRB_RES}" "${_t}-tenant-admin" -n "${NS}" --ignore-not-found >/dev/null 2>&1 || true
    done
    cpcl_lkc_delete_wait "${NS}" "${_tenants[@]}"
else
    echo "[INFO] No tenants."
fi

# ------------------------------------------------------------------------------
echo "[2/4] Gateway"
if ${_gw_present} && ! ${KEEP_GATEWAY}; then
    cpcl_gateway_delete "${NS}"
elif ${_gw_present}; then
    echo "[INFO] --keep-gateway: left running (it still needs a license: secret ${CONFLUENT_CPC_GATEWAY_LICENSE_SECRET})."
else
    echo "[INFO] No gateway."
fi

# ------------------------------------------------------------------------------
echo "[3/4] Save CONFLUENT_PRIVATE_CLOUD_ENABLED=false"
cpcl_persist CONFLUENT_PRIVATE_CLOUD_ENABLED false

# ------------------------------------------------------------------------------
echo "[4/4] Platform (license back, IR off, Multi-Tenancy off)"
if ${SKIP_PLATFORM}; then
    echo "[INFO] --skip-platform: the brokers keep the CPC settings until ../1.1_confluent_install.sh runs."
else
    cpcl_rerun_platform || { echo "[ERROR] The platform installer failed - CPC is saved as disabled; fix the cause and re-run ../1.1_confluent_install.sh." >&2; exit 1; }
fi

echo ""
echo "[INFO] Confluent Private Cloud deactivated. Promote again with ../1.1_cpc_promote.sh."
