#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

SECONDS=0
trap '(( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
# --- Config target: source confluent_vars.sh LAST so its cluster/storage values
# win over the CP4D ones defined in cpd_vars.sh. Override to point these
# scripts at a different config:  ENV_TARGET=<name|path> ./<script>.sh
: "${ENV_TARGET:=confluent}"
# --- Universal env load: walk up to repo root (env_bootstrap.sh), source it once ---
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; source "${_b}/env_bootstrap.sh"; unset _b
source "${_CP4D_REPO_ROOT}/src/helpers/common_helpers.sh"
source "${_CP4D_REPO_ROOT}/src/helpers/confluent_helpers.sh"
[[ -f "${_CP4D_REPO_ROOT}/src/helpers/confluent_gateway_helpers.sh" ]] && source "${_CP4D_REPO_ROOT}/src/helpers/confluent_gateway_helpers.sh"
source "${SCRIPT_DIR}/../promote_instance_to_confluent_private_cloud/cpc_scripts_lib.sh"

# ==============================================================================
# Confluent Gateway (plain Confluent Platform) - deploy or update
# ------------------------------------------------------------------------------
# Deploys the Confluent Gateway in front of the brokers in PROJECT_CONFLUENT_SERVER
# from the CONFLUENT_GATEWAY_* settings:
#
#   [1/4] settings (gw_check_config cp)
#   [2/4] platform present
#   [3/4] license secret (CONFLUENT_GATEWAY_LICENSE_SECRET, key licenses.txt =
#         CONFLUENT_GATEWAY_LICENSE_KEY, else CONFLUENT_LICENSE_KEY; none = trial
#         mode, at most 4 routes), render with src/helpers/confluent_cpc.py
#         --flavor cp, oc apply, wait:
#           scripts mode   ConfigMap + Deployment + Service, rollout status
#           operator mode  Gateway CR (CFK 3.4), until status.phase RUNNING
#   [4/4] save CONFLUENT_GATEWAY_ENABLED=true, then status and bootstrap
#
# Usage:
#   ./1.1_gateway_apply.sh [--dry-run] [--yes] [--trial]
#
# Options:
#   --dry-run    render and report, change nothing
#   --yes        no confirmation prompt when a running gateway is updated
#   --trial      no license (no secret, no GATEWAY_LICENSES) even when a key is set
#   -h, --help   this text
# ==============================================================================

DRY_RUN=false
ASSUME_YES=false
GW_TRIAL="${GW_TRIAL:-false}"
while (( $# > 0 )); do
    case "$1" in
        --dry-run)  DRY_RUN=true; shift ;;
        --yes|-y)   ASSUME_YES=true; shift ;;
        --trial)    GW_TRIAL=true; shift ;;
        -h|--help)  cpcl_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done
export DRY_RUN GW_TRIAL

cpcl_require_helpers
if ! gw_configured; then
    echo "[ERROR] The Confluent Gateway is not configured (no CONFLUENT_GATEWAY_* in confluent_vars.sh)." >&2
    echo "[ERROR] Add it with install_confluent_gateway_addon/0_gateway_prepare_template_config.sh or the notebook." >&2
    exit 1
fi
gw_defaults cp
eval "${OC_LOGIN:-true}"
NS="${PROJECT_CONFLUENT_SERVER:-}"
oc get namespace "${NS}" >/dev/null 2>&1 || { echo "[ERROR] Project '${NS}' does not exist." >&2; exit 1; }

echo "=============================================================================="
echo " Confluent Gateway apply - project '${NS}' ($(cpcl_mode) mode)$(${DRY_RUN} && print -r -- ' [DRY-RUN]')"
echo "=============================================================================="

echo "[1/4] Settings"
_cc_rc=0
CONFLUENT_GATEWAY_ENABLED=true gw_check_config cp || _cc_rc=$?
if (( _cc_rc != 0 )); then
    echo "[ERROR] The gateway settings have errors (above) - fix them in confluent_vars.sh." >&2
    exit 1
fi

echo "[2/4] Platform"
if ! cpcl_platform_present "${NS}"; then
    echo "[ERROR] No Kafka cluster in ${NS} to put the gateway in front of." >&2
    exit 1
fi
echo "  [OK] Kafka cluster found in ${NS}."

echo "[3/4] Gateway"
if gw_present cp "${NS}" && ! ${DRY_RUN} && ! ${ASSUME_YES}; then
    echo "Gateway $(gw_var cp NAME) already runs in ${NS}: its pods restart when the rendered config changed."
    cf_continue_or_abort
fi
gw_apply cp "${NS}"

echo "[4/4] Save and report"
gw_enabled || cpcl_persist CONFLUENT_GATEWAY_ENABLED true
${DRY_RUN} && { echo "[INFO] --dry-run: nothing was changed."; exit 0; }
echo ""
gw_status cp "${NS}" || { echo "[WARN] The gateway is not fully ready yet (see above)."; exit 1; }
printf '  %-18s %s\n' "license" "$(gw_license_mode cp "${NS}") (from the gateway log)"
read -r _int _ext <<< "$(gw_endpoints cp "${NS}")"
echo "[INFO] Bootstrap in-cluster: ${_int}   external: ${_ext}"
