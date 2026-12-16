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
source "${_CP4D_REPO_ROOT}/src/helpers/version_resolver.sh"
source "${_CP4D_REPO_ROOT}/src/helpers/confluent_helpers.sh"
[[ -f "${_CP4D_REPO_ROOT}/src/helpers/confluent_flink_ai_helpers.sh" ]] && source "${_CP4D_REPO_ROOT}/src/helpers/confluent_flink_ai_helpers.sh"
source "${SCRIPT_DIR}/flink_ai_scripts_lib.sh"

# ==============================================================================
# Flink AI add-on - enable
# ------------------------------------------------------------------------------
# Turns Flink AI on for the installed Flink add-on, idempotently:
#   [1/8] artifact bucket: obc = ObjectBucketClaim FLINK_AI_ARTIFACTS_OBC_NAME in
#         the Flink namespace (bucket + endpoint saved to confluent_vars.sh);
#         existing = the credentials Secret, applied over stdin
#   [2/8] FLINK_AI_ENABLED=true saved, ../1.1_flink_install.sh re-run with
#         --skip-operator --no-status: CMF gets the environment catalog, artifact
#         storage, compile workers (+ the LLM allow list), and the environment the
#         model server URLs as statement defaults (CMF restarts)
#   [3/8] model servers: Deployment + Service (+ cache PVC) per model in
#         FLINK_AI_MODELS, NetworkPolicy; waits until ready (first start
#         downloads the model: up to 900 s)
#   [4/8] the Flink 2.3 pool FLINK_AI_COMPUTE_POOL (x.5_flink_compute_pool.sh)
#         with the bucket's credentials (pool pods fetch the artifact themselves)
#   [5/8] the UDF jar (download + SHA-1 check, or FLINK_AI_FUNCTIONS_JAR_FILE) as
#         the CMF artifact FLINK_AI_ARTIFACT_NAME (skipped when unchanged)
#   [6/8] CREATE FUNCTION IF NOT EXISTS AI_FORECAST / AI_DETECT_ANOMALIES
#   [7/8] the LLM seed model FLINK_AI_LLM_MODEL_NAME, when set
#         (utility_scripts_confluent_flink_ai/x.1_flink_ai_llm_model.sh --create)
#   [8/8] --test: the docs' AI_FORECAST query on a bounded datagen table; prints
#         the first rows, then removes the test table and statements
#
# Usage:
#   ./1.1_flink_ai_enable.sh [--yes] [--dry-run] [--skip-models] [--skip-functions]
#        [--test] [--from-flink-chain]
#
#   --yes               no confirmation prompt (CMF restarts in step 2)
#   --dry-run           print what would happen, change nothing
#   --skip-models       leave the model servers alone (step 3)
#   --skip-functions    no artifact upload and no CREATE FUNCTION (steps 5-6)
#   --test              run step 8
#   --from-flink-chain  called by ../full_installprocess-confluent_flink.sh right
#                       after 1.1_flink_install.sh: step 2 re-runs it only when
#                       the bucket was not known to that run
#
# Exit status: 0 ok, 1 error, 2 blocked.
# ==============================================================================

ASSUME_YES=false
DRY_RUN=false
SKIP_MODELS=false
SKIP_FUNCTIONS=false
RUN_TEST=false
FROM_CHAIN=false
while (( $# > 0 )); do
    case "$1" in
        --yes|-y)           ASSUME_YES=true; shift ;;
        --dry-run)          DRY_RUN=true; shift ;;
        --skip-models)      SKIP_MODELS=true; shift ;;
        --skip-functions)   SKIP_FUNCTIONS=true; shift ;;
        --test)             RUN_TEST=true; shift ;;
        --from-flink-chain) FROM_CHAIN=true; shift ;;
        -h|--help)          fai_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done

fai_require_helpers
flink_ai_configured || { echo "[ERROR] Flink AI is not configured (no Flink AI block in confluent_vars.sh) - run 0_flink_ai_prepare_template_config.sh." >&2; exit 1; }
fai_defaults
eval "${OC_LOGIN:-true}"

NS="${PROJECT_CONFLUENT_FLINK:-}"
[[ -n "${NS}" ]] || { echo "[BLOCKED] PROJECT_CONFLUENT_FLINK is not set - install the Flink add-on first." >&2; exit 2; }
oc get namespace "${NS}" &>/dev/null || { echo "[BLOCKED] Project '${NS}' does not exist - install the Flink add-on first." >&2; exit 2; }

