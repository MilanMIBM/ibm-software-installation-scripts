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
[[ -f "${_CP4D_REPO_ROOT}/src/helpers/confluent_cpc_helpers.sh" ]] && source "${_CP4D_REPO_ROOT}/src/helpers/confluent_cpc_helpers.sh"

# ==============================================================================
# Confluent Private Cloud (CPC) - full promote
# ------------------------------------------------------------------------------
# Runs the CPC add-on end to end on an installed Confluent Platform:
#   1.0_cpc_preflight.sh -> 1.1_cpc_promote.sh -> 1.2_cpc_status.sh
#   -> 1.3_cpc_get_instance_details.sh
#
# Step 0 is NOT run here: the CPC settings must already be in
# configs/confluent_platform_config/confluent_vars.sh. Add them with
# 0_cpc_prepare_template_config.sh, or with the confluent_platform_vars_generation.py
# notebook ("Install as Confluent Private Cloud").
#
# Preflight or promote failing stops the chain; a failing status only warns.
# ../full_installprocess-confluent_platform.sh runs this chain after the platform
# when the CPC settings are present (CONFLUENT_CPC_CHAIN=true), with
# --from-platform-chain: the promote then skips its platform re-run (the
# platform installer has just applied the CPC settings), and a deactivated CPC
# (CONFLUENT_PRIVATE_CLOUD_ENABLED=false, x.0_cpc_deactivate.sh) is not
# promoted again.
#
# Step toggles - override any of them at runtime, e.g.:
#   DO_CPC_PREFLIGHT=false ./full_installprocess-confluent_private_cloud.sh
#   DO_CPC_PREFLIGHT DO_CPC_PROMOTE DO_CPC_STATUS DO_CPC_INSTANCE_DETAILS
# Or pick steps by name: --from <step> resumes there, --skip <step>[,...] leaves
# steps out, --list-steps shows the plan.
#
# Options:
#   --from-platform-chain  called by the platform full installer (see above)
# ==============================================================================

FROM_CHAIN=false
_args=()
for _a in "$@"; do
    case "${_a}" in
        --from-platform-chain) FROM_CHAIN=true ;;
        *)                     _args+=("${_a}") ;;
    esac
done
set -- "${_args[@]}"
unset _args _a
H_STEPS_USAGE="$(printf '  %-28s%s\n' "--from-platform-chain" "called by ../full_installprocess-confluent_platform.sh: the promote skips its platform re-run")"

h_steps_parse --strict "$@"

DO_CPC_PREFLIGHT="${DO_CPC_PREFLIGHT:-true}"                 # 1.0 read-only checks
DO_CPC_PROMOTE="${DO_CPC_PROMOTE:-true}"                     # 1.1 promote (license, IR, MT, gateway, tenants)
DO_CPC_STATUS="${DO_CPC_STATUS:-true}"                       # 1.2 report what is active
DO_CPC_INSTANCE_DETAILS="${DO_CPC_INSTANCE_DETAILS:-true}"   # 1.3 write the CPC details section

# Fail before touching the cluster if the CPC settings were never added (--help works without them).
if ! ${H_STEPS_HELP} && { ! (( ${+functions[cpc_configured]} )) || ! cpc_configured; }; then
    echo "[ERROR] The Confluent Private Cloud settings are not in configs/confluent_platform_config/confluent_vars.sh" >&2
    echo "[ERROR] (CONFLUENT_PRIVATE_CLOUD_ENABLED is not set). Add them with" >&2
    echo "[ERROR]   promote_instance_to_confluent_private_cloud/0_cpc_prepare_template_config.sh" >&2
    echo "[ERROR] or the confluent_platform_vars_generation.py notebook (\"Install as Confluent Private Cloud\")." >&2
    exit 1
fi

_promote_args=()
${FROM_CHAIN} && _promote_args+=(--from-platform-chain)
# --yes: a chain never stops at the promote's confirmation prompt.
_promote_args+=(--yes)

h_step         preflight        "${DO_CPC_PREFLIGHT}"        "1.0 cpc preflight" \
    "${SCRIPT_DIR}/1.0_cpc_preflight.sh"
h_step         promote          "${DO_CPC_PROMOTE}"          "1.1 cpc promote" \
    "${SCRIPT_DIR}/1.1_cpc_promote.sh" "${_promote_args[@]}"
h_step --warn  status           "${DO_CPC_STATUS}"           "1.2 cpc status" \
    "${SCRIPT_DIR}/1.2_cpc_status.sh"
h_step         instance-details "${DO_CPC_INSTANCE_DETAILS}" "1.3 cpc get instance details" \
    "${SCRIPT_DIR}/1.3_cpc_get_instance_details.sh"

h_steps_plan

# Chained from the platform installer with CPC deactivated: leave it deactivated.
if ${FROM_CHAIN} && ! cpc_enabled; then
    echo "[INFO] CONFLUENT_PRIVATE_CLOUD_ENABLED=${CONFLUENT_PRIVATE_CLOUD_ENABLED:-} - CPC is configured but not enabled"
    echo "[INFO] (deactivated with x.0_cpc_deactivate.sh?); the platform chain does not promote it again."
    echo "[INFO] Promote it explicitly with promote_instance_to_confluent_private_cloud/1.1_cpc_promote.sh."
    exit 0
fi

echo "=============================================================================="
echo " Confluent Private Cloud full promote - project '${PROJECT_CONFLUENT_SERVER:-?}' ($(cf_resolve_deploy_mode) mode)"
echo "=============================================================================="

h_steps_run

echo ""
echo "[INFO] Confluent Private Cloud full promote complete."
