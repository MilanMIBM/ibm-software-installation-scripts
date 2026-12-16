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
[[ -f "${_CP4D_REPO_ROOT}/src/helpers/confluent_cpc_helpers.sh" ]] && source "${_CP4D_REPO_ROOT}/src/helpers/confluent_cpc_helpers.sh"
source "${SCRIPT_DIR}/cpc_scripts_lib.sh"

# ==============================================================================
# Confluent Private Cloud (CPC) - preflight (read-only)
# ------------------------------------------------------------------------------
# Checks that the installed Confluent Platform can be promoted with the CPC
# settings in confluent_vars.sh. Changes nothing.
#
#   [1/7] CPC settings (cpc_check_config: values, MT prerequisites)
#   [2/7] project + platform present (scripts: statefulset/broker, operator: Kafka CR)
#   [3/7] Confluent Platform version: >= 8.1, >= 8.4 for Multi-Tenancy / gateway
#   [4/7] CFK version >= 3.4 (operator mode, Multi-Tenancy or gateway)
#   [5/7] license: is a CPC key set (never printed)
#   [6/7] metadata.version >= 4_1_IV1 (Intelligent Replication)
#   [7/7] gateway notes (trial route cap, exposure)
#
# Usage:
#   ./1.0_cpc_preflight.sh
#
# Options:
#   -h, --help   this text
#
# Exit status: 0 ok (warnings allowed), 1 error, 2 blocked (a requested
# feature is impossible here, e.g. Multi-Tenancy in scripts mode).
# ==============================================================================

