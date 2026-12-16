#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -uo pipefail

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
# Confluent Gateway (plain Confluent Platform) - status (read-only)
# ------------------------------------------------------------------------------
#   [1/3] objects: Gateway CR phase (operator mode), Deployment replicas, /livez
#         inside the pod (falls back to the pod Ready condition when the image
#         has no curl/wget)
#   [2/3] license mode from the gateway log: "Starting Gateway in trial mode"
#         = trial, "Using GATEWAY_LICENSES" = licensed; compared with what 1.1
#         deployed (GATEWAY_LICENSES in the Deployment env; absent after --trial)
#   [3/3] bootstrap endpoints (in-cluster and external)
#
# Usage:
#   ./1.2_gateway_status.sh
#
# Options:
#   -h, --help   this text
#
# Exit status: 0 when the gateway is ready (or neither enabled nor present),
# 1 when it is enabled but missing or not ready.
# ==============================================================================

while (( $# > 0 )); do
    case "$1" in
        -h|--help) cpcl_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done

cpcl_require_helpers
if ! gw_configured; then
    echo "[ERROR] The Confluent Gateway is not configured (no CONFLUENT_GATEWAY_* in confluent_vars.sh)." >&2
    exit 1
fi
gw_defaults cp
eval "${OC_LOGIN:-true}"
NS="${PROJECT_CONFLUENT_SERVER:-}"
oc get namespace "${NS}" >/dev/null 2>&1 || { echo "[ERROR] Project '${NS}' does not exist." >&2; exit 1; }

echo "=============================================================================="
echo " Confluent Gateway status - $(gw_var cp NAME) in '${NS}' ($(cpcl_mode) mode)"
echo "=============================================================================="

echo "[1/3] Objects"
if ! gw_present cp "${NS}"; then
    echo "  no gateway $(gw_var cp NAME) in ${NS} (CONFLUENT_GATEWAY_ENABLED=${CONFLUENT_GATEWAY_ENABLED:-})"
    gw_enabled && { echo "[WARN] The gateway is enabled but not deployed - run 1.1_gateway_apply.sh." >&2; exit 1; }
    exit 0
fi
_rc=0
gw_status cp "${NS}" || _rc=1

echo "[2/3] License"
_mode="$(gw_license_mode cp "${NS}")"
_want="trial"
[[ -n "$(gw_license_key cp 2>/dev/null)" ]] && _want="licensed"
# What 1.1 deployed: GATEWAY_LICENSES in the Deployment's container env = licensed, absent = trial
# (1.1_gateway_apply.sh --trial leaves it out even when a key is configured). No env read = unknown.
_envs="$(oc get deployment "$(gw_var cp NAME)" -n "${NS}" \
    -o jsonpath='{range .spec.template.spec.containers[*].env[*]}{.name}{"\n"}{end}' 2>/dev/null || true)"
_deployed=unknown
if [[ -n "${_envs}" ]]; then
    _deployed=trial
    [[ $'\n'"${_envs}"$'\n' == *$'\nGATEWAY_LICENSES\n'* ]] && _deployed=licensed
fi
printf '  %-18s %s\n' "license" "${_mode} (deployed: ${_deployed}, configured: ${_want}; value never shown)"
if [[ "${_mode}" != unknown && "${_deployed}" != unknown && "${_mode}" != "${_deployed}" ]]; then
    echo "  [WARN] the running gateway is ${_mode}, its Deployment says ${_deployed} - a rollout may be pending."
elif [[ "${_deployed}" == trial && "${_want}" == licensed ]]; then
    echo "  [INFO] deployed without a license (1.1_gateway_apply.sh --trial) although a key is configured;"
    echo "  [INFO] 1.1_gateway_apply.sh without --trial switches it to licensed."
elif [[ "${_deployed}" == licensed && "${_want}" == trial ]]; then
    echo "  [WARN] the gateway is licensed, the config has no key any more - re-run 1.1_gateway_apply.sh."
elif [[ "${_deployed}" == unknown && "${_mode}" != unknown && "${_mode}" != "${_want}" ]]; then
    echo "  [WARN] the running gateway is ${_mode}, the config says ${_want} (deployed with --trial?) - re-run 1.1_gateway_apply.sh."
fi

echo "[3/3] Bootstrap"
read -r _int _ext <<< "$(gw_endpoints cp "${NS}")"
printf '  %-18s %s\n' "bootstrap" "in-cluster ${_int}   external ${_ext}"
printf '  %-18s %s\n' "admin" "port $(gw_var cp ADMIN_PORT) (/livez, /metrics)"
(( _rc == 0 )) || echo "[WARN] The gateway is not fully ready (see above)."
exit "${_rc}"
