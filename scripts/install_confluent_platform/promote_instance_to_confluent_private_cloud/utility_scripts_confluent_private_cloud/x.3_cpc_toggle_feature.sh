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
# Confluent Private Cloud (CPC) - switch one feature on or off
# ------------------------------------------------------------------------------
# Saves the switch to confluent_vars.sh and applies only what it needs:
#
#   --ir on|off              CONFLUENT_CPC_INTELLIGENT_REPLICATION; re-runs
#                            ../1.1_confluent_install.sh (brokers ROLL)
#   --multi-tenancy on|off   CONFLUENT_CPC_MULTI_TENANCY (operator mode only;
#                            scripts mode: [BLOCKED], exit 2); re-runs the
#                            platform installer (brokers ROLL). off is refused
#                            while tenants exist (x.2_cpc_tenant.sh --delete)
#   --gateway on|off         CONFLUENT_CPC_GATEWAY_ENABLED; deploys / removes
#                            the gateway (x.1_cpc_gateway.sh logic), no roll
#
# Several switches in one run share a single platform re-run. While CPC is not
# promoted (CONFLUENT_PRIVATE_CLOUD_ENABLED != true) the switch is only saved:
# 1.1_cpc_promote.sh applies it.
#
# Usage:
#   ./x.3_cpc_toggle_feature.sh --ir off
#   ./x.3_cpc_toggle_feature.sh --gateway on --dry-run
#   ./x.3_cpc_toggle_feature.sh --multi-tenancy on --yes
#
# Options:
#   --ir on|off
#   --multi-tenancy on|off
#   --gateway on|off
#   --dry-run       report what would change, change nothing
#   --yes           no confirmation prompt
#   -h, --help      this text
# ==============================================================================

IR="" MT="" GW="" DRY_RUN=false ASSUME_YES=false
_onoff() {
    case "${(L)2:-}" in
        on|true|yes)   print -r -- true ;;
        off|false|no)  print -r -- false ;;
        *) echo "[ERROR] $1 expects on or off (got '${2:-}')." >&2; exit 1 ;;
    esac
}
while (( $# > 0 )); do
    case "$1" in
        --ir)             IR="$(_onoff "$1" "${2:-}")"; shift 2 ;;
        --multi-tenancy)  MT="$(_onoff "$1" "${2:-}")"; shift 2 ;;
        --gateway)        GW="$(_onoff "$1" "${2:-}")"; shift 2 ;;
        --dry-run)        DRY_RUN=true; shift ;;
        --yes|-y)         ASSUME_YES=true; shift ;;
        -h|--help)        cpcl_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done
[[ -n "${IR}${MT}${GW}" ]] || { echo "[ERROR] Give at least one of --ir, --multi-tenancy, --gateway (on|off). Use --help." >&2; exit 1; }
export DRY_RUN

cpcl_require_helpers
cpcl_defaults
cpc_configured || { echo "[ERROR] Confluent Private Cloud is not configured - add it with ../0_cpc_prepare_template_config.sh first." >&2; exit 1; }

if [[ "${MT}" == true ]] && ! cf_is_operator_mode; then
    echo "[BLOCKED] Multi-Tenancy needs operator mode (CFK 3.4); this platform runs in scripts mode." >&2
    exit 2
fi

eval "${OC_LOGIN:-true}"
NS="${PROJECT_CONFLUENT_SERVER:-}"
oc get namespace "${NS}" >/dev/null 2>&1 || { echo "[ERROR] Project '${NS}' does not exist." >&2; exit 1; }

_cur_ir=false _cur_mt=false _cur_gw=false
cpc_flag CONFLUENT_CPC_INTELLIGENT_REPLICATION true && _cur_ir=true
cpc_flag CONFLUENT_CPC_MULTI_TENANCY false && _cur_mt=true
cpc_flag CONFLUENT_CPC_GATEWAY_ENABLED false && _cur_gw=true

typeset -a _changes
[[ -n "${IR}" && "${IR}" != "${_cur_ir}" ]] && _changes+=("CONFLUENT_CPC_INTELLIGENT_REPLICATION ${IR}")
[[ -n "${MT}" && "${MT}" != "${_cur_mt}" ]] && _changes+=("CONFLUENT_CPC_MULTI_TENANCY ${MT}")
[[ -n "${GW}" && "${GW}" != "${_cur_gw}" ]] && _changes+=("CONFLUENT_CPC_GATEWAY_ENABLED ${GW}")

echo "=============================================================================="
echo " Confluent Private Cloud feature switch - project '${NS}' ($(cpcl_mode) mode)"
echo "=============================================================================="
printf '  %-26s %s\n' \
    "Intelligent Replication" "${_cur_ir}${IR:+ -> ${IR}}" \
    "Multi-Tenancy" "${_cur_mt}${MT:+ -> ${MT}}" \
    "gateway" "${_cur_gw}${GW:+ -> ${GW}}" \
    "CPC promoted" "$(cpc_enabled && print -r -- yes || print -r -- 'no - the switch is only saved')"
echo ""

if (( ! ${#_changes} )); then
    echo "[INFO] Nothing to change."
    exit 0
fi

if [[ "${MT}" == false && "${_cur_mt}" == true ]]; then
    _lkcs=(${(f)"$(cpcl_lkc_names "${NS}")"})
    if (( ${#_lkcs} )); then
        echo "[ERROR] Multi-Tenancy cannot be turned off while tenants exist (CFK refuses it): ${(j:, :)_lkcs}" >&2
        echo "[ERROR] Delete them first with x.2_cpc_tenant.sh --delete NAME (or x.0_cpc_deactivate.sh --decommission-tenants)." >&2
        exit 1
    fi
fi

_roll=false
cpc_enabled && [[ -n "${IR}${MT}" ]] && [[ "${IR:-${_cur_ir}}" != "${_cur_ir}" || "${MT:-${_cur_mt}}" != "${_cur_mt}" ]] && _roll=true

if ! ${DRY_RUN} && ! ${ASSUME_YES} && ${_roll}; then
    echo "This re-runs the platform installer: every broker restarts, one at a time (topic data is kept)."
    cf_continue_or_abort
fi

_steps=$(( ${#_changes} + 2 )) _i=0
for _c in "${_changes[@]}"; do
    (( _i += 1 ))
    echo "[${_i}/${_steps}] save ${_c% *}=${_c##* }"
    cpcl_persist "${_c% *}" "${_c##* }"
done

(( _i += 1 ))
echo "[${_i}/${_steps}] Platform"
if ! cpc_enabled; then
    echo "[INFO] CPC is not promoted - saved only; 1.1_cpc_promote.sh applies it."
    exit 0
elif ${_roll}; then
    cpcl_rerun_platform || { echo "[ERROR] The platform installer failed - the switch is saved; fix the cause and re-run ../1.1_confluent_install.sh." >&2; exit 1; }
else
    echo "[INFO] No broker change needed."
fi

(( _i += 1 ))
echo "[${_i}/${_steps}] Gateway"
if [[ -n "${GW}" && "${GW}" != "${_cur_gw}" ]]; then
    if [[ "${GW}" == true ]]; then
        cpcl_gateway_apply "${NS}"
    else
        cpcl_gateway_delete "${NS}"
    fi
else
    echo "[INFO] No gateway change."
fi

echo ""
${DRY_RUN} && echo "[INFO] --dry-run: nothing was changed." || echo "[INFO] Done. Check with ../1.2_cpc_status.sh."
