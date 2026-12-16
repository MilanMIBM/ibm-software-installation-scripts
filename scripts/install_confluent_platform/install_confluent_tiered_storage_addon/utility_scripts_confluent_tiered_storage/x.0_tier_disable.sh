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
source "${SCRIPT_DIR:h}/tier_scripts_lib.sh"

# ==============================================================================
# Confluent Tiered Storage - pause or remove
# ------------------------------------------------------------------------------
# --pause (default): stops tiering NEW data and keeps everything readable.
#   [1/3] list the topics with their own confluent.tier.* settings (they keep them)
#   [2/3] save CONFLUENT_TIER_ENABLE_DEFAULT=false to confluent_vars.sh
#   [3/3] re-run ../../1.1_confluent_install.sh: confluent.tier.enable=false on
#         the brokers (they ROLL); data already in the bucket stays readable
#         (confluent.tier.feature stays true). Resume with 0_tier_prepare_template_config.sh
#         --resume and ../1.2_tier_enable.sh.
#
# --remove: takes the feature off the brokers (CONFLUENT_TIER_ENABLED=false ->
#   no confluent.tier.* settings at all). Segments already in the bucket become
#   UNREADABLE for the brokers: topics lose that part of their history. You type
#   REMOVE to confirm (unless --yes --force). With --delete-bucket the derived
#   credentials Secret and (source obc) the ObjectBucketClaim are deleted after
#   the roll - the bucket and every object in it are gone for good.
#
# Usage:
#   ./x.0_tier_disable.sh [--pause | --remove [--delete-bucket]] [--dry-run] [--yes] [--force] [--skip-platform]
#
# Options:
#   --pause           new data is no longer tiered (default)
#   --remove          remove the feature (IRREVERSIBLE for tiered data)
#   --delete-bucket   with --remove: delete the Secret and the ObjectBucketClaim
#   --dry-run         report the plan only, change nothing
#   --yes             no "Continue?" prompt (the REMOVE confirmation stays
#                     unless --force is given too)
#   --force           with --yes: no typed REMOVE confirmation
#   --skip-platform   save the setting, do not re-run the platform installer
#   -h, --help        this text
# ==============================================================================

ACTION=pause DELETE_BUCKET=false DRY_RUN=false ASSUME_YES=false FORCE=false SKIP_PLATFORM=false
while (( $# > 0 )); do
    case "$1" in
        --pause)         ACTION=pause; shift ;;
        --remove)        ACTION=remove; shift ;;
        --delete-bucket) DELETE_BUCKET=true; shift ;;
        --dry-run)       DRY_RUN=true; shift ;;
        --yes|-y)        ASSUME_YES=true; shift ;;
        --force)         FORCE=true; shift ;;
        --skip-platform) SKIP_PLATFORM=true; shift ;;
        -h|--help)       tierl_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done
if ${DELETE_BUCKET} && [[ "${ACTION}" != remove ]]; then
    echo "[ERROR] --delete-bucket only goes with --remove (a paused cluster still reads the bucket)." >&2
    exit 1
fi
export DRY_RUN

tierl_require_helpers
tierl_require_configured
tierl_defaults
eval "${OC_LOGIN:-true}"
NS="${PROJECT_CONFLUENT_SERVER:-}"
MODE="$(tierl_mode)"
oc get namespace "${NS}" >/dev/null 2>&1 || { echo "[ERROR] Project '${NS}' does not exist." >&2; exit 1; }
tierl_vars_file; VARS_FILE="${REPLY}"

echo "=============================================================================="
echo " Confluent Tiered Storage ${ACTION} - project '${NS}' (${MODE} mode)"
echo "=============================================================================="
printf '  %-22s %s\n' \
    "currently" "CONFLUENT_TIER_ENABLED=${CONFLUENT_TIER_ENABLED:-} CONFLUENT_TIER_ENABLE_DEFAULT=${CONFLUENT_TIER_ENABLE_DEFAULT}" \
    "vars file" "${VARS_FILE}" \
    "brokers" "$(${SKIP_PLATFORM} && print -r -- 'not touched (--skip-platform)' || print -r -- 'ROLL with the new setting')"
echo ""

# Topics with their own tier settings (dynamic topic configs); best-effort, needs the admin client.
_topic_overrides() {
    tierl_client_setup "${NS}" || return 0
    local -a cfg=()
    [[ -n "${TIERL_CFG}" ]] && cfg=(--command-config "${TIERL_CFG}")
    tierl_exec "${NS}" kafka-configs --bootstrap-server "${TIERL_BOOTSTRAP}" "${cfg[@]}" --describe \
        --entity-type topics 2>/dev/null | awk '
            /^Dynamic configs for topic / { t = $5; sub(/:$/, "", t); next }
            /confluent\.tier\./ { sub(/^[ \t]+/, ""); split($0, a, " "); print "    " t ": " a[1] }' || true
    tierl_client_cleanup "${NS}"
}

