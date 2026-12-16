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
[[ -f "${_CP4D_REPO_ROOT}/src/helpers/confluent_tiered_storage_helpers.sh" ]] && source "${_CP4D_REPO_ROOT}/src/helpers/confluent_tiered_storage_helpers.sh"
source "${SCRIPT_DIR}/tier_scripts_lib.sh"

# ==============================================================================
# Confluent Tiered Storage - enable on the brokers
# ------------------------------------------------------------------------------
# Switches Tiered Storage on for the platform in PROJECT_CONFLUENT_SERVER:
#
#   [1/4] check the settings and that the credentials Secret exists
#         (1.1_tier_bucket.sh makes it)
#   [2/4] save CONFLUENT_TIER_ENABLED=true to confluent_vars.sh
#   [3/4] re-run ../1.1_confluent_install.sh (both modes): the confluent.tier.*
#         settings and the mounted Secret reach the brokers, which ROLL one at a
#         time (topic data is kept). Skipped when the brokers already carry
#         them, with --skip-platform and with --from-platform-chain
#   [4/4] confirm the brokers carry the settings
#
# Usage:
#   ./1.2_tier_enable.sh [--dry-run] [--yes] [--skip-platform] [--from-platform-chain]
#
# Options:
#   --dry-run              report what would change; the operator-mode platform
#                          installer runs with --dry-run, nothing is written
#   --yes                  no confirmation prompt (also when stdin is no terminal)
#   --skip-platform        do not re-run ../1.1_confluent_install.sh
#   --from-platform-chain  called by the platform full installer right after its
#                          1.1: skip the platform re-run
#   -h, --help             this text
# ==============================================================================

DRY_RUN=false
ASSUME_YES=false
SKIP_PLATFORM=false
FROM_CHAIN=false
while (( $# > 0 )); do
    case "$1" in
        --dry-run)             DRY_RUN=true; shift ;;
        --yes|-y)              ASSUME_YES=true; shift ;;
        --skip-platform)       SKIP_PLATFORM=true; shift ;;
        --from-platform-chain) FROM_CHAIN=true; shift ;;
        -h|--help)             tierl_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done
export DRY_RUN

tierl_require_helpers
tierl_require_configured
tierl_defaults
eval "${OC_LOGIN:-true}"

NS="${PROJECT_CONFLUENT_SERVER:-}"
MODE="$(tierl_mode)"
[[ -n "${NS}" ]] || { echo "[ERROR] PROJECT_CONFLUENT_SERVER is not set." >&2; exit 1; }
oc get namespace "${NS}" >/dev/null 2>&1 || { echo "[ERROR] Project '${NS}' does not exist - install the platform first." >&2; exit 1; }

# From here on the enabled state is what is checked and rendered.
export CONFLUENT_TIER_ENABLED=true

echo "=============================================================================="
echo " Confluent Tiered Storage enable - project '${NS}' (${MODE} mode)"
echo "=============================================================================="
printf '  %-24s %s\n' \
    "bucket" "${CONFLUENT_TIER_S3_BUCKET:-(not set - run 1.1_tier_bucket.sh)}" \
    "endpoint" "${CONFLUENT_TIER_S3_ENDPOINT:-AWS S3}" \
    "new topics tier" "${CONFLUENT_TIER_ENABLE_DEFAULT}" \
    "local hotset (ms)" "${CONFLUENT_TIER_HOTSET_MS}" \
    "credentials secret" "$(tier_secret_name)"
echo ""

# ------------------------------------------------------------------------------
echo "[1/4] Check the settings"
_secret=false
tier_secret_present "${NS}" && _secret=true
_check_secret="${_secret}"
if ${DRY_RUN} && ! ${_secret}; then
    # A dry run may come before 1.1_tier_bucket.sh: check the rest, report the Secret.
    echo "[WARN] --dry-run: secret $(tier_secret_name) does not exist yet - a real run stops here until 1.1_tier_bucket.sh has created it." >&2
    _check_secret=true
fi
if ! tier_render_check --secret-present "${_check_secret}"; then
    echo "[ERROR] Fix the tiered storage settings above (0_tier_prepare_template_config.sh / 1.1_tier_bucket.sh) and re-run." >&2
    exit 1
fi
if ${_secret}; then
    echo "[INFO] Settings valid; secret $(tier_secret_name) present."
else
    echo "[INFO] Settings valid (secret $(tier_secret_name) still missing)."
fi

_run_platform=true _why=""
if ${FROM_CHAIN}; then
    _run_platform=false _why="--from-platform-chain: the platform installer has just applied these settings"
elif ${SKIP_PLATFORM}; then
    _run_platform=false _why="--skip-platform"
elif tierl_platform_in_sync "${NS}"; then
    _run_platform=false _why="the brokers already carry these tiered storage settings"
fi

if ! ${DRY_RUN} && ! ${ASSUME_YES} && ${_run_platform} && [[ -t 0 ]]; then
    echo "This re-runs the platform installer: every broker restarts, one at a time (topic data is kept)."
    cf_continue_or_abort
fi

# ------------------------------------------------------------------------------
echo "[2/4] Save CONFLUENT_TIER_ENABLED=true"
tierl_persist CONFLUENT_TIER_ENABLED true

# ------------------------------------------------------------------------------
echo "[3/4] Platform (broker settings, mounted Secret)"
if ${DRY_RUN}; then
    echo "[INFO] --dry-run: planned broker settings (configOverrides.server / scripts-mode env), credentials file mounted from secret $(tier_secret_name):"
    tier_overrides | sed 's/^/    /'
    tierl_vars_file
    if ${_run_platform} && [[ "${(L)$(tierl_file_value "${REPLY}" CONFLUENT_TIER_ENABLED)}" != true ]]; then
        echo "[INFO] --dry-run: the platform installer's own dry run below reloads the saved vars file, where CONFLUENT_TIER_ENABLED is not yet true,"
        echo "       so it does not show the confluent.tier.* settings, the mounted Secret or the checksum annotation planned above."
    fi
fi
if ${_run_platform}; then
    echo "[INFO] Re-running ../1.1_confluent_install.sh (${MODE} mode)."
    tierl_rerun_platform || { echo "[ERROR] The platform installer failed - tiered storage is saved as enabled; fix the cause and re-run this script." >&2; exit 1; }
else
    echo "[INFO] Skipped: ${_why}."
fi

# ------------------------------------------------------------------------------
echo "[4/4] Confirm"
if ${DRY_RUN}; then
    echo "[INFO] --dry-run: nothing was changed."
    exit 0
fi
if tierl_platform_in_sync "${NS}"; then
    echo "[INFO] The brokers carry the tiered storage settings."
elif ${FROM_CHAIN} || ${SKIP_PLATFORM}; then
    echo "[WARN] The brokers do not (yet) carry the tiered storage settings - run ../1.1_confluent_install.sh." >&2
else
    echo "[WARN] Could not confirm the tiered storage settings on the brokers - check with 1.3_tier_status.sh." >&2
fi
echo ""
echo "[INFO] Tiered storage enabled. Check it with 1.3_tier_status.sh (--verify round-trips data through the bucket)."
