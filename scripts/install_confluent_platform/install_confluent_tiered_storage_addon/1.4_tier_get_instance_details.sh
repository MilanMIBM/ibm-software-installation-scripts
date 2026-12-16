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
# Confluent Tiered Storage - instance details
# ------------------------------------------------------------------------------
# Adds a Tiered Storage section to configs/confluent_platform_config/confluent_instance_details.sh
# (the file ../1.3_confluent_get_instance_details.sh writes): bucket, endpoint,
# region, prefix, the broker defaults and the Secret NAME. No keys. The section
# sits between
#   # >>> confluent tiered storage details (1.4_tier_get_instance_details.sh) >>>
#   # <<< confluent tiered storage details (1.4_tier_get_instance_details.sh) <<<
# so a re-run replaces it; the platform's 1.3 rewrites the whole file, so run
# this one after it (the full installers do).
#
# Usage:
#   ./1.4_tier_get_instance_details.sh
#
# Options:
#   -h, --help   this text
# ==============================================================================

while (( $# > 0 )); do
    case "$1" in
        -h|--help) tierl_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done

tierl_require_helpers
tierl_require_configured
tierl_defaults
eval "${OC_LOGIN:-true}"

NS="${PROJECT_CONFLUENT_SERVER:-}"
oc get namespace "${NS}" >/dev/null 2>&1 || { echo "[ERROR] Project '${NS}' does not exist." >&2; exit 1; }

REPO_ROOT="$(cd "${SCRIPT_DIR}" && while [[ ! -f pyproject.toml ]]; do cd ..; done && pwd)"
DETAILS="${CONFIGS_ROOT:-${REPO_ROOT}/configs}/confluent_platform_config/confluent_instance_details.sh"
BEGIN_MARKER="# >>> confluent tiered storage details (1.4_tier_get_instance_details.sh) >>>"
END_MARKER="# <<< confluent tiered storage details (1.4_tier_get_instance_details.sh) <<<"

echo "[1/3] Collecting the tiered storage state from '${NS}'..."
_enabled=false
tier_enabled && _enabled=true
_phase="-" _obc_name=""
if [[ "${CONFLUENT_TIER_BUCKET_SOURCE}" == obc ]]; then
    _phase="$(obc_phase "${NS}" "${CONFLUENT_TIER_OBC_NAME}")"
    _obc_name="${CONFLUENT_TIER_OBC_NAME}"
fi
_secret=false
tier_secret_present "${NS}" && _secret=true

echo "[2/3] Building the section..."
_section="$(cat <<EOF
${BEGIN_MARKER}
# Written by $(basename $0) on $(date -u +"%Y-%m-%dT%H:%M:%SZ") - no keys.
# Regenerate with: scripts/install_confluent_platform/install_confluent_tiered_storage_addon/$(basename $0)
export CONFLUENT_TIER_ENABLED_DEPLOYED="${_enabled}"
export CONFLUENT_TIER_BUCKET_SOURCE_DEPLOYED="${CONFLUENT_TIER_BUCKET_SOURCE}"
# obc: the ObjectBucketClaim (phase ${_phase:-none}) in ${NS}.
export CONFLUENT_TIER_OBC_NAME_DEPLOYED="${_obc_name}"
export CONFLUENT_TIER_S3_BUCKET_DEPLOYED="${CONFLUENT_TIER_S3_BUCKET}"
export CONFLUENT_TIER_S3_ENDPOINT_DEPLOYED="${CONFLUENT_TIER_S3_ENDPOINT}"
export CONFLUENT_TIER_S3_REGION_DEPLOYED="${CONFLUENT_TIER_S3_REGION}"
export CONFLUENT_TIER_S3_PREFIX_DEPLOYED="${CONFLUENT_TIER_S3_PREFIX}"
# Secret with s3-credentials.properties (the keys are never written here).
export CONFLUENT_TIER_CREDENTIALS_SECRET_DEPLOYED="$(tier_secret_name)"
export CONFLUENT_TIER_CREDENTIALS_SECRET_PRESENT="${_secret}"
# Broker defaults: new topics tier (confluent.tier.enable), local hotset ms.
export CONFLUENT_TIER_ENABLE_DEFAULT_DEPLOYED="${CONFLUENT_TIER_ENABLE_DEFAULT}"
export CONFLUENT_TIER_HOTSET_MS_DEPLOYED="${CONFLUENT_TIER_HOTSET_MS}"
${END_MARKER}
EOF
)"

echo "[3/3] Writing ${DETAILS##*/}..."
mkdir -p "${DETAILS:h}"
if [[ ! -f "${DETAILS}" ]]; then
    echo "[WARN] ${DETAILS##*/} does not exist yet - creating it with the tiered storage section only; run ../1.3_confluent_get_instance_details.sh for the platform part." >&2
    ( umask 077; : > "${DETAILS}" ) && chmod 600 "${DETAILS}"
fi
# Written in place: the file keeps its mode (it holds the platform's passwords).
_tmp="$(mktemp "${TMPDIR:-/tmp}/tier-details.XXXXXX")"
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
    "CONFLUENT_TIER_ENABLED_DEPLOYED" "${_enabled}" \
    "CONFLUENT_TIER_S3_BUCKET_DEPLOYED" "${CONFLUENT_TIER_S3_BUCKET:--}" \
    "CONFLUENT_TIER_S3_ENDPOINT_DEPLOYED" "${CONFLUENT_TIER_S3_ENDPOINT:--}" \
    "CONFLUENT_TIER_CREDENTIALS_SECRET_DEPLOYED" "$(tier_secret_name) (present: ${_secret})"
echo ""
echo "[INFO] Tiered storage section written to ${DETAILS}"
