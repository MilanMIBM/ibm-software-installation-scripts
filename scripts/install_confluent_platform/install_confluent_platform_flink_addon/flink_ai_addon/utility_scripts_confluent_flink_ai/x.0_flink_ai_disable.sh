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
source "${SCRIPT_DIR}/../flink_ai_scripts_lib.sh"

# ==============================================================================
# Flink AI add-on - disable
# ------------------------------------------------------------------------------
# Turns Flink AI off again; the Flink add-on itself stays:
#   [1/6] DROP FUNCTION IF EXISTS AI_FORECAST / AI_DETECT_ANOMALIES and every
#         LLM model x.1_flink_ai_llm_model.sh made (DROP MODEL, its secret and
#         mapping), then this add-on's statements (flink-ai-*)
#   [2/6] the UDF artifact FLINK_AI_ARTIFACT_NAME (CMF REST)
#   [3/6] the AI compute pool FLINK_AI_COMPUTE_POOL (--keep-pool keeps it)
#   [4/6] the model servers, their NetworkPolicy and cache PVCs
#   [5/6] FLINK_AI_ENABLED=false saved and ../../1.1_flink_install.sh re-run:
#         CMF loses the AI values (environment catalog, artifacts, workers, allow
#         list) and the environment its statement defaults (CMF restarts)
#   [6/6] --delete-bucket: the ObjectBucketClaim (reclaim Delete: the bucket and
#         its objects go) or, for an existing bucket, the derived Secret only
#
# Usage:
#   ./x.0_flink_ai_disable.sh [--keep-pool] [--delete-bucket] [--yes] [--dry-run]
#
#   --keep-pool      keep the Flink 2.3 pool (statements of your own may use it)
#   --delete-bucket  also remove the artifact bucket (obc) / derived Secret
#   --yes            no typed confirmation
#   --dry-run        print what would happen, change nothing
#
# Exit status: 0 ok, 1 error.
# ==============================================================================

KEEP_POOL=false DELETE_BUCKET=false ASSUME_YES=false DRY_RUN=false
while (( $# > 0 )); do
    case "$1" in
        --keep-pool)     KEEP_POOL=true; shift ;;
        --delete-bucket) DELETE_BUCKET=true; shift ;;
        --yes|-y)        ASSUME_YES=true; shift ;;
        --dry-run)       DRY_RUN=true; shift ;;
        -h|--help)       fai_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done

fai_require_helpers
flink_ai_configured || { echo "[ERROR] Flink AI is not configured (no Flink AI block in confluent_vars.sh) - nothing to disable." >&2; exit 1; }
fai_defaults
eval "${OC_LOGIN:-true}"
NS="${PROJECT_CONFLUENT_FLINK:-}"
oc get namespace "${NS}" &>/dev/null || { echo "[ERROR] Project '${NS}' does not exist." >&2; exit 1; }

_dr=""
${DRY_RUN} && _dr=" - DRY RUN"
echo "=============================================================================="
echo " Flink AI disable - project '${NS}', environment '${FLINK_ENVIRONMENT}'${_dr}"
echo "=============================================================================="
echo "  Statements that call AI_FORECAST / AI_DETECT_ANOMALIES or a model stop working."
${KEEP_POOL} || echo "  The pool ${FLINK_AI_COMPUTE_POOL} is deleted (with any statement still on it)."
${DELETE_BUCKET} && echo "  --delete-bucket: the artifact bucket and everything in it are deleted."
echo ""
if ! ${DRY_RUN} && ! ${ASSUME_YES}; then
    fai_typed_confirm DISABLE "Flink AI will be removed from '${NS}'." || { echo "[INFO] Aborted - nothing changed."; exit 1; }
fi

_cmf_ok=false
if ${DRY_RUN}; then
    _cmf_ok=true
elif [[ -n "$(oc get deployment confluent-manager-for-apache-flink -n "${NS}" -o name --ignore-not-found 2>/dev/null || true)" ]] \
        && fai_cmf; then
    _cmf_ok=true
fi

# ==============================================================================
echo "[1/6] Functions, LLM models and this add-on's statements"
if ! ${_cmf_ok}; then
    echo "[WARN] CMF is not reachable - functions, models and statements were not removed." >&2
