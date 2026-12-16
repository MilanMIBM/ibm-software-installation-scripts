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
[[ -f "${_CP4D_REPO_ROOT}/src/helpers/confluent_gateway_helpers.sh" ]] && source "${_CP4D_REPO_ROOT}/src/helpers/confluent_gateway_helpers.sh"
source "${SCRIPT_DIR}/../promote_instance_to_confluent_private_cloud/cpc_scripts_lib.sh"

# ==============================================================================
# Confluent Gateway (plain Confluent Platform) - instance details
# ------------------------------------------------------------------------------
# Adds a gateway section to configs/confluent_platform_config/confluent_instance_details.sh
# (the file ../1.3_confluent_get_instance_details.sh writes): whether the gateway
# runs, its bootstrap (in-cluster and external), admin port and license mode
# (trial / licensed). No secrets. The section sits between
#   # >>> confluent gateway details (1.3_gateway_get_instance_details.sh) >>>
#   # <<< confluent gateway details (1.3_gateway_get_instance_details.sh) <<<
# so a re-run replaces it; the platform's 1.3 rewrites the whole file, so run
# this one after it (the full installers do).
#
# Usage:
#   ./1.3_gateway_get_instance_details.sh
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
gw_configured || { echo "[ERROR] The Confluent Gateway is not configured (no CONFLUENT_GATEWAY_* in confluent_vars.sh)." >&2; exit 1; }
gw_defaults cp
eval "${OC_LOGIN:-true}"

NS="${PROJECT_CONFLUENT_SERVER:-}"
oc get namespace "${NS}" >/dev/null 2>&1 || { echo "[ERROR] Project '${NS}' does not exist." >&2; exit 1; }

REPO_ROOT="$(cd "${SCRIPT_DIR}" && while [[ ! -f pyproject.toml ]]; do cd ..; done && pwd)"
DETAILS="${CONFIGS_ROOT:-${REPO_ROOT}/configs}/confluent_platform_config/confluent_instance_details.sh"
BEGIN_MARKER="# >>> confluent gateway details (1.3_gateway_get_instance_details.sh) >>>"
END_MARKER="# <<< confluent gateway details (1.3_gateway_get_instance_details.sh) <<<"

echo "[1/3] Collecting the gateway endpoints from '${NS}'..."
_deployed=false _int="" _ext="" _mode=""
if gw_present cp "${NS}"; then
    _deployed=true
    read -r _int _ext <<< "$(gw_endpoints cp "${NS}")"
    [[ "${_int}" == "-" ]] && _int=""
    [[ "${_ext}" == "-" ]] && _ext=""
    _mode="$(gw_license_mode cp "${NS}")"
fi

echo "[2/3] Building the section..."
_section="$(cat <<EOF
${BEGIN_MARKER}
# Written by $(basename $0) on $(date -u +"%Y-%m-%dT%H:%M:%SZ") - no secrets.
# Regenerate with: scripts/install_confluent_platform/install_confluent_gateway_addon/$(basename $0)
export CONFLUENT_GATEWAY_DEPLOYED="${_deployed}"
export CONFLUENT_GATEWAY_NAME_DEPLOYED="$(gw_var cp NAME)"
# trial (at most 4 routes) | licensed | unknown - read from the gateway log.
export CONFLUENT_GATEWAY_LICENSE_MODE_DEPLOYED="${_mode}"
# Gateway bootstrap (host:port). Clients connect here instead of the brokers;
# empty = no gateway / not exposed outside the cluster.
export CONFLUENT_GATEWAY_BOOTSTRAP_INTERNAL="${_int}"
export CONFLUENT_GATEWAY_BOOTSTRAP_EXTERNAL="${_ext}"
# Admin endpoint inside the cluster (/livez, /metrics).
export CONFLUENT_GATEWAY_ADMIN_INTERNAL="$( [[ "${_deployed}" == true ]] && print -r -- "$(gw_var cp NAME).${NS}.svc.cluster.local:$(gw_var cp ADMIN_PORT)")"
${END_MARKER}
EOF
)"

echo "[3/3] Writing ${DETAILS##*/}..."
mkdir -p "${DETAILS:h}"
if [[ ! -f "${DETAILS}" ]]; then
    echo "[WARN] ${DETAILS##*/} does not exist yet - creating it with the gateway section only; run ../1.3_confluent_get_instance_details.sh for the platform part." >&2
    ( umask 077; : > "${DETAILS}" ) && chmod 600 "${DETAILS}"
fi
# Written in place: the file keeps its mode (it holds the platform's passwords).
_tmp="$(mktemp "${TMPDIR:-/tmp}/gw-details.XXXXXX")"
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
printf '  %-40s %s\n' \
    "CONFLUENT_GATEWAY_DEPLOYED" "${_deployed}" \
    "CONFLUENT_GATEWAY_LICENSE_MODE_DEPLOYED" "${_mode:--}" \
    "CONFLUENT_GATEWAY_BOOTSTRAP_INTERNAL" "${_int:--}" \
    "CONFLUENT_GATEWAY_BOOTSTRAP_EXTERNAL" "${_ext:--}"
echo ""
echo "[INFO] Gateway section written to ${DETAILS}"
