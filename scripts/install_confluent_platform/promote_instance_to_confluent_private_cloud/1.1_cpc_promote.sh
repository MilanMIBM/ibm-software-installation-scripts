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
[[ -f "${_CP4D_REPO_ROOT}/src/helpers/confluent_cpc_helpers.sh" ]] && source "${_CP4D_REPO_ROOT}/src/helpers/confluent_cpc_helpers.sh"
source "${SCRIPT_DIR}/cpc_scripts_lib.sh"

# ==============================================================================
# Confluent Private Cloud (CPC) - promote the installed platform
# ------------------------------------------------------------------------------
# Turns the Confluent Platform in PROJECT_CONFLUENT_SERVER into Confluent
# Private Cloud, from the CPC settings in confluent_vars.sh:
#
#   [1/5] check the settings (cpc_check_config)
#   [2/5] save CONFLUENT_PRIVATE_CLOUD_ENABLED=true to confluent_vars.sh
#   [3/5] re-run ../1.1_confluent_install.sh: CPC license, Intelligent
#         Replication, Multi-Tenancy (operator mode) reach the brokers, which
#         ROLL one at a time (topic data is kept). Skipped when the platform
#         already carries the CPC settings, with --skip-platform, and with
#         --from-platform-chain (the platform installer has just run)
#   [4/5] Private Cloud Gateway (CONFLUENT_CPC_GATEWAY_ENABLED=true): license
#         secret, render, apply, wait (utility x.1_cpc_gateway.sh does the same)
#   [5/5] seed tenants from CONFLUENT_CPC_TENANTS (operator mode + Multi-Tenancy)
#
# Same in both deploy modes; Multi-Tenancy is operator mode only.
#
# Usage:
#   ./1.1_cpc_promote.sh [--dry-run] [--yes] [--skip-platform] [--from-platform-chain]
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
        -h|--help)             cpcl_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done
export DRY_RUN

cpcl_require_helpers
cpcl_defaults
if ! cpc_configured; then
    echo "[ERROR] The Confluent Private Cloud settings are missing from confluent_vars.sh." >&2
    echo "[ERROR] Add them with 0_cpc_prepare_template_config.sh or the confluent_platform_vars_generation.py notebook." >&2
    exit 1
fi
eval "${OC_LOGIN:-true}"

NS="${PROJECT_CONFLUENT_SERVER:-}"
MODE="$(cpcl_mode)"
[[ -n "${NS}" ]] || { echo "[ERROR] PROJECT_CONFLUENT_SERVER is not set." >&2; exit 1; }
oc get namespace "${NS}" >/dev/null 2>&1 || { echo "[ERROR] Project '${NS}' does not exist - install the platform first." >&2; exit 1; }

# The promote acts on the enabled state from here on (cpc_*_enabled all need it).
export CONFLUENT_PRIVATE_CLOUD_ENABLED=true

_ir="off" _mt="off" _gw="off"
cpc_ir_enabled && _ir="on"
cpc_mt_enabled && _mt="on"
cpc_gateway_enabled && _gw="on (${CONFLUENT_CPC_GATEWAY_EXPOSE}, ${CONFLUENT_CPC_GATEWAY_REPLICAS} replicas)"
_lic="CONFLUENT_CPC_LICENSE_KEY"
[[ -z "${CONFLUENT_CPC_LICENSE_KEY:-}" ]] && _lic="CONFLUENT_LICENSE_KEY (fallback - no CPC key set)"
[[ -z "$(cpc_license_key 2>/dev/null || true)" ]] && _lic="none (stored license / trial)"

echo "=============================================================================="
echo " Confluent Private Cloud promote - project '${NS}' (${MODE} mode)"
echo "=============================================================================="
printf '  %-26s %s\n' \
    "license" "${_lic}" \
    "Intelligent Replication" "${_ir}" \
    "Multi-Tenancy" "${_mt}" \
    "gateway" "${_gw}" \
    "seed tenants" "${CONFLUENT_CPC_TENANTS:-none}"
echo ""

# ------------------------------------------------------------------------------
echo "[1/5] Check the settings"
if ! cpc_check_config; then
    echo "[ERROR] Fix the CPC settings above in confluent_vars.sh (or 0_cpc_prepare_template_config.sh) and re-run." >&2
    exit 1
fi
if [[ "${MODE}" == scripts ]] && cpc_flag CONFLUENT_CPC_MULTI_TENANCY false; then
    echo "[BLOCKED] CONFLUENT_CPC_MULTI_TENANCY=true needs operator mode (CFK 3.4) - set it to false, or move the platform to operator mode." >&2
    exit 2
fi
if [[ -z "$(cpc_license_key 2>/dev/null || true)" ]]; then
    echo "[WARN] No license key: the brokers keep the stored license or run the trial; the CPC features need a CPC entitlement." >&2
elif [[ -z "${CONFLUENT_CPC_LICENSE_KEY:-}" ]]; then
    echo "[WARN] No CONFLUENT_CPC_LICENSE_KEY - CONFLUENT_LICENSE_KEY is used; the CPC features stay off unless it is CPC-entitled." >&2
fi