if ! flink_ai_check_config; then
    echo "[ERROR] The Flink AI settings fail the rules (see above) - nothing changed." >&2
    exit 1
fi

_dr=""
${DRY_RUN} && _dr=" - DRY RUN"
echo "=============================================================================="
echo " Flink AI enable - project '${NS}', environment '${FLINK_ENVIRONMENT}'${_dr}"
echo "=============================================================================="
echo "  models          ${FLINK_AI_MODELS} (image ${FLINK_AI_MODELS_IMAGE:-$(vr_catalog flink/ai_models_image 2>/dev/null || print -r -- "catalog default")})"
echo "  AI pool         ${FLINK_AI_COMPUTE_POOL} (Flink 2.3)"
echo "  functions       ${FLINK_AI_FUNCTIONS} (artifact ${FLINK_AI_ARTIFACT_NAME})"
echo "  bucket source   ${FLINK_AI_ARTIFACTS_BUCKET_SOURCE}"
echo "  LLM             ${FLINK_AI_LLM_ENABLED}${FLINK_AI_LLM_MODEL_NAME:+ (seed model ${FLINK_AI_LLM_MODEL_NAME})}"
echo ""

if ! ${DRY_RUN} && ! ${ASSUME_YES}; then
    printf 'CMF restarts with the new settings (step 2). Continue? [y/N] '
    read -r _ans || true
    [[ "${_ans}" == (y|Y|yes|YES) ]] || { echo "[INFO] Aborted - nothing changed."; exit 1; }
fi

# The chain's 1.1 had the bucket already (so it applied the AI values) only when it was known at start.
_values_known=false
flink_ai_values_ready && _values_known=true

# ==============================================================================
echo "[1/8] Artifact bucket (${FLINK_AI_ARTIFACTS_BUCKET_SOURCE})"
fai_bucket "${NS}" || exit 1

# ==============================================================================
echo "[2/8] FLINK_AI_ENABLED=true and the CMF / environment settings"
_was_enabled=false
flink_ai_enabled && _was_enabled=true
fai_persist FLINK_AI_ENABLED true || exit 1
if ${FROM_CHAIN} && ${_values_known} && ${_was_enabled}; then
    echo "[INFO] --from-flink-chain: 1.1_flink_install.sh has just applied the AI values - not re-run."
else
    fai_rerun_flink_install || { echo "[ERROR] ../1.1_flink_install.sh failed - CMF may not have the AI settings." >&2; exit 1; }
fi

# ==============================================================================
echo "[3/8] Model servers (${FLINK_AI_MODELS})"
if ${SKIP_MODELS}; then
    echo "[INFO] --skip-models: left alone."
else
    fai_models_apply "${NS}" || exit 1
    fai_models_wait "${NS}" 900 || exit 1
fi

# CMF from here on (port-forward or route).
if ! ${DRY_RUN}; then
    fai_cmf || exit 1
fi

# ==============================================================================
echo "[4/8] Flink 2.3 compute pool ${FLINK_AI_COMPUTE_POOL}"
_s3_endpoint="${FLINK_AI_ARTIFACTS_S3_ENDPOINT:-}"
[[ -z "${_s3_endpoint}" ]] && ${DRY_RUN} && _s3_endpoint="https://s3.openshift-storage.svc"   # dry-run placeholder: the claim is not made yet
if [[ -z "${_s3_endpoint}" ]]; then
    echo "[ERROR] FLINK_AI_ARTIFACTS_S3_ENDPOINT is empty - the pool cannot reach the artifact bucket." >&2
    exit 1
fi
_pool_args=(--create "${FLINK_AI_COMPUTE_POOL}" --flink-version 2.3
            --s3-secret "$(flink_ai_artifacts_secret)" --s3-endpoint "${_s3_endpoint}" --wait --yes)
${DRY_RUN} && _pool_args+=(--dry-run)
fai_pool "${_pool_args[@]}" || { echo "[ERROR] The AI compute pool is not ready - see above." >&2; exit 1; }

# ==============================================================================
_functions=true
{ ${SKIP_FUNCTIONS} || ! fai_true "${FLINK_AI_FUNCTIONS}"; } && _functions=false
echo "[5/8] UDF artifact ${FLINK_AI_ARTIFACT_NAME}"
if ! ${_functions}; then
    echo "[INFO] Functions off (--skip-functions or FLINK_AI_FUNCTIONS=false)."
else
    fai_jar || exit 1
    fai_artifact_upload "${REPLY}" || exit 1
fi

# ==============================================================================
echo "[6/8] Functions AI_FORECAST, AI_DETECT_ANOMALIES"
if ! ${_functions}; then
    echo "[INFO] Functions off."
