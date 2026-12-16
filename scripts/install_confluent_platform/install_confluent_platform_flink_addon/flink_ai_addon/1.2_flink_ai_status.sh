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
# Flink AI add-on - status (read-only)
# ------------------------------------------------------------------------------
# Reports what is active against what the settings ask for:
#   [1/7] CMF values: environment catalog, artifacts, compile workers, allow list
#         (helm get values of the CMF release)
#   [2/7] model servers: ready replicas (readiness = GET /readyz) per model
#   [3/7] the AI compute pool phase
#   [4/7] the UDF artifact (CMF REST: version checksum, phase)
#   [5/7] the functions (their CREATE FUNCTION statements COMPLETED)
#   [6/7] the environment's statement defaults carry every model URL
#   [7/7] the LLM seed model (its CREATE MODEL statement COMPLETED)
# Nothing requested by the settings may be missing: exit 1 otherwise.
#
# Usage:
#   ./1.2_flink_ai_status.sh
#
# Exit status: 0 everything requested is there, 1 something is missing.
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
_missing=0
_miss() { echo "[ERROR] $*" >&2; _missing=1; }

echo "=============================================================================="
echo " Flink AI status - project '${NS:-?}', environment '${FLINK_ENVIRONMENT}' (FLINK_AI_ENABLED=${FLINK_AI_ENABLED})"
echo "=============================================================================="
if ! flink_ai_enabled; then
    echo "[INFO] Flink AI is configured but not enabled - nothing is expected to run."
    exit 0
fi

echo "[1/7] CMF values"
_vals="$(helm get values "${FLINK_CMF_RELEASE_NAME}" -n "${NS}" -o json 2>/dev/null || true)"
_cat="$(print -r -- "${_vals}" | fai_json 'd.get("cmf",{}).get("sql",{}).get("environmentCatalog",{}).get("enabled")')"
_art="$(print -r -- "${_vals}" | fai_json 'd.get("cmf",{}).get("artifacts",{}).get("enabled")')"
_wrk="$(print -r -- "${_vals}" | fai_json 'd.get("cmf",{}).get("statementService",{}).get("workers",{}).get("count")')"
_ae="$(print -r -- "${_vals}" | fai_json '",".join(d.get("cmf",{}).get("sql",{}).get("models",{}).get("allowedEndpoints",[]))')"
[[ "${_cat}" == True ]] && echo "[OK] environment catalog on" || _miss "cmf.sql.environmentCatalog.enabled is not true - run 1.1_flink_ai_enable.sh"
[[ "${_art}" == True ]] && echo "[OK] artifacts on (s3a://${FLINK_AI_ARTIFACTS_S3_BUCKET:-?}/cmf)" || _miss "cmf.artifacts.enabled is not true - run 1.1_flink_ai_enable.sh"
[[ "${_wrk}" == <1-> ]] && echo "[OK] compile workers: ${_wrk}" || _miss "no compile workers (cmf.statementService.workers.count)"
if flink_ai_llm_enabled; then
    [[ -n "${_ae}" ]] && echo "[OK] allowed model endpoints: ${_ae}" || _miss "LLM on but cmf.sql.models.allowedEndpoints is empty"
fi

echo "[2/7] Model servers"
_models=(${(f)"$(flink_ai_model_names)"})
_i=0
for _m in "${_models[@]}"; do
    (( _i += 1 ))
    _r="$(fai_model_ready "${NS}" "${_m}")"
    if [[ "${_r%%/*}" == <1-> ]]; then
        echo "  [${_i}/${#_models}] [OK] flink-ai-model-${_m} ${_r} ready (/readyz)"
    else
        _miss "  [${_i}/${#_models}] flink-ai-model-${_m}: ${_r:-not deployed} ready"
    fi
done
if fai_true "${FLINK_AI_NETWORK_POLICY}"; then
    oc get networkpolicy "${FLINK_AI_NETWORK_POLICY_NAME}" -n "${NS}" &>/dev/null \
        && echo "  [OK] NetworkPolicy ${FLINK_AI_NETWORK_POLICY_NAME}" || _miss "  NetworkPolicy ${FLINK_AI_NETWORK_POLICY_NAME} missing"
fi

if ! fai_cmf 2>/dev/null; then
    _miss "CMF is not reachable - steps 3-7 cannot be checked."
    exit 1
fi

echo "[3/7] AI compute pool ${FLINK_AI_COMPUTE_POOL}"
_ph="$(fai_pool_phase)"
[[ "${_ph}" == RUNNING ]] && echo "[OK] RUNNING" || _miss "pool ${FLINK_AI_COMPUTE_POOL} is ${_ph:-absent}"

_functions=false
fai_true "${FLINK_AI_FUNCTIONS}" && _functions=true
echo "[4/7] UDF artifact ${FLINK_AI_ARTIFACT_NAME}"
if ${_functions}; then
    _st="$(fai_artifact_status)"
    _code="${_st%% *}" _sum="${${_st#* }%% *}" _aph="${_st##* }"
    if [[ "${_code}" == 200 ]]; then
        echo "[OK] ${_aph} (${_sum})"
        [[ "${_aph}" == (READY|-) ]] || _miss "artifact phase ${_aph}"
    else
        _miss "artifact ${FLINK_AI_ARTIFACT_NAME}: HTTP ${_code}"
    fi
else
    echo "[INFO] Functions off."
fi

echo "[5/7] Functions"
if ${_functions}; then
    for _fn in AI_FORECAST AI_DETECT_ANOMALIES; do
        _p="$(fai_stmt_phase "$(fai_stmt_name "fn-${_fn}")")"
        [[ "${_p}" == COMPLETED ]] && echo "  [OK] ${_fn}" || _miss "  ${_fn}: CREATE FUNCTION statement ${_p:-absent}"
    done
else
    echo "[INFO] Functions off."
fi

echo "[6/7] Statement defaults"
_env="$(confluent flink environment describe "${FLINK_ENVIRONMENT}" --url "${CMF_URL}" -o json 2>/dev/null || true)"
for _m in "${_models[@]}"; do
    _u="$(print -r -- "${_env}" | fai_json "((d.get('statementDefaults') or {}).get('detached') or {}).get('flinkConfiguration',{}).get('ai.models.${_m}.endpoint','')")"
    [[ -n "${_u}" ]] && echo "  [OK] ai.models.${_m}.endpoint = ${_u}" || _miss "  ai.models.${_m}.endpoint is not in the statement defaults of ${FLINK_ENVIRONMENT}"
done

echo "[7/7] LLM models"
if flink_ai_llm_enabled && [[ -n "${FLINK_AI_LLM_MODEL_NAME}" ]]; then
    _p="$(fai_stmt_phase "$(fai_stmt_name "llm-${FLINK_AI_LLM_MODEL_NAME}")")"
    [[ "${_p}" == COMPLETED ]] && echo "  [OK] ${FLINK_AI_LLM_MODEL_NAME}" || _miss "  model ${FLINK_AI_LLM_MODEL_NAME}: CREATE MODEL statement ${_p:-absent}"
else
    echo "[INFO] No seed model configured (list them with utility_scripts_confluent_flink_ai/x.1_flink_ai_llm_model.sh --list)."
fi

echo ""
if (( _missing )); then
    echo "[ERROR] Flink AI is not complete (see above)." >&2
    exit 1
fi
echo "[OK] Flink AI is active."
