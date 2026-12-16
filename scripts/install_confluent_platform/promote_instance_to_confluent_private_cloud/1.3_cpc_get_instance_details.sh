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
# Confluent Private Cloud (CPC) - instance details
# ------------------------------------------------------------------------------
# Adds a CPC section to configs/confluent_platform_config/confluent_instance_details.sh
# (the file ../1.3_confluent_get_instance_details.sh writes): the features the
# config turns on, the gateway bootstrap (in-cluster and external) and each
# tenant's bootstrap endpoint. No secrets. The section sits between
#   # >>> confluent private cloud details (1.3_cpc_get_instance_details.sh) >>>
#   # <<< confluent private cloud details (1.3_cpc_get_instance_details.sh) <<<
# so a re-run replaces it; the platform's 1.3 rewrites the whole file, so run
# this one after it (the full installers do).
#
# Usage:
#   ./1.3_cpc_get_instance_details.sh
#
# Options:
#   -h, --help   this text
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
cpc_configured || { echo "[ERROR] Confluent Private Cloud is not configured (no CPC block in confluent_vars.sh)." >&2; exit 1; }
oc get namespace "${NS}" >/dev/null 2>&1 || { echo "[ERROR] Project '${NS}' does not exist." >&2; exit 1; }

REPO_ROOT="$(cd "${SCRIPT_DIR}" && while [[ ! -f pyproject.toml ]]; do cd ..; done && pwd)"
DETAILS="${CONFIGS_ROOT:-${REPO_ROOT}/configs}/confluent_platform_config/confluent_instance_details.sh"
BEGIN_MARKER="# >>> confluent private cloud details (1.3_cpc_get_instance_details.sh) >>>"
END_MARKER="# <<< confluent private cloud details (1.3_cpc_get_instance_details.sh) <<<"

echo "[1/3] Collecting the CPC endpoints from '${NS}'..."
_b() { "$@" && print -r -- true || print -r -- false; }
_enabled="$(_b cpc_enabled)"
_ir="$(_b cpc_ir_enabled)"
_mt="$(_b cpc_mt_enabled)"
_gw="$(_b cpc_gateway_enabled)"
_gw_int="" _gw_ext=""
if cpcl_gateway_present "${NS}"; then
    read -r _gw_int _gw_ext <<< "$(cpcl_gateway_endpoints "${NS}")"
    [[ "${_gw_int}" == "-" ]] && _gw_int=""
    [[ "${_gw_ext}" == "-" ]] && _gw_ext=""
fi
_tenants=""
if [[ "${_mt}" == true ]]; then
    _tenants="$(cpcl_lkc_endpoints "${NS}" | paste -sd, - || true)"
fi
_lic_kind="CONFLUENT_CPC_LICENSE_KEY"
[[ -z "${CONFLUENT_CPC_LICENSE_KEY:-}" ]] && _lic_kind="CONFLUENT_LICENSE_KEY (fallback)"
[[ -z "${CONFLUENT_CPC_LICENSE_KEY:-}${CONFLUENT_LICENSE_KEY:-}" ]] && _lic_kind="none (stored license / trial)"
[[ "${_enabled}" == true ]] || _lic_kind="platform license (CPC not promoted)"

echo "[2/3] Building the section..."
_section="$(cat <<EOF
${BEGIN_MARKER}
# Written by $(basename $0) on $(date -u +"%Y-%m-%dT%H:%M:%SZ") - no secrets.
# Regenerate with: scripts/install_confluent_platform/promote_instance_to_confluent_private_cloud/$(basename $0)
export CONFLUENT_CPC_ENABLED_DEPLOYED="${_enabled}"
# Which key the brokers get (the value is never written here).
export CONFLUENT_CPC_LICENSE_SOURCE_DEPLOYED="${_lic_kind}"
export CONFLUENT_CPC_INTELLIGENT_REPLICATION_DEPLOYED="${_ir}"
export CONFLUENT_CPC_MULTI_TENANCY_DEPLOYED="${_mt}"
export CONFLUENT_CPC_GATEWAY_DEPLOYED="${_gw}"
# Gateway bootstrap (host:port). Clients connect here instead of the brokers;
# empty = no gateway / not exposed outside the cluster.
export CONFLUENT_CPC_GATEWAY_BOOTSTRAP_INTERNAL="${_gw_int}"
export CONFLUENT_CPC_GATEWAY_BOOTSTRAP_EXTERNAL="${_gw_ext}"
# Tenants (LogicalKafkaCluster): name=bootstrap endpoint, comma separated.
export CONFLUENT_CPC_TENANT_ENDPOINTS="${_tenants}"
${END_MARKER}
EOF
)"

echo "[3/3] Writing ${DETAILS##*/}..."
mkdir -p "${DETAILS:h}"
if [[ ! -f "${DETAILS}" ]]; then
    echo "[WARN] ${DETAILS##*/} does not exist yet - creating it with the CPC section only; run ../1.3_confluent_get_instance_details.sh for the platform part." >&2
    ( umask 077; : > "${DETAILS}" ) && chmod 600 "${DETAILS}"
fi
# Written in place: the file keeps its mode (it holds the platform's passwords).
_tmp="$(mktemp "${TMPDIR:-/tmp}/cpc-details.XXXXXX")"
print -r -- "${_section}" > "${_tmp}"
python3 - "${DETAILS}" "${_tmp}" "${BEGIN_MARKER}" "${END_MARKER}" <<'PY'
import re, sys
path, block_path, begin, end = sys.argv[1:5]
text = open(path).read()
block = open(block_path).read().rstrip("\n")
pattern = re.compile(r"\n*^" + re.escape(begin) + r"$.*?^" + re.escape(end) + r"$\n?", re.DOTALL | re.M)
text = pattern.sub("", text).rstrip("\n")
text = (text + "\n\n" if text else "") + block + "\n"
with open(path, "w") as fh:
    fh.write(text)
PY
rm -f "${_tmp}"

echo ""
printf '  %-44s %s\n' \
    "CONFLUENT_CPC_ENABLED_DEPLOYED" "${_enabled}" \
    "CONFLUENT_CPC_INTELLIGENT_REPLICATION_DEPLOYED" "${_ir}" \
    "CONFLUENT_CPC_MULTI_TENANCY_DEPLOYED" "${_mt}" \
    "CONFLUENT_CPC_GATEWAY_BOOTSTRAP_INTERNAL" "${_gw_int:--}" \
    "CONFLUENT_CPC_GATEWAY_BOOTSTRAP_EXTERNAL" "${_gw_ext:--}" \
    "CONFLUENT_CPC_TENANT_ENDPOINTS" "${_tenants:--}"
echo ""
echo "[INFO] CPC section written to ${DETAILS}"