else
    _i=0
    for _fn in AI_FORECAST AI_DETECT_ANOMALIES; do
        (( _i += 1 ))
        _sql="$(flink_ai_python "${FLINK_AI_PY}" sql create-function --function "${_fn}" \
            --env "${FLINK_ENVIRONMENT}" --artifact "${FLINK_AI_ARTIFACT_NAME}")" || exit 1
        echo "  [${_i}/2] ${_fn}"
        fai_stmt_run "$(fai_stmt_name "fn-${_fn}")" "${_sql}" COMPLETED 300 \
            || { echo "[ERROR] CREATE FUNCTION ${_fn} did not complete (${REPLY})." >&2; exit 1; }
    done
    echo "[OK] Functions registered in _env_${FLINK_ENVIRONMENT}.default."
fi

# ==============================================================================
echo "[7/8] LLM seed model"
if ! flink_ai_llm_enabled || [[ -z "${FLINK_AI_LLM_MODEL_NAME}" ]]; then
    echo "[INFO] No seed model (FLINK_AI_LLM_ENABLED=${FLINK_AI_LLM_ENABLED}, FLINK_AI_LLM_MODEL_NAME=${FLINK_AI_LLM_MODEL_NAME:-})."
else
    _x1=(--create "${FLINK_AI_LLM_MODEL_NAME}" --endpoint "${FLINK_AI_LLM_ENDPOINT:-}" --model "${FLINK_AI_LLM_MODEL:-}"
         --api-key-env FLINK_AI_LLM_API_KEY --yes)
    [[ -n "${FLINK_AI_LLM_SYSTEM_PROMPT:-}" ]] && _x1+=(--system-prompt "${FLINK_AI_LLM_SYSTEM_PROMPT}")
    ${DRY_RUN} && _x1+=(--dry-run)
    zsh "${SCRIPT_DIR}/utility_scripts_confluent_flink_ai/x.1_flink_ai_llm_model.sh" "${_x1[@]}" \
        || { echo "[ERROR] The seed model ${FLINK_AI_LLM_MODEL_NAME} was not created." >&2; exit 1; }
fi

# ==============================================================================
echo "[8/8] Test"
if ! ${RUN_TEST}; then
    echo "[INFO] Skipped (add --test to run the AI_FORECAST example)."
elif ! ${_functions}; then
    echo "[WARN] --test needs the functions (FLINK_AI_FUNCTIONS=true, no --skip-functions)."
else
    _models=(${(s:,:)FLINK_AI_MODELS})   # an array: "${${(s:,:)X}[1]}" yields the first CHARACTER of a one-model list
    _model="${_models[1]}"
    _t_table="$(fai_stmt_name test-table)" _t_query="$(fai_stmt_name test-forecast)" _t_drop="$(fai_stmt_name test-drop-table)"
    fai_stmt_run "${_t_table}" "$(flink_ai_python "${FLINK_AI_PY}" sql forecast-table)" COMPLETED 180 \
        || { echo "[ERROR] Test table not created." >&2; exit 1; }
    _rc=0
    fai_stmt_run "${_t_query}" "$(flink_ai_python "${FLINK_AI_PY}" sql forecast-test --model "${_model}")" "RUNNING|COMPLETED" 600 || _rc=1
    if ! ${DRY_RUN}; then
        if (( _rc == 0 )); then
            sleep "${FAI_POLL_INTERVAL}"
            echo "  AI_FORECAST(${_model}) - id | v | steps | next_mean | next_q10 | next_q90 (the first 19 rows have no forecast):"
            fai_stmt_results "${_t_query}" 25
        fi
        fai_stmt_delete "${_t_query}"
        fai_stmt_run "${_t_drop}" "$(flink_ai_python "${FLINK_AI_PY}" sql drop-forecast-table)" COMPLETED 180 || true
        fai_stmt_delete "${_t_drop}"
        fai_stmt_delete "${_t_table}"
    fi
    (( _rc == 0 )) && echo "[OK] AI_FORECAST ran on ${FLINK_AI_COMPUTE_POOL}." \
        || { echo "[ERROR] The AI_FORECAST test statement failed (${REPLY})." >&2; exit 1; }
fi

echo ""
if ${DRY_RUN}; then
    echo "[INFO] --dry-run complete. Nothing was changed."
else
    echo "[INFO] Flink AI enabled. Next: 1.2_flink_ai_status.sh, 1.3_flink_ai_get_instance_details.sh"
fi