while (( $# > 0 )); do
    case "$1" in
        -h|--help) cpcl_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done

cpcl_require_helpers
cpcl_defaults
eval "${OC_LOGIN:-true}"

NS="${PROJECT_CONFLUENT_SERVER:-}"
MODE="$(cpcl_mode)"
_errors=0 _blocked=0 _warns=0
_ok()      { print -r -- "  [OK]      $*"; }
_warn()    { print -r -- "  [WARN]    $*"; (( _warns += 1 )); }
_fail()    { print -r -- "  [ERROR]   $*"; (( _errors += 1 )); }
_block()   { print -r -- "  [BLOCKED] $*"; (( _blocked += 1 )); }

_mt_requested=false _gw_requested=false _ir_requested=false
cpc_flag CONFLUENT_CPC_MULTI_TENANCY false && _mt_requested=true
cpc_flag CONFLUENT_CPC_GATEWAY_ENABLED false && _gw_requested=true
cpc_flag CONFLUENT_CPC_INTELLIGENT_REPLICATION true && _ir_requested=true

echo "=============================================================================="
echo " Confluent Private Cloud preflight - project '${NS:-?}' (${MODE} mode)"
echo "=============================================================================="
echo "  requested: IR=${_ir_requested} MT=${_mt_requested} gateway=${_gw_requested}"
echo ""

# ------------------------------------------------------------------------------
echo "[1/7] CPC settings"
if ! cpc_configured; then
    _fail "CONFLUENT_PRIVATE_CLOUD_ENABLED is not set: the CPC block is missing from confluent_vars.sh."
    echo "        Add it with promote_instance_to_confluent_private_cloud/0_cpc_prepare_template_config.sh or the notebook."
    echo ""
    echo "[ERROR] Preflight failed: CPC is not configured." >&2
    exit 1
fi
cpc_enabled && _ok "CONFLUENT_PRIVATE_CLOUD_ENABLED=true" \
    || print -r -- "  [INFO]    CONFLUENT_PRIVATE_CLOUD_ENABLED=${CONFLUENT_PRIVATE_CLOUD_ENABLED:-} - 1.1_cpc_promote.sh sets it to true."
if [[ "${MODE}" == scripts ]] && ${_mt_requested}; then
    _block "Multi-Tenancy needs operator mode (CFK 3.4); scripts mode has no documented broker config for it."
fi
# cpc_check_config checks against the enabled state; run it as if promoted.
_cc_out="$(CONFLUENT_PRIVATE_CLOUD_ENABLED=true cpc_check_config 2>&1)"; _cc_rc=$?
[[ -n "${_cc_out}" ]] && print -r -- "${_cc_out}" | sed 's/^/        /'
if (( _cc_rc != 0 )); then
    _fail "cpc_check_config reported errors (above)."
else
    _ok "settings valid"
fi
[[ -n "${NS}" ]] || { _fail "PROJECT_CONFLUENT_SERVER is not set."; }

# ------------------------------------------------------------------------------
echo "[2/7] Project and platform"
if [[ -z "${NS}" ]] || ! oc get namespace "${NS}" >/dev/null 2>&1; then
    _fail "project '${NS}' not found - install the platform first (../full_installprocess-confluent_platform.sh)."
elif ! cpcl_platform_present "${NS}"; then
    if [[ "${MODE}" == operator ]]; then
        _fail "no Kafka CR 'kafka' in ${NS} - install the platform first."
    else
        _fail "no statefulset/broker in ${NS} - install the platform first."
    fi
else
    [[ "${MODE}" == operator ]] && _ok "Kafka CR kafka in ${NS}" || _ok "statefulset/broker in ${NS}"
fi

# ------------------------------------------------------------------------------
echo "[3/7] Confluent Platform version"
_cp="$(cpcl_cp_version "${NS}")"
_need="8.1"
{ ${_mt_requested} || ${_gw_requested}; } && _need="8.4"
if [[ -z "${_cp}" || "${_cp}" != [0-9]* ]]; then
    _warn "could not read the running CP version (image tag '${_cp:-none}'); needs >= ${_need}."
elif cpcl_ver_ge "${_cp}" "${_need}"; then
    _ok "CP ${_cp} (>= ${_need})"
elif ${_mt_requested} || ${_gw_requested}; then
    _fail "CP ${_cp} is older than ${_need} (needed for Multi-Tenancy / the gateway)."
else
    _fail "CP ${_cp} is older than 8.1 (Intelligent Replication needs CPC 8.1+)."
fi

# ------------------------------------------------------------------------------
echo "[4/7] CFK version"
if [[ "${MODE}" != operator ]]; then
    print -r -- "  [INFO]    scripts mode - no CFK."
elif ! ${_mt_requested} && ! ${_gw_requested}; then
    print -r -- "  [INFO]    not needed (no Multi-Tenancy, no gateway)."
else
    (( ${+functions[cfo_detect]} )) || source "${_CP4D_REPO_ROOT}/src/helpers/confluent_operator_helpers.sh"
    CFO_VERSION=""
    cfo_detect "${CFO_PKG_CFK:-confluent-for-kubernetes}" "${NS}" >/dev/null 2>&1 || true
    _cfk="${CFO_VERSION:-}"
    _cfk="${_cfk#v}"
    if [[ -z "${_cfk}" ]]; then
        _warn "could not read the CFK version (OLM); Multi-Tenancy and the gateway need CFK >= 3.4."
    elif cpcl_ver_ge "${_cfk}" 3.4; then
        _ok "CFK ${_cfk} (>= 3.4)"
    else
        _fail "CFK ${_cfk} is older than 3.4 - upgrade first (../utility_scripts_confluent_platform/x.7_confluent_operator_upgrade.sh)."
    fi
fi

# ------------------------------------------------------------------------------
echo "[5/7] License"
if [[ -n "${CONFLUENT_CPC_LICENSE_KEY:-}" ]]; then
    _ok "CONFLUENT_CPC_LICENSE_KEY is set (value not shown)."
elif [[ -n "${CONFLUENT_LICENSE_KEY:-}" ]]; then
    _warn "no CONFLUENT_CPC_LICENSE_KEY - falling back to CONFLUENT_LICENSE_KEY; CPC features stay off unless that key is CPC-entitled."
else
    _warn "no license key at all - brokers use the stored license or the trial; CPC features need a CPC entitlement."
fi

# ------------------------------------------------------------------------------
echo "[6/7] metadata.version (Intelligent Replication)"
if ! ${_ir_requested}; then
    print -r -- "  [INFO]    Intelligent Replication not requested."
else
    _mv="$(cpc_metadata_version "${NS}" 2>/dev/null || true)"
    if [[ -n "${_mv}" ]]; then
        if cpc_metadata_version_ok "${_mv}"; then
            _ok "metadata.version ${_mv} (>= 4_1_IV1)"
        else
            _fail "metadata.version ${_mv} is below 4_1_IV1 - finalize the upgrade first (kafka-features upgrade --metadata 4.1-IV1)."
        fi
    else
        _warn "could not read metadata.version (got '${_mv:-nothing}'); Intelligent Replication needs >= 4_1_IV1."
    fi
fi

# ------------------------------------------------------------------------------
echo "[7/7] Gateway"
if ! ${_gw_requested}; then
    print -r -- "  [INFO]    gateway not requested."
else
    if [[ -z "${CONFLUENT_CPC_LICENSE_KEY:-}${CONFLUENT_LICENSE_KEY:-}" ]]; then
        _warn "no license key - the gateway runs in TRIAL mode (at most 4 routes)."
    else
        _ok "the gateway gets the license through secret ${CONFLUENT_CPC_GATEWAY_LICENSE_SECRET} (key licenses.txt)."
    fi
    case "${CONFLUENT_CPC_GATEWAY_EXPOSE}" in
        internal)     print -r -- "  [INFO]    exposed in-cluster only (ClusterIP)." ;;
        loadbalancer) print -r -- "  [INFO]    exposed through a LoadBalancer Service (needs a load-balancer provider)." ;;
        nodeport)     print -r -- "  [INFO]    exposed through NodePorts (bootstrap + one per broker)." ;;
    esac
fi
if ${_mt_requested} && [[ "${MODE}" == operator && "${CONFLUENT_EXTERNAL_KAFKA_ENABLED:-false}" == true ]]; then
    _warn "external tenant routing over OpenShift routes is ambiguous for Multi-Tenancy; use loadBalancer or staticForHostBasedRouting."
fi

echo ""
if (( _blocked > 0 )); then
    echo "[BLOCKED] Preflight: ${_blocked} blocked, ${_errors} error(s), ${_warns} warning(s)." >&2
    exit 2
fi
if (( _errors > 0 )); then
    echo "[ERROR] Preflight: ${_errors} error(s), ${_warns} warning(s)." >&2
    exit 1
fi
echo "[INFO] Preflight passed (${_warns} warning(s)). Next: 1.1_cpc_promote.sh"
exit 0