if [[ "${ACTION}" == remove ]]; then
    echo "------------------------------------------------------------------------------"
    echo " REMOVING TIERED STORAGE MAKES THE DATA ALREADY IN THE BUCKET UNREADABLE"
    echo "------------------------------------------------------------------------------"
    echo "[WARN] confluent.tier.feature goes away: the brokers can no longer fetch tiered"
    echo "[WARN] segments, so every tiered topic loses that part of its history. Pause instead"
    echo "[WARN] (--pause) to stop tiering new data and keep the old data readable."
    ${DELETE_BUCKET} && echo "[WARN] --delete-bucket: the bucket and every object in it are deleted afterwards."
    echo "------------------------------------------------------------------------------"
    echo ""
fi

if ${DRY_RUN}; then
    echo "[INFO] --dry-run plan:"
    if [[ "${ACTION}" == pause ]]; then
        echo "  [1/3] list topics with their own confluent.tier.* settings (kept)"
        echo "  [2/3] save CONFLUENT_TIER_ENABLE_DEFAULT=false to ${VARS_FILE##*/}"
        ${SKIP_PLATFORM} && echo "  [3/3] platform installer not run (--skip-platform)" \
            || echo "  [3/3] re-run ../../1.1_confluent_install.sh (brokers roll, confluent.tier.enable=false)"
    else
        echo "  [1/3] typed REMOVE confirmation"
        echo "  [2/3] save CONFLUENT_TIER_ENABLED=false to ${VARS_FILE##*/}"
        ${SKIP_PLATFORM} && echo "  [3/3] platform installer not run (--skip-platform)" \
            || echo "  [3/3] re-run ../../1.1_confluent_install.sh (brokers roll without any confluent.tier.* setting)"
        if ${DELETE_BUCKET}; then
            echo "  then delete:"
            tier_uninstall_cleanup "${NS}"
        fi
    fi
    echo "[INFO] --dry-run: nothing was changed."
    exit 0
fi

if [[ "${ACTION}" == pause ]]; then
    if ! ${ASSUME_YES}; then
        echo "This stops tiering new data and restarts every broker, one at a time (topic data is kept)."
        cf_continue_or_abort
    fi
    echo "[1/3] Topics with their own tier settings (they keep them)"
    _list="$(_topic_overrides)"
    [[ -n "${_list}" ]] && print -r -- "${_list}" || echo "  (none found)"
    echo "[2/3] Save CONFLUENT_TIER_ENABLE_DEFAULT=false"
    tierl_persist CONFLUENT_TIER_ENABLE_DEFAULT false
    echo "[3/3] Platform (confluent.tier.enable=false)"
    if ${SKIP_PLATFORM}; then
        echo "[INFO] --skip-platform: the brokers keep tiering new data until ../../1.1_confluent_install.sh runs."
    elif tier_enabled; then
        tierl_rerun_platform || { echo "[ERROR] The platform installer failed - the pause is saved; fix the cause and re-run ../../1.1_confluent_install.sh." >&2; exit 1; }
    else
        echo "[INFO] CONFLUENT_TIER_ENABLED is not true - nothing on the brokers to change."
    fi
    echo ""
    echo "[INFO] Tiered storage paused. Resume with ../0_tier_prepare_template_config.sh --resume, then ../1.2_tier_enable.sh."
    exit 0
fi

# ------------------------------------------------------------------------------ remove
if ! ${ASSUME_YES}; then
    echo "This removes Tiered Storage from the brokers and restarts every broker, one at a time."
    cf_continue_or_abort
fi
echo "[1/3] Confirm"
if ${ASSUME_YES} && ${FORCE}; then
    echo "[INFO] --yes --force: no typed confirmation."
elif ! tierl_typed_confirm REMOVE "Tiered data in bucket ${CONFLUENT_TIER_S3_BUCKET:-?} becomes unreadable for the brokers."; then
    echo "[INFO] Aborted - nothing changed."
    exit 0
fi
echo "[2/3] Save CONFLUENT_TIER_ENABLED=false"
tierl_persist CONFLUENT_TIER_ENABLED false
echo "[3/3] Platform (no confluent.tier.* settings)"
if ${SKIP_PLATFORM}; then
    echo "[INFO] --skip-platform: the brokers keep Tiered Storage until ../../1.1_confluent_install.sh runs."
else
    tierl_rerun_platform || { echo "[ERROR] The platform installer failed - the removal is saved; fix the cause and re-run ../../1.1_confluent_install.sh." >&2; exit 1; }
fi
if ${DELETE_BUCKET}; then
    if ${SKIP_PLATFORM}; then
        echo "[WARN] --delete-bucket skipped: the brokers still use the bucket (--skip-platform)." >&2
    else
        echo "[INFO] Deleting the credentials Secret and the bucket..."
        tier_uninstall_cleanup "${NS}"
    fi
fi
echo ""
echo "[INFO] Tiered storage removed. Enable it again with ../1.2_tier_enable.sh (a new, empty bucket is fine)."
