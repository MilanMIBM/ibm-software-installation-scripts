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
# Confluent Tiered Storage - per-topic settings
# ------------------------------------------------------------------------------
# Lists or changes a topic's own tiering (topic configs, no broker restart):
#
#   --list          topics with their own confluent.tier.* settings
#   --enable T      confluent.tier.enable=true on topic T
#   --disable T     confluent.tier.enable=false on topic T (already tiered
#                   segments stay readable)
#   --hotset-ms N   with --enable / --disable: also confluent.tier.local.hotset.ms=N
#
# Runs kafka-configs inside the first broker pod with the admin credential
# (written into the pod over stdin, removed afterwards). Compacted topics are
# never tiered.
#
# Usage:
#   ./x.1_tier_topic.sh --list | --enable TOPIC | --disable TOPIC [--hotset-ms N] [--dry-run]
#
# Options:
#   --dry-run    print the kafka-configs call, change nothing
#   -h, --help   this text
# ==============================================================================

ACTION="" TOPIC="" HOTSET="" DRY_RUN=false
while (( $# > 0 )); do
    case "$1" in
        --list)      ACTION=list; shift ;;
        --enable)    h_need_value "$1" "${2:-}"; ACTION=enable; TOPIC="$2"; shift 2 ;;
        --disable)   h_need_value "$1" "${2:-}"; ACTION=disable; TOPIC="$2"; shift 2 ;;
        --hotset-ms) h_need_value "$1" "${2:-}"; HOTSET="$2"; shift 2 ;;
        --dry-run)   DRY_RUN=true; shift ;;
        -h|--help)   tierl_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done
[[ -n "${ACTION}" ]] || { echo "[ERROR] One of --list, --enable TOPIC, --disable TOPIC is required. Use --help." >&2; exit 1; }
if [[ -n "${TOPIC}" && ! "${TOPIC}" =~ '^[A-Za-z0-9._-]+$' ]]; then
    echo "[ERROR] '${TOPIC}' is not a valid topic name." >&2; exit 1
fi
if [[ -n "${HOTSET}" ]]; then
    [[ "${ACTION}" != list ]] || { echo "[ERROR] --hotset-ms goes with --enable / --disable." >&2; exit 1; }
    [[ "${HOTSET}" == (<->|-1) ]] || { echo "[ERROR] --hotset-ms must be a whole number of milliseconds or -1." >&2; exit 1; }
fi
export DRY_RUN

tierl_require_helpers
tierl_require_configured
tierl_defaults
eval "${OC_LOGIN:-true}"
NS="${PROJECT_CONFLUENT_SERVER:-}"
oc get namespace "${NS}" >/dev/null 2>&1 || { echo "[ERROR] Project '${NS}' does not exist." >&2; exit 1; }
if [[ "${ACTION}" != list ]] && ! tier_enabled; then
    echo "[WARN] CONFLUENT_TIER_ENABLED is not true: the topic setting is stored but nothing is tiered until 1.2_tier_enable.sh." >&2
fi

if [[ "${ACTION}" == list ]]; then
    echo "[1/1] Topics with their own confluent.tier.* settings in '${NS}'"
else
    _value=true
    [[ "${ACTION}" == disable ]] && _value=false
    _add="confluent.tier.enable=${_value}"
    [[ -n "${HOTSET}" ]] && _add+=",confluent.tier.local.hotset.ms=${HOTSET}"
    echo "[1/1] Topic ${TOPIC}: ${_add}"
    if ${DRY_RUN}; then
        echo "  [DRY-RUN] kafka-configs --alter --entity-type topics --entity-name ${TOPIC} --add-config ${_add}"
        echo "[INFO] --dry-run: nothing was changed."
        exit 0
    fi
fi

tierl_client_setup "${NS}" || { echo "[ERROR] No admin client credentials for the broker pod (secret ${CONFLUENT_SASL_SECRET})." >&2; exit 1; }
_cfg=()
[[ -n "${TIERL_CFG}" ]] && _cfg=(--command-config "${TIERL_CFG}")
_rc=0
{
    if [[ "${ACTION}" == list ]]; then
        _out="$(tierl_exec "${NS}" kafka-configs --bootstrap-server "${TIERL_BOOTSTRAP}" "${_cfg[@]}" --describe \
            --entity-type topics 2>/dev/null | awk '
                /^Dynamic configs for topic / { t = $5; sub(/:$/, "", t); next }
                /confluent\.tier\./ { sub(/^[ \t]+/, ""); split($0, a, " "); print "  " t ": " a[1] }')" || _rc=1
        [[ -n "${_out}" ]] && print -r -- "${_out}" || echo "  (none - every topic follows the broker default confluent.tier.enable=${CONFLUENT_TIER_ENABLE_DEFAULT})"
    else
        tierl_exec "${NS}" kafka-configs --bootstrap-server "${TIERL_BOOTSTRAP}" "${_cfg[@]}" --alter \
            --entity-type topics --entity-name "${TOPIC}" --add-config "${_add}" || _rc=1
    fi
} always {
    tierl_client_cleanup "${NS}"
}
(( _rc == 0 )) || { echo "[ERROR] kafka-configs failed (above)." >&2; exit 1; }
[[ "${ACTION}" == list ]] || echo "[INFO] Topic ${TOPIC} updated (no restart needed)."
