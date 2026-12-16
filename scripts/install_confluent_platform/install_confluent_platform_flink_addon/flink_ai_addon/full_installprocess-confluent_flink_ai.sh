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
[[ -f "${_CP4D_REPO_ROOT}/src/helpers/confluent_flink_ai_helpers.sh" ]] && source "${_CP4D_REPO_ROOT}/src/helpers/confluent_flink_ai_helpers.sh"

# ==============================================================================
# Flink AI add-on - full install
# ------------------------------------------------------------------------------
# Runs the Flink AI add-on end to end on an installed Flink add-on:
#   1.0_flink_ai_preflight.sh -> 1.1_flink_ai_enable.sh -> 1.2_flink_ai_status.sh
#   -> 1.3_flink_ai_get_instance_details.sh
#
# Step 0 is NOT run here: the Flink AI settings must already be in
# configs/confluent_platform_config/confluent_vars.sh. Add them with
# 0_flink_ai_prepare_template_config.sh, or with the confluent_platform_vars_generation.py
# notebook ("Flink AI" inside the Flink add-on).
#
# Preflight or enable failing stops the chain; a failing status only warns.
# ../full_installprocess-confluent_flink.sh runs this chain last when the Flink AI
# settings are present (FLINK_AI_CHAIN=true), with --from-flink-chain: the
# enable step then re-runs 1.1_flink_install.sh only when the bucket was not
# known to the run that just happened, and a disabled add-on
# (FLINK_AI_ENABLED=false, x.0_flink_ai_disable.sh) is not enabled again.
#
# Step toggles - override any of them at runtime, e.g.:
#   DO_FLINK_AI_PREFLIGHT=false ./full_installprocess-confluent_flink_ai.sh
#   DO_FLINK_AI_PREFLIGHT DO_FLINK_AI_ENABLE DO_FLINK_AI_STATUS DO_FLINK_AI_INSTANCE_DETAILS
# Or pick steps by name: --from <step> resumes there, --skip <step>[,...] leaves
# steps out, --list-steps shows the plan.
#
# Options:
#   --from-flink-chain  called by ../full_installprocess-confluent_flink.sh (see above)
#   --test              the enable step also runs the AI_FORECAST example
# ==============================================================================

FROM_CHAIN=false
RUN_TEST=false
_args=()
for _a in "$@"; do
    case "${_a}" in
        --from-flink-chain) FROM_CHAIN=true ;;
        --test)             RUN_TEST=true ;;
        *)                  _args+=("${_a}") ;;
    esac
done
set -- "${_args[@]}"
unset _args _a
H_STEPS_USAGE="$(printf '  %-28s%s\n' "--from-flink-chain" "called by ../full_installprocess-confluent_flink.sh" \
    "--test" "the enable step also runs the AI_FORECAST example")"

h_steps_parse --strict "$@"

DO_FLINK_AI_PREFLIGHT="${DO_FLINK_AI_PREFLIGHT:-true}"                 # 1.0 read-only checks
DO_FLINK_AI_ENABLE="${DO_FLINK_AI_ENABLE:-true}"                       # 1.1 bucket, CMF values, models, pool, functions
DO_FLINK_AI_STATUS="${DO_FLINK_AI_STATUS:-true}"                       # 1.2 report what is active
DO_FLINK_AI_INSTANCE_DETAILS="${DO_FLINK_AI_INSTANCE_DETAILS:-true}"   # 1.3 write the Flink AI details section

if ! ${H_STEPS_HELP} && { ! (( ${+functions[flink_ai_configured]} )) || ! flink_ai_configured; }; then
    echo "[ERROR] The Flink AI settings are not in configs/confluent_platform_config/confluent_vars.sh" >&2
    echo "[ERROR] (FLINK_AI_ENABLED is not set). Add them with" >&2
    echo "[ERROR]   install_confluent_platform_flink_addon/flink_ai_addon/0_flink_ai_prepare_template_config.sh" >&2
    echo "[ERROR] or the confluent_platform_vars_generation.py notebook (\"Flink AI\")." >&2
    exit 1
fi

_enable_args=(--yes)
${FROM_CHAIN} && _enable_args+=(--from-flink-chain)
${RUN_TEST} && _enable_args+=(--test)

h_step         preflight        "${DO_FLINK_AI_PREFLIGHT}"        "1.0 flink ai preflight" \
    "${SCRIPT_DIR}/1.0_flink_ai_preflight.sh"
h_step         enable           "${DO_FLINK_AI_ENABLE}"           "1.1 flink ai enable" \
    "${SCRIPT_DIR}/1.1_flink_ai_enable.sh" "${_enable_args[@]}"
h_step --warn  status           "${DO_FLINK_AI_STATUS}"           "1.2 flink ai status" \
    "${SCRIPT_DIR}/1.2_flink_ai_status.sh"
h_step         instance-details "${DO_FLINK_AI_INSTANCE_DETAILS}" "1.3 flink ai get instance details" \
    "${SCRIPT_DIR}/1.3_flink_ai_get_instance_details.sh"

h_steps_plan

# Chained from the Flink installer with the add-on disabled: leave it disabled.
if ${FROM_CHAIN} && ! flink_ai_enabled; then
    echo "[INFO] FLINK_AI_ENABLED=${FLINK_AI_ENABLED:-} - Flink AI is configured but not enabled"
    echo "[INFO] (disabled with x.0_flink_ai_disable.sh?); the Flink chain does not enable it again."
    echo "[INFO] Enable it explicitly with flink_ai_addon/1.1_flink_ai_enable.sh."
    exit 0
fi

echo "=============================================================================="
echo " Flink AI full install - project '${PROJECT_CONFLUENT_FLINK:-?}' ($(cf_resolve_deploy_mode) mode)"
echo "=============================================================================="

h_steps_run

echo ""
echo "[INFO] Flink AI full install complete."
