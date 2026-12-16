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
# Confluent Gateway (plain Confluent Platform) - preflight (read-only)
# ------------------------------------------------------------------------------
# Checks that the Confluent Gateway can be deployed in front of the installed
# Confluent Platform with the CONFLUENT_GATEWAY_* settings. Changes nothing.
#
#   [1/5] gateway settings (gw_check_config cp: values, name clash with the
#         Confluent Private Cloud gateway)
#   [2/5] project + platform present (scripts: statefulset/broker, operator: Kafka CR)
#   [3/5] Confluent Platform version >= 8.4
#   [4/5] CFK version >= 3.4 (operator mode)
#   [5/5] license (trial or key, never printed), exposure, objects of the same
#         name that are not this gateway's
#
# Usage:
#   ./1.0_gateway_preflight.sh
#
# Options:
#   -h, --help   this text
#
# Exit status: 0 ok (warnings allowed), 1 error.
# ==============================================================================

while (( $# > 0 )); do
    case "$1" in
        -h|--help) cpcl_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done

cpcl_require_helpers
eval "${OC_LOGIN:-true}"

NS="${PROJECT_CONFLUENT_SERVER:-}"
MODE="$(cpcl_mode)"
_errors=0 _warns=0
_ok()      { print -r -- "  [OK]      $*"; }
_warn()    { print -r -- "  [WARN]    $*"; (( _warns += 1 )); }
_fail()    { print -r -- "  [ERROR]   $*"; (( _errors += 1 )); }

echo "=============================================================================="
echo " Confluent Gateway preflight - project '${NS:-?}' (${MODE} mode)"
echo "=============================================================================="

# ------------------------------------------------------------------------------
echo "[1/5] Gateway settings"
if ! gw_configured; then
    _fail "no CONFLUENT_GATEWAY_* setting: the gateway block is missing from confluent_vars.sh."
    echo "        Add it with install_confluent_gateway_addon/0_gateway_prepare_template_config.sh or the notebook."
    echo ""
    echo "[ERROR] Preflight failed: the Confluent Gateway is not configured." >&2
    exit 1
fi
gw_defaults cp
GW_NAME="$(gw_var cp NAME)"
gw_enabled && _ok "CONFLUENT_GATEWAY_ENABLED=true" \
    || print -r -- "  [INFO]    CONFLUENT_GATEWAY_ENABLED=${CONFLUENT_GATEWAY_ENABLED:-} - 1.1_gateway_apply.sh sets it to true."
# The rules check the enabled gateway; run them as if applied.
_cc_out="$(CONFLUENT_GATEWAY_ENABLED=true gw_check_config cp 2>&1)"; _cc_rc=$?
[[ -n "${_cc_out}" ]] && print -r -- "${_cc_out}" | sed 's/^/        /'
if (( _cc_rc != 0 )); then
    _fail "gw_check_config reported errors (above)."
else
    _ok "settings valid (gateway ${GW_NAME}, $(gw_var cp REPLICAS) replicas, image $(gw_var cp IMAGE))"
fi
[[ -n "${NS}" ]] || _fail "PROJECT_CONFLUENT_SERVER is not set."

# ------------------------------------------------------------------------------
echo "[2/5] Project and platform"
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
echo "[3/5] Confluent Platform version"
_cp="$(cpcl_cp_version "${NS}")"
if [[ -z "${_cp}" || "${_cp}" != [0-9]* ]]; then
    _warn "could not read the running CP version (image tag '${_cp:-none}'); the gateway is documented with >= 8.4."
elif cpcl_ver_ge "${_cp}" 8.4; then
    _ok "CP ${_cp} (>= 8.4)"
else
    _fail "CP ${_cp} is older than 8.4 (the Confluent Gateway add-on is documented with CP 8.4 / CFK 3.4)."
fi

# ------------------------------------------------------------------------------
echo "[4/5] CFK version"
if [[ "${MODE}" != operator ]]; then
    print -r -- "  [INFO]    scripts mode - no CFK (the gateway runs as a Deployment)."
else
    (( ${+functions[cfo_detect]} )) || source "${_CP4D_REPO_ROOT}/src/helpers/confluent_operator_helpers.sh"
    CFO_VERSION=""
    cfo_detect "${CFO_PKG_CFK:-confluent-for-kubernetes}" "${NS}" >/dev/null 2>&1 || true
    _cfk="${CFO_VERSION:-}"
    _cfk="${_cfk#v}"
    if [[ -z "${_cfk}" ]]; then
        _warn "could not read the CFK version (OLM); the Gateway CR needs CFK >= 3.4."
    elif cpcl_ver_ge "${_cfk}" 3.4; then
        _ok "CFK ${_cfk} (>= 3.4)"
    else
        _fail "CFK ${_cfk} is older than 3.4 - upgrade first (../utility_scripts_confluent_platform/x.7_confluent_operator_upgrade.sh)."
    fi
fi

# ------------------------------------------------------------------------------
echo "[5/5] License, exposure, name"
if [[ -n "${CONFLUENT_GATEWAY_LICENSE_KEY:-}" ]]; then
    _ok "CONFLUENT_GATEWAY_LICENSE_KEY is set (value not shown) - secret $(gw_var cp LICENSE_SECRET), key licenses.txt."
elif [[ -n "${CONFLUENT_LICENSE_KEY:-}" ]]; then
    _warn "no CONFLUENT_GATEWAY_LICENSE_KEY - the gateway gets CONFLUENT_LICENSE_KEY, which must include the Gateway add-on (1.1_gateway_apply.sh --trial runs it unlicensed)."
else
    print -r -- "  [INFO]    no license key - the gateway runs in TRIAL mode (at most 4 routes; the scripts deploy 1)."
fi
case "$(gw_var cp EXPOSE)" in
    internal)     print -r -- "  [INFO]    exposed in-cluster only (ClusterIP)." ;;
    loadbalancer) print -r -- "  [INFO]    exposed through a LoadBalancer Service (needs a load-balancer provider)." ;;
    nodeport)     print -r -- "  [INFO]    exposed through NodePorts (bootstrap + one per broker)." ;;
esac
if [[ -n "${NS}" ]]; then
    _owner="$(oc get deployment "${GW_NAME}" -n "${NS}" -o jsonpath='{.metadata.labels.app\.kubernetes\.io/component}' 2>/dev/null || true)"
    _exists="$(oc get deployment "${GW_NAME}" -n "${NS}" -o name --ignore-not-found 2>/dev/null || true)"
    if [[ -n "${_exists}" && "${_owner}" == cpc-gateway ]]; then
        _fail "deployment/${GW_NAME} in ${NS} is the Confluent Private Cloud gateway - pick another CONFLUENT_GATEWAY_NAME."
    elif [[ -n "${_exists}" ]]; then
        print -r -- "  [INFO]    deployment/${GW_NAME} exists - 1.1_gateway_apply.sh updates it."
    else
        _ok "no object named ${GW_NAME} yet."
    fi
fi

echo ""
if (( _errors > 0 )); then
    echo "[ERROR] Preflight: ${_errors} error(s), ${_warns} warning(s)." >&2
    exit 1
fi
echo "[INFO] Preflight passed (${_warns} warning(s)). Next: 1.1_gateway_apply.sh"
exit 0
