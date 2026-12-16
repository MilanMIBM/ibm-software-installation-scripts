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
[[ -f "${_CP4D_REPO_ROOT}/src/helpers/confluent_tiered_storage_helpers.sh" ]] && source "${_CP4D_REPO_ROOT}/src/helpers/confluent_tiered_storage_helpers.sh"

# ==============================================================================
# Confluent Tiered Storage - full install
# ------------------------------------------------------------------------------
# Runs the Tiered Storage add-on end to end on an installed Confluent Platform:
#   1.0_tier_preflight.sh -> 1.1_tier_bucket.sh -> 1.2_tier_enable.sh
#   -> 1.3_tier_status.sh -> 1.4_tier_get_instance_details.sh
#
# Step 0 is NOT run here: the tiered storage settings must already be in
# configs/confluent_platform_config/confluent_vars.sh. Add them with
# 0_tier_prepare_template_config.sh or the confluent_platform_vars_generation.py
# notebook ("Tiered Storage (ODF / S3)").
#
# Preflight, bucket or enable failing stops the chain; a failing status only
# warns. ../full_installprocess-confluent_platform.sh runs the bucket step before
# its install and this chain after the platform (CONFLUENT_TIER_CHAIN=true), with
# --from-platform-chain: the bucket step and the platform re-run are skipped
# (both just ran), and a removed add-on (CONFLUENT_TIER_ENABLED=false,
# x.0_tier_disable.sh --remove) is not enabled again.
#
# Step toggles - override any of them at runtime, e.g.:
#   DO_TIER_STATUS=false ./full_installprocess-confluent_tiered_storage.sh
#   DO_TIER_PREFLIGHT DO_TIER_BUCKET DO_TIER_ENABLE DO_TIER_STATUS DO_TIER_INSTANCE_DETAILS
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
H_STEPS_USAGE="$(printf '  %-28s%s\n' "--from-platform-chain" "called by ../full_installprocess-confluent_platform.sh: no bucket step, no platform re-run")"

h_steps_parse --strict "$@"

DO_TIER_PREFLIGHT="${DO_TIER_PREFLIGHT:-true}"                 # 1.0 read-only checks
DO_TIER_BUCKET="${DO_TIER_BUCKET:-true}"                       # 1.1 bucket + credentials Secret
DO_TIER_ENABLE="${DO_TIER_ENABLE:-true}"                       # 1.2 enable on the brokers (roll)
DO_TIER_STATUS="${DO_TIER_STATUS:-true}"                       # 1.3 report what is active
DO_TIER_INSTANCE_DETAILS="${DO_TIER_INSTANCE_DETAILS:-true}"   # 1.4 write the details section
# Chained from the platform installer: its own bucket step ran before the install.
${FROM_CHAIN} && DO_TIER_BUCKET=false

# Fail before touching the cluster if the settings were never added (--help works without them).
if ! ${H_STEPS_HELP} && { ! (( ${+functions[tier_configured]} )) || ! tier_configured; }; then
    echo "[ERROR] The Tiered Storage settings are not in configs/confluent_platform_config/confluent_vars.sh" >&2
    echo "[ERROR] (no CONFLUENT_TIER_* variable is set). Add them with" >&2
    echo "[ERROR]   install_confluent_tiered_storage_addon/0_tier_prepare_template_config.sh" >&2
    echo "[ERROR] or the confluent_platform_vars_generation.py notebook (\"Tiered Storage (ODF / S3)\")." >&2
    exit 1
fi

_enable_args=(--yes)
${FROM_CHAIN} && _enable_args+=(--from-platform-chain)

h_step         preflight        "${DO_TIER_PREFLIGHT}"        "1.0 tier preflight" \
    "${SCRIPT_DIR}/1.0_tier_preflight.sh"
h_step         bucket           "${DO_TIER_BUCKET}"           "1.1 tier bucket + credentials" \
    "${SCRIPT_DIR}/1.1_tier_bucket.sh"
h_step         enable           "${DO_TIER_ENABLE}"           "1.2 tier enable" \
    "${SCRIPT_DIR}/1.2_tier_enable.sh" "${_enable_args[@]}"
h_step --warn  status           "${DO_TIER_STATUS}"           "1.3 tier status" \
    "${SCRIPT_DIR}/1.3_tier_status.sh"
h_step         instance-details "${DO_TIER_INSTANCE_DETAILS}" "1.4 tier get instance details" \
    "${SCRIPT_DIR}/1.4_tier_get_instance_details.sh"

h_steps_plan

# Chained from the platform installer with the add-on removed: leave it removed.
if ${FROM_CHAIN} && ! tier_enabled; then
    echo "[INFO] CONFLUENT_TIER_ENABLED=${CONFLUENT_TIER_ENABLED:-} - tiered storage is configured but not enabled"
    echo "[INFO] (removed with x.0_tier_disable.sh --remove?); the platform chain does not enable it again."
    echo "[INFO] Enable it explicitly with install_confluent_tiered_storage_addon/1.2_tier_enable.sh."
    exit 0
fi

echo "=============================================================================="
echo " Confluent Tiered Storage full install - project '${PROJECT_CONFLUENT_SERVER:-?}' ($(cf_resolve_deploy_mode) mode)"
echo "=============================================================================="

h_steps_run

echo ""
echo "[INFO] Confluent Tiered Storage full install complete."
