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
[[ -f "${_CP4D_REPO_ROOT}/src/helpers/confluent_gateway_helpers.sh" ]] && source "${_CP4D_REPO_ROOT}/src/helpers/confluent_gateway_helpers.sh"
source "${SCRIPT_DIR}/../../promote_instance_to_confluent_private_cloud/cpc_scripts_lib.sh"

# ==============================================================================
# Confluent Gateway (plain Confluent Platform) - remove
# ------------------------------------------------------------------------------
# Removes the Confluent Gateway from PROJECT_CONFLUENT_SERVER and saves
# CONFLUENT_GATEWAY_ENABLED=false, so the platform chain does not deploy it
# again. The brokers are not touched; clients that bootstrap through the
# gateway lose their connection.
#
#   [1/2] the Gateway CR (operator mode) / the Deployment, Service and ConfigMap
#         labelled app.kubernetes.io/component=confluent-gateway +
#         app.kubernetes.io/name=<CONFLUENT_GATEWAY_NAME>, and the license secret
#   [2/2] save CONFLUENT_GATEWAY_ENABLED=false in confluent_vars.sh
#
# The Confluent Private Cloud gateway (cpc-gateway) is not touched: see
# promote_instance_to_confluent_private_cloud/utility_scripts_confluent_private_cloud/x.1_cpc_gateway.sh.
#
# Usage:
#   ./x.0_gateway_remove.sh [--dry-run] [--yes]
#
# Options:
#   --dry-run    report what would be removed, change nothing
#   --yes        no confirmation prompt
#   -h, --help   this text
# ==============================================================================

DRY_RUN=false
ASSUME_YES=false
while (( $# > 0 )); do
    case "$1" in
        --dry-run)  DRY_RUN=true; shift ;;
        --yes|-y)   ASSUME_YES=true; shift ;;
        -h|--help)  cpcl_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done
export DRY_RUN

cpcl_require_helpers
if ! gw_configured; then
    echo "[INFO] The Confluent Gateway is not configured (no CONFLUENT_GATEWAY_* in confluent_vars.sh) - nothing to remove."
    exit 0
fi
gw_defaults cp
eval "${OC_LOGIN:-true}"
NS="${PROJECT_CONFLUENT_SERVER:-}"
oc get namespace "${NS}" >/dev/null 2>&1 || { echo "[ERROR] Project '${NS}' does not exist." >&2; exit 1; }

echo "=============================================================================="
echo " Confluent Gateway remove - $(gw_var cp NAME) in '${NS}' ($(cpcl_mode) mode)$(${DRY_RUN} && print -r -- ' [DRY-RUN]')"
echo "=============================================================================="

echo "[1/2] Gateway objects"
if ! gw_present cp "${NS}" \
        && [[ -z "$(oc get secret "$(gw_var cp LICENSE_SECRET)" -n "${NS}" -o name --ignore-not-found 2>/dev/null)" ]]; then
    echo "  [INFO] no gateway $(gw_var cp NAME) in ${NS} - nothing to delete."
else
    if ! ${DRY_RUN} && ! ${ASSUME_YES}; then
        echo "This removes gateway $(gw_var cp NAME); clients connected through it lose their connection (the brokers keep running)."
        cf_continue_or_abort
    fi
    gw_delete cp "${NS}"
fi

echo "[2/2] Save"
if gw_enabled || [[ -z "${CONFLUENT_GATEWAY_ENABLED:-}" ]]; then
    cpcl_persist CONFLUENT_GATEWAY_ENABLED false
else
    echo "[INFO] CONFLUENT_GATEWAY_ENABLED=${CONFLUENT_GATEWAY_ENABLED} already."
fi
${DRY_RUN} && echo "[INFO] --dry-run: nothing was changed." || echo "[INFO] Gateway removed."
