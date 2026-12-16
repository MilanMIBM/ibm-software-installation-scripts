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
ir_dispatch "$@"
source "${_CP4D_REPO_ROOT}/src/helpers/confluent_helpers.sh"
[[ -f "${_CP4D_REPO_ROOT}/src/helpers/confluent_gateway_helpers.sh" ]] && source "${_CP4D_REPO_ROOT}/src/helpers/confluent_gateway_helpers.sh"

# ==============================================================================
# Confluent Gateway (plain Confluent Platform) - full install
# ------------------------------------------------------------------------------
# Deploys the Confluent Gateway in front of an installed Confluent Platform:
#   1.0_gateway_preflight.sh -> 1.1_gateway_apply.sh -> 1.2_gateway_status.sh
#   -> 1.3_gateway_get_instance_details.sh
#
# Step 0 is NOT run here: the CONFLUENT_GATEWAY_* settings must already be in
# configs/confluent_platform_config/confluent_vars.sh. Add them with
# 0_gateway_prepare_template_config.sh, or with the
# confluent_platform_vars_generation.py notebook ("Confluent Gateway (plain CP)").
#
# Preflight or apply failing stops the chain; a failing status only warns.
# ../full_installprocess-confluent_platform.sh runs this chain after the platform
# when the gateway settings are present (CONFLUENT_GATEWAY_CHAIN=true), with
# --from-platform-chain: a removed gateway (CONFLUENT_GATEWAY_ENABLED=false,
# utility_scripts_confluent_gateway/x.0_gateway_remove.sh) is not deployed again.
#
# Step toggles - override any of them at runtime, e.g.:
#   DO_GATEWAY_PREFLIGHT=false ./full_installprocess-confluent_gateway.sh
#   DO_GATEWAY_PREFLIGHT DO_GATEWAY_APPLY DO_GATEWAY_STATUS DO_GATEWAY_INSTANCE_DETAILS
# Or pick steps by name: --from <step> resumes there, --skip <step>[,...] leaves
# steps out, --list-steps shows the plan.
#
# Options:
#   --from-platform-chain  called by the platform full installer (see above)
#   --trial                deploy without a license (1.1_gateway_apply.sh --trial)
# ==============================================================================

FROM_CHAIN=false
TRIAL=false
_args=()
for _a in "$@"; do
    case "${_a}" in
        --from-platform-chain) FROM_CHAIN=true ;;
        --trial)               TRIAL=true ;;
        *)                     _args+=("${_a}") ;;
    esac
done
set -- "${_args[@]}"
unset _args _a
H_STEPS_USAGE="$(printf '  %-28s%s\n' "--from-platform-chain" "called by ../full_installprocess-confluent_platform.sh: a removed gateway stays removed" \
    "--trial" "deploy without a license (1.1_gateway_apply.sh --trial)")"

h_steps_parse --strict "$@"

DO_GATEWAY_PREFLIGHT="${DO_GATEWAY_PREFLIGHT:-true}"                 # 1.0 read-only checks
DO_GATEWAY_APPLY="${DO_GATEWAY_APPLY:-true}"                         # 1.1 license secret, render, apply, wait
DO_GATEWAY_STATUS="${DO_GATEWAY_STATUS:-true}"                       # 1.2 replicas, /livez, license mode
DO_GATEWAY_INSTANCE_DETAILS="${DO_GATEWAY_INSTANCE_DETAILS:-true}"   # 1.3 write the gateway details section

# Fail before touching the cluster if the gateway settings were never added (--help works without them).
if ! ${H_STEPS_HELP} && { ! (( ${+functions[gw_configured]} )) || ! gw_configured; }; then
    echo "[ERROR] The Confluent Gateway settings are not in configs/confluent_platform_config/confluent_vars.sh" >&2
    echo "[ERROR] (no CONFLUENT_GATEWAY_* variable). Add them with" >&2
    echo "[ERROR]   install_confluent_gateway_addon/0_gateway_prepare_template_config.sh" >&2
    echo "[ERROR] or the confluent_platform_vars_generation.py notebook (\"Confluent Gateway (plain CP)\")." >&2
    exit 1
fi

_apply_args=(--yes)
${TRIAL} && _apply_args+=(--trial)

h_step         preflight        "${DO_GATEWAY_PREFLIGHT}"        "1.0 gateway preflight" \
    "${SCRIPT_DIR}/1.0_gateway_preflight.sh"
h_step         apply            "${DO_GATEWAY_APPLY}"            "1.1 gateway apply" \
    "${SCRIPT_DIR}/1.1_gateway_apply.sh" "${_apply_args[@]}"
h_step --warn  status           "${DO_GATEWAY_STATUS}"           "1.2 gateway status" \
    "${SCRIPT_DIR}/1.2_gateway_status.sh"
h_step         instance-details "${DO_GATEWAY_INSTANCE_DETAILS}" "1.3 gateway get instance details" \
    "${SCRIPT_DIR}/1.3_gateway_get_instance_details.sh"

h_steps_plan

# Chained from the platform installer with the gateway removed: leave it removed.
if ${FROM_CHAIN} && ! gw_enabled; then
    echo "[INFO] CONFLUENT_GATEWAY_ENABLED=${CONFLUENT_GATEWAY_ENABLED:-} - the gateway is configured but not enabled"
    echo "[INFO] (removed with x.0_gateway_remove.sh?); the platform chain does not deploy it again."
    echo "[INFO] Deploy it explicitly with install_confluent_gateway_addon/1.1_gateway_apply.sh."
    exit 0
fi

echo "=============================================================================="
echo " Confluent Gateway full install - project '${PROJECT_CONFLUENT_SERVER:-?}' ($(cf_resolve_deploy_mode) mode)"
echo "=============================================================================="

h_steps_run

echo ""
echo "[INFO] Confluent Gateway full install complete."