else
    _i=0
    for _fn in AI_FORECAST AI_DETECT_ANOMALIES; do
        (( _i += 1 ))
        echo "  [${_i}/2] DROP FUNCTION ${_fn}"
        fai_stmt_run "$(fai_stmt_name "drop-fn-${_fn}")" "$(flink_ai_python "${FLINK_AI_PY}" sql drop-function --function "${_fn}")" \
            COMPLETED 180 || echo "[WARN] DROP FUNCTION ${_fn} did not complete (${REPLY})." >&2
    done
    _models=()
    if ${DRY_RUN}; then
        [[ -n "${FLINK_AI_LLM_MODEL_NAME}" ]] && _models=("${FLINK_AI_LLM_MODEL_NAME}")
        _stmts=()
    else
        _list="$(confluent flink statement list --environment "${FLINK_ENVIRONMENT}" --url "${CMF_URL}" -o json 2>/dev/null || true)"
        _stmts=(${(f)"$(print -r -- "${_list}" | fai_json '"\n".join(s.get("metadata",{}).get("name","") for s in (d if isinstance(d,list) else d.get("items",[])) if s.get("metadata",{}).get("name","").startswith("flink-ai-"))')"})
        for _s in "${_stmts[@]}"; do
            [[ "${_s}" == flink-ai-llm-* && "${_s}" != flink-ai-llm-(drop|test|show)-* ]] && _models+=("${_s#flink-ai-llm-}")
        done
    fi
    for _m in "${_models[@]}"; do
        # Statement names are lower case with "-"; the SQL name is the configured one when it matches.
        _sql_name="${_m//-/_}"
        [[ "${(L)FLINK_AI_LLM_MODEL_NAME}" == "${_sql_name}" ]] && _sql_name="${FLINK_AI_LLM_MODEL_NAME}"
        echo "  model ${_sql_name}"
        _x1=(--delete "${_sql_name}")
        ${DRY_RUN} && _x1+=(--dry-run)
        zsh "${SCRIPT_DIR}/x.1_flink_ai_llm_model.sh" "${_x1[@]}" | sed 's/^/    /' || echo "[WARN] Model ${_sql_name} not fully removed." >&2
    done
    for _s in "${_stmts[@]}" $(fai_stmt_name drop-fn-AI_FORECAST) $(fai_stmt_name drop-fn-AI_DETECT_ANOMALIES); do
        fai_stmt_delete "${_s}"
    done
fi

# ==============================================================================
echo "[2/6] UDF artifact ${FLINK_AI_ARTIFACT_NAME}"
${_cmf_ok} && fai_artifact_delete || echo "[WARN] CMF is not reachable - artifact not deleted." >&2

# ==============================================================================
echo "[3/6] AI compute pool ${FLINK_AI_COMPUTE_POOL}"
if ${KEEP_POOL}; then
    echo "[INFO] --keep-pool: kept."
else
    _pool_args=(--delete "${FLINK_AI_COMPUTE_POOL}" --force --yes)
    ${DRY_RUN} && _pool_args+=(--dry-run)
    fai_pool "${_pool_args[@]}" || echo "[WARN] The pool ${FLINK_AI_COMPUTE_POOL} was not deleted (see above)." >&2
fi

# ==============================================================================
echo "[4/6] Model servers, NetworkPolicy, cache PVCs"
cf_dry_run --ignore-errors oc delete deployment,service -n "${NS}" -l "${FLINK_AI_MODEL_SELECTOR}" --ignore-not-found
cf_dry_run --ignore-errors oc delete networkpolicy "${FLINK_AI_NETWORK_POLICY_NAME}" -n "${NS}" --ignore-not-found
cf_dry_run --ignore-errors oc delete pvc -n "${NS}" -l "${FLINK_AI_MODEL_SELECTOR}" --ignore-not-found
${DRY_RUN} || echo "[OK] Model servers removed."

# ==============================================================================
echo "[5/6] FLINK_AI_ENABLED=false and the CMF / environment settings"
fai_persist FLINK_AI_ENABLED false || exit 1
fai_rerun_flink_install || { echo "[ERROR] ../../1.1_flink_install.sh failed - CMF may still have the AI values." >&2; exit 1; }

# ==============================================================================
echo "[6/6] Artifact bucket"
if ! ${DELETE_BUCKET}; then
    echo "[INFO] Kept (--delete-bucket removes it); 1.1_flink_ai_enable.sh reuses it."
elif [[ "${(L)FLINK_AI_ARTIFACTS_BUCKET_SOURCE}" == existing ]]; then
    if [[ -z "${FLINK_AI_ARTIFACTS_SECRET:-}" ]]; then
        cf_dry_run --ignore-errors oc delete secret "${FLINK_AI_EXISTING_SECRET}" -n "${NS}" --ignore-not-found
    fi
    echo "[INFO] Your bucket ${FLINK_AI_ARTIFACTS_S3_BUCKET:-} itself is not touched."
else
    if fai_obc_helpers; then
        _dry=()
        ${DRY_RUN} && _dry=(--dry-run)
        obc_delete "${NS}" "${FLINK_AI_ARTIFACTS_OBC_NAME}" "${_dry[@]}" || echo "[WARN] The claim was not deleted." >&2
    else
        cf_dry_run --ignore-errors oc delete objectbucketclaim "${FLINK_AI_ARTIFACTS_OBC_NAME}" -n "${NS}" --ignore-not-found
    fi
    fai_persist FLINK_AI_ARTIFACTS_S3_BUCKET "" || true
    fai_persist FLINK_AI_ARTIFACTS_S3_ENDPOINT "" || true
fi

echo ""
if ${DRY_RUN}; then
    echo "[INFO] --dry-run complete. Nothing was changed."
else
    echo "[INFO] Flink AI disabled. Enable it again with ../1.1_flink_ai_enable.sh."
fi
