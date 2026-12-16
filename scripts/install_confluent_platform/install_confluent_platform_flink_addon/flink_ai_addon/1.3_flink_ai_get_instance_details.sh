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
[[ -f "${_CP4D_REPO_ROOT}/src/helpers/confluent_flink_ai_helpers.sh" ]] && source "${_CP4D_REPO_ROOT}/src/helpers/confluent_flink_ai_helpers.sh"
source "${SCRIPT_DIR}/flink_ai_scripts_lib.sh"

# ==============================================================================
# Flink AI add-on - instance details
# ------------------------------------------------------------------------------
# Adds a Flink AI section to configs/confluent_platform_config/
# confluent_flink_instance_details.sh (the file ../1.3_flink_get_instance_details.sh
# writes): model server endpoints, the AI pool, the functions and their artifact,
# the bucket and the LLM models. No secrets. Only *_DEPLOYED names, never a
# config var name (the file is sourced after confluent_vars.sh). The section sits
# between
#   # >>> confluent flink ai details (1.3_flink_ai_get_instance_details.sh) >>>
#   # <<< confluent flink ai details (1.3_flink_ai_get_instance_details.sh) <<<
# so a re-run replaces it; the Flink 1.3 rewrites the whole file, so run this
# one after it (the full installers do).
#
# Usage:
#   ./1.3_flink_ai_get_instance_details.sh
# ==============================================================================

while (( $# > 0 )); do
    case "$1" in
        -h|--help) fai_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done

fai_require_helpers
flink_ai_configured || { echo "[ERROR] Flink AI is not configured (no Flink AI block in confluent_vars.sh)." >&2; exit 1; }
fai_defaults
eval "${OC_LOGIN:-true}"

NS="${PROJECT_CONFLUENT_FLINK:-}"
oc get namespace "${NS}" >/dev/null 2>&1 || { echo "[ERROR] Project '${NS}' does not exist." >&2; exit 1; }

REPO_ROOT="$(cd "${SCRIPT_DIR}" && while [[ ! -f pyproject.toml ]]; do cd ..; done && pwd)"
DETAILS="${CONFIGS_ROOT:-${REPO_ROOT}/configs}/confluent_platform_config/confluent_flink_instance_details.sh"
BEGIN_MARKER="# >>> confluent flink ai details (1.3_flink_ai_get_instance_details.sh) >>>"
END_MARKER="# <<< confluent flink ai details (1.3_flink_ai_get_instance_details.sh) <<<"

echo "[1/3] Collecting the Flink AI endpoints from '${NS}'..."
_enabled=false
flink_ai_enabled && _enabled=true
_endpoints=()
for _m in ${(f)"$(flink_ai_model_names)"}; do
    _r="$(fai_model_ready "${NS}" "${_m}")"
    [[ -n "${_r}" ]] && _endpoints+=("${_m}=http://flink-ai-model-${_m}.${NS}.svc.cluster.local:8080/v1/forecast")
done
_pool="" _functions="" _artifact="" _llm=""
if ${_enabled} && command -v confluent &>/dev/null && fai_cmf &>/dev/null; then
    [[ "$(fai_pool_phase)" == RUNNING ]] && _pool="${FLINK_AI_COMPUTE_POOL}"
    for _fn in AI_FORECAST AI_DETECT_ANOMALIES; do
        [[ "$(fai_stmt_phase "$(fai_stmt_name "fn-${_fn}")")" == COMPLETED ]] && _functions="${_functions:+${_functions},}${_fn}"
    done
    [[ "$(fai_artifact_status)" == 200\ * ]] && _artifact="cmf://${FLINK_ENVIRONMENT}/${FLINK_AI_ARTIFACT_NAME}"
    if [[ -n "${FLINK_AI_LLM_MODEL_NAME}" && "$(fai_stmt_phase "$(fai_stmt_name "llm-${FLINK_AI_LLM_MODEL_NAME}")")" == COMPLETED ]]; then
        _llm="${FLINK_AI_LLM_MODEL_NAME}"
    fi
else
    echo "[WARN] CMF not reachable (or Flink AI not enabled) - pool, functions and models stay empty." >&2
fi
_ep_str="${(j:,:)_endpoints}"
_allowed=""
flink_ai_llm_enabled && _allowed="${FLINK_AI_LLM_ALLOWED_ENDPOINTS}"

echo "[2/3] Building the section..."
_section="$(cat <<EOF
${BEGIN_MARKER}
# Written by $(basename $0) on $(date -u +"%Y-%m-%dT%H:%M:%SZ") - no secrets.
# Regenerate with: scripts/install_confluent_platform/install_confluent_platform_flink_addon/flink_ai_addon/$(basename $0)
export FLINK_AI_ENABLED_DEPLOYED="${_enabled}"
# Model servers (model=URL, comma separated); the environment passes them to statements on Flink 2.x pools.
export FLINK_AI_MODEL_ENDPOINTS_DEPLOYED="${_ep_str}"
# Flink 2.3 pool for AI statements (empty = not RUNNING).
export FLINK_AI_COMPUTE_POOL_DEPLOYED="${_pool}"
# Registered in _env_${FLINK_ENVIRONMENT}.default; the jar is this CMF artifact.
export FLINK_AI_FUNCTIONS_DEPLOYED="${_functions}"
export FLINK_AI_ARTIFACT_URI_DEPLOYED="${_artifact}"
export FLINK_AI_ARTIFACTS_BUCKET_DEPLOYED="${FLINK_AI_ARTIFACTS_S3_BUCKET:-}"
export FLINK_AI_ARTIFACTS_ENDPOINT_DEPLOYED="${FLINK_AI_ARTIFACTS_S3_ENDPOINT:-}"
# LLM inference: the seed model (CREATE MODEL) and the endpoints CMF allows.
export FLINK_AI_LLM_MODELS_DEPLOYED="${_llm}"
export FLINK_AI_LLM_ALLOWED_ENDPOINTS_DEPLOYED="${_allowed}"
${END_MARKER}
EOF
)"

echo "[3/3] Writing ${DETAILS##*/}..."
mkdir -p "${DETAILS:h}"
if [[ ! -f "${DETAILS}" ]]; then
    echo "[WARN] ${DETAILS##*/} does not exist yet - creating it with the Flink AI section only; run ../1.3_flink_get_instance_details.sh for the Flink part." >&2
    ( umask 077; : > "${DETAILS}" ) && chmod 600 "${DETAILS}"
fi
_tmp="$(mktemp "${TMPDIR:-/tmp}/flink-ai-details.XXXXXX")"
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
    "FLINK_AI_ENABLED_DEPLOYED" "${_enabled}" \
    "FLINK_AI_MODEL_ENDPOINTS_DEPLOYED" "${_ep_str:--}" \
    "FLINK_AI_COMPUTE_POOL_DEPLOYED" "${_pool:--}" \
    "FLINK_AI_FUNCTIONS_DEPLOYED" "${_functions:--}" \
    "FLINK_AI_LLM_MODELS_DEPLOYED" "${_llm:--}"
echo ""
echo "[INFO] Flink AI section written to ${DETAILS}"