# ------------------------------------------------------------------------------
# Is the platform already carrying exactly these settings? Compared silently
# (the license is compared, never printed). Unsure = needs the re-run.
# ------------------------------------------------------------------------------
_platform_in_sync() {
    local key; key="$(cpc_license_key 2>/dev/null || true)"
    if [[ "${MODE}" == scripts ]]; then
        local env_json want
        env_json="$(oc get statefulset broker -n "${NS}" -o jsonpath='{.spec.template.spec.containers[0].env}' 2>/dev/null)" || return 1
        [[ -n "${env_json}" ]] || return 1
        want="$(cpc_scripts_broker_env 2>/dev/null || true)"
        # The StatefulSet env (it holds the license) goes over stdin, never into argv.
        print -r -- "${env_json}" | CPC_WANT_ENV="${want}" CPC_KEY="${key}" cpcl_python -c '
import json, os, re, sys
env = {e.get("name"): e.get("value") for e in json.load(sys.stdin) if isinstance(e, dict)}
want = dict(re.findall(r"-\s*name:\s*(\S+)\s*\n\s*value:\s*[\x27\"]?([^\x27\"\n]*)", os.environ["CPC_WANT_ENV"]))
ir_now = {k: v for k, v in env.items() if k.startswith("KAFKA_CONFLUENT_INTELLIGENT_REPLICATION")}
if ir_now != want:
    sys.exit(1)
key = os.environ["CPC_KEY"]
if key and env.get("KAFKA_CONFLUENT_LICENSE") != key:
    sys.exit(1)
'
        return $?
    fi
    local over mt want_mt=false lic
    over="$(oc get "${CPCL_KAFKA_RES}" kafka -n "${NS}" -o jsonpath='{.spec.configOverrides.server}' 2>/dev/null)" || return 1
    mt="$(oc get "${CPCL_KAFKA_RES}" kafka -n "${NS}" -o jsonpath='{.spec.multiTenant.enabled}' 2>/dev/null)" || return 1
    cpc_mt_enabled && want_mt=true
    [[ "${mt:-false}" == "${want_mt}" ]] || return 1
    local line
    for line in ${(f)"$(cpc_ir_overrides 2>/dev/null || true)"}; do
        [[ -n "${line}" ]] || continue
        [[ "${over}" == *"${line}"* ]] || return 1
    done
    cpc_ir_enabled || [[ "${over}" != *"intelligent.replication.enable=true"* ]] || return 1
    if [[ -n "${key}" ]]; then
        lic="$(oc get secret "${CFO_LICENSE_SECRET:-confluent-license}" -n "${NS}" -o jsonpath='{.data.license\.txt}' 2>/dev/null | base64 --decode 2>/dev/null)" || return 1
        [[ "${lic}" == "${key}" ]] || return 1
    fi
    return 0
}

_run_platform=true _why=""
if ${FROM_CHAIN}; then
    _run_platform=false _why="--from-platform-chain: the platform installer has just applied these settings"
elif ${SKIP_PLATFORM}; then
    _run_platform=false _why="--skip-platform"
elif _platform_in_sync; then
    _run_platform=false _why="the platform already carries the CPC license and settings"
fi

if ! ${DRY_RUN} && ! ${ASSUME_YES} && ${_run_platform} && [[ -t 0 ]]; then
    echo "This re-runs the platform installer: every broker restarts, one at a time (topic data is kept)."
    cf_continue_or_abort
fi

# ------------------------------------------------------------------------------
echo "[2/5] Save CONFLUENT_PRIVATE_CLOUD_ENABLED=true"
cpcl_persist CONFLUENT_PRIVATE_CLOUD_ENABLED true

# ------------------------------------------------------------------------------
echo "[3/5] Platform (license, Intelligent Replication, Multi-Tenancy)"
if ${_run_platform}; then
    echo "[INFO] Re-running ../1.1_confluent_install.sh (${MODE} mode)."
    cpcl_rerun_platform || { echo "[ERROR] The platform installer failed - CPC is saved as enabled; fix the cause and re-run this script." >&2; exit 1; }
else
    echo "[INFO] Skipped: ${_why}."
fi

# ------------------------------------------------------------------------------
echo "[4/5] Private Cloud Gateway"
if cpc_gateway_enabled; then
    cpcl_gateway_apply "${NS}" || { echo "[ERROR] The gateway did not become ready - see above; retry with utility_scripts_confluent_private_cloud/x.1_cpc_gateway.sh --apply." >&2; exit 1; }
elif cpcl_gateway_present "${NS}"; then
    echo "[INFO] CONFLUENT_CPC_GATEWAY_ENABLED=false but a gateway is deployed - left alone."
    echo "[INFO] Remove it with utility_scripts_confluent_private_cloud/x.1_cpc_gateway.sh --delete."
else
    echo "[INFO] Not enabled (CONFLUENT_CPC_GATEWAY_ENABLED=false)."
fi

# ------------------------------------------------------------------------------
echo "[5/5] Tenants"
if [[ -z "${CONFLUENT_CPC_TENANTS:-}" ]]; then
    echo "[INFO] No seed tenants (CONFLUENT_CPC_TENANTS empty)."
elif ! cpc_mt_enabled; then
    echo "[WARN] CONFLUENT_CPC_TENANTS is set but Multi-Tenancy is off (or scripts mode) - no tenants created." >&2
else
    cpcl_tenants_apply "${NS}" || { echo "[ERROR] Creating the tenants failed - retry with utility_scripts_confluent_private_cloud/x.2_cpc_tenant.sh." >&2; exit 1; }
    ${DRY_RUN} || cpcl_lkc_list "${NS}"
fi

echo ""
if ${DRY_RUN}; then
    echo "[INFO] --dry-run: nothing was changed."
else
    echo "[INFO] Confluent Private Cloud promote complete. Check it with 1.2_cpc_status.sh."
fi
