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
# Confluent Private Cloud (CPC) - Private Cloud Gateway
# ------------------------------------------------------------------------------
# Deploys, removes or checks the Confluent Private Cloud Gateway in
# PROJECT_CONFLUENT_SERVER, from the CONFLUENT_CPC_GATEWAY_* settings.
#
#   --apply   license secret (CONFLUENT_CPC_GATEWAY_LICENSE_SECRET, key
#             licenses.txt = the CPC key; empty = trial mode, at most 4
#             routes), render with src/helpers/confluent_cpc.py, oc apply, wait:
#               scripts mode   ConfigMap + Deployment + Service, rollout status
#               operator mode  Gateway CR (CFK 3.4), until status.phase RUNNING
#   --delete  remove the Gateway CR / Deployment, Service, ConfigMap and the
#             license secret (the brokers are not touched)
#   --status  replicas, Gateway CR phase, /livez inside the pod (falls back to
#             the pod Ready condition when the image has no curl/wget)
#
# --apply does not change CONFLUENT_CPC_GATEWAY_ENABLED; use
# x.3_cpc_toggle_feature.sh --gateway on|off to save the choice as well.
#
# Usage:
#   ./x.1_cpc_gateway.sh --apply|--delete|--status [--dry-run] [--yes]
#
# Options:
#   --apply      deploy or update the gateway
#   --delete     remove the gateway
#   --status     report (default when no action is given)
#   --dry-run    render and report, change nothing
#   --yes        no confirmation prompt for --delete
#   -h, --help   this text
# ==============================================================================

ACTION=""
DRY_RUN=false
ASSUME_YES=false
while (( $# > 0 )); do
    case "$1" in
        --apply)    ACTION=apply; shift ;;
        --delete)   ACTION=delete; shift ;;
        --status)   ACTION=status; shift ;;
        --dry-run)  DRY_RUN=true; shift ;;
        --yes|-y)   ASSUME_YES=true; shift ;;
        -h|--help)  cpcl_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done
: "${ACTION:=status}"
export DRY_RUN

cpcl_require_helpers
cpcl_defaults
eval "${OC_LOGIN:-true}"
NS="${PROJECT_CONFLUENT_SERVER:-}"
oc get namespace "${NS}" >/dev/null 2>&1 || { echo "[ERROR] Project '${NS}' does not exist." >&2; exit 1; }

echo "=============================================================================="
echo " Confluent Private Cloud gateway (${ACTION}) - project '${NS}' ($(cpcl_mode) mode)"
echo "=============================================================================="

case "${ACTION}" in
    apply)
        if ! cpcl_platform_present "${NS}"; then
            echo "[ERROR] No Kafka cluster in ${NS} to put the gateway in front of." >&2
            exit 1
        fi
        cpc_flag CONFLUENT_CPC_GATEWAY_ENABLED false \
            || echo "[WARN] CONFLUENT_CPC_GATEWAY_ENABLED is not true - deploying anyway (save it with x.3_cpc_toggle_feature.sh --gateway on)." >&2
        cpcl_gateway_apply "${NS}"
        ${DRY_RUN} && { echo "[INFO] --dry-run: nothing was changed."; exit 0; }
        echo ""
        cpcl_gateway_status "${NS}" || { echo "[WARN] The gateway is not fully ready yet (see above)."; exit 1; }
        read -r _int _ext <<< "$(cpcl_gateway_endpoints "${NS}")"
        echo "[INFO] Bootstrap in-cluster: ${_int}   external: ${_ext}"
        ;;
    delete)
        if ! cpcl_gateway_present "${NS}" && [[ -z "$(oc get secret "${CONFLUENT_CPC_GATEWAY_LICENSE_SECRET}" -n "${NS}" -o name --ignore-not-found 2>/dev/null)" ]]; then
            echo "[INFO] No gateway in ${NS} - nothing to delete."
            exit 0
        fi
        if ! ${DRY_RUN} && ! ${ASSUME_YES}; then
            echo "This removes the gateway; clients connected through it lose their connection (the brokers keep running)."
            cf_continue_or_abort
        fi
        cpcl_gateway_delete "${NS}"
        ${DRY_RUN} && echo "[INFO] --dry-run: nothing was changed." || echo "[INFO] Gateway removed."
        ;;
    status)
        if ! cpcl_gateway_present "${NS}"; then
            echo "  no gateway in ${NS} (CONFLUENT_CPC_GATEWAY_ENABLED=${CONFLUENT_CPC_GATEWAY_ENABLED})"
            cpc_gateway_enabled && exit 1
            exit 0
        fi
        _rc=0
        cpcl_gateway_status "${NS}" || _rc=1
        read -r _int _ext <<< "$(cpcl_gateway_endpoints "${NS}")"
        printf '  %-18s %s\n' "bootstrap" "in-cluster ${_int}   external ${_ext}"
        exit "${_rc}"
        ;;
esac
