#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

SECONDS=0
trap '(( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
source "${SCRIPT_DIR}/../../../../src/helpers/common_helpers.sh"
source "${SCRIPT_DIR}/../../../../src/helpers/version_resolver.sh"
source "${SCRIPT_DIR}/../../../../src/helpers/confluent_helpers.sh"

# ==============================================================================
# Flink AI add-on - add the Flink AI settings to confluent_vars.sh
# ------------------------------------------------------------------------------
# Writes the Flink AI block (AI_FORECAST / AI_DETECT_ANOMALIES model servers and
# functions, LLM inference with CREATE MODEL / ML_PREDICT) into
# configs/confluent_platform_config/confluent_vars.sh, between the lines
#   # >>> confluent flink ai (added by flink_ai_addon) >>>
#   # <<< confluent flink ai (added by flink_ai_addon) <<<
# The block is written ONCE: hand edits inside it survive. Run again with flags
# to change single values (rewritten in place); --rewrite replaces the whole
# block with defaults + flags (saved keys are kept unless a flag names new ones).
# The Flink add-on settings (0_flink_prepare_template_config.sh) must be there.
#
# Pure file rewrite: never sources the config, never contacts the cluster.
# The file keeps its mode (it holds secrets) - it is written in place.
#
#   ./0_flink_ai_prepare_template_config.sh                       # defaults: ttm, ODF bucket
#   ./0_flink_ai_prepare_template_config.sh --models ttm,flowstate
#   ./0_flink_ai_prepare_template_config.sh --llm --llm-model-name llm \
#        --llm-endpoint http://llm.eval.svc:8080/v1/chat/completions --llm-model qwen --llm-api-key dummy
#   ./0_flink_ai_prepare_template_config.sh --existing-bucket --bucket b --endpoint https://s3.example.com \
#        --access-key AK --secret-key SK
#
# Options:
#   --models LIST              FLINK_AI_MODELS: comma list of ttm, flowstate, patchtst
#   --compute-pool NAME        FLINK_AI_COMPUTE_POOL (Flink 2.3 pool for AI statements)
#   --models-image IMAGE       FLINK_AI_MODELS_IMAGE (empty = version catalog)
#   --model-replicas N         FLINK_AI_MODEL_REPLICAS
#   --model-cpu-request Q / --model-cpu-limit Q / --model-mem-request Q / --model-mem-limit Q
#   --cache-size Q             FLINK_AI_MODEL_CACHE_SIZE (PVC per model; "" = emptyDir)
#   --cache-storage-class SC   FLINK_AI_MODEL_CACHE_STORAGE_CLASS
#   --functions / --no-functions   FLINK_AI_FUNCTIONS (upload the jar + CREATE FUNCTION)
#   --functions-jar COORDS     FLINK_AI_FUNCTIONS_JAR (Maven group:artifact:version)
#   --functions-jar-file PATH  FLINK_AI_FUNCTIONS_JAR_FILE (air-gap: a local jar)
#   --artifact-name NAME       FLINK_AI_ARTIFACT_NAME (ends .jar)
#   --obc                      FLINK_AI_ARTIFACTS_BUCKET_SOURCE=obc (ODF NooBaa bucket, default)
#   --existing-bucket          FLINK_AI_ARTIFACTS_BUCKET_SOURCE=existing
#   --obc-name NAME            FLINK_AI_ARTIFACTS_OBC_NAME
#   --bucket B / --endpoint URL    FLINK_AI_ARTIFACTS_S3_BUCKET / _S3_ENDPOINT (existing)
#   --access-key K / --secret-key K FLINK_AI_ARTIFACTS_S3_ACCESS_KEY / _SECRET_KEY (never echoed)
#   --artifacts-secret NAME    FLINK_AI_ARTIFACTS_SECRET (a Secret you made)
#   --compile-workers N        FLINK_AI_COMPILE_WORKERS
#   --network-policy / --no-network-policy   FLINK_AI_NETWORK_POLICY
#   --llm / --no-llm           FLINK_AI_LLM_ENABLED (an --llm-* value implies --llm)
#   --llm-allowed-endpoints L  FLINK_AI_LLM_ALLOWED_ENDPOINTS (comma list of base URLs)
#   --llm-model-name NAME      FLINK_AI_LLM_MODEL_NAME (seed model created by the enable step)
#   --llm-endpoint URL         FLINK_AI_LLM_ENDPOINT (ends chat/completions or embeddings)
#   --llm-model ID             FLINK_AI_LLM_MODEL
#   --llm-api-key KEY          FLINK_AI_LLM_API_KEY (never echoed)
#   --llm-system-prompt TEXT   FLINK_AI_LLM_SYSTEM_PROMPT
#   --no-chain / --chain       FLINK_AI_CHAIN: the Flink full installer runs step "ai"
#   --rewrite                  replace an existing block (defaults + flags)
#   --dry-run                  print what would be written, write nothing
#   --target-cluster NAME      use configs/clusters/NAME (multi-cluster management)
#   -h, --help                 this text
#
# Next: 1.0_flink_ai_preflight.sh, then 1.1_flink_ai_enable.sh (or
# full_installprocess-confluent_flink_ai.sh).
# ==============================================================================

REPO_ROOT="$(cd "${SCRIPT_DIR}" && while [[ ! -f pyproject.toml ]]; do cd ..; done && pwd)"

if [[ -f "${REPO_ROOT}/src/helpers/multi_cluster_generator_args.sh" ]]; then
    source "${REPO_ROOT}/src/helpers/multi_cluster_generator_args.sh"
    MCM_GENERATOR_URL_FILES=(confluent_platform_config/confluent_vars.sh)
    mcm_generator_setup "$@" || exit 1
    set -- "${reply[@]}"
else
    mcm_generator_register() { :; }
fi
VARS_FILE="${CONFIGS_ROOT:-${REPO_ROOT}/configs}/confluent_platform_config/confluent_vars.sh"

BEGIN_MARKER="# >>> confluent flink ai (added by flink_ai_addon) >>>"
END_MARKER="# <<< confluent flink ai (added by flink_ai_addon) <<<"
SECRET_NAMES=(FLINK_AI_ARTIFACTS_S3_ACCESS_KEY FLINK_AI_ARTIFACTS_S3_SECRET_KEY FLINK_AI_LLM_API_KEY)

typeset -A FLAG
typeset -a FLAG_ORDER
DRY_RUN=false
REWRITE=false
_set() { (( ${+FLAG[$1]} )) || FLAG_ORDER+=("$1"); FLAG[$1]="$2"; }
_val() { (( $# >= 2 )) || { echo "[ERROR] $1 requires a value." >&2; exit 1; }; }
_llm_implied=false

while (( $# > 0 )); do
    case "$1" in
        --models)              _val "$@"; _set FLINK_AI_MODELS "${(L)2//[[:space:]]/}"; shift 2 ;;
        --compute-pool)        h_need_value "$1" "${2:-}"; _set FLINK_AI_COMPUTE_POOL "$2"; shift 2 ;;
        --models-image)        _val "$@"; _set FLINK_AI_MODELS_IMAGE "$2"; shift 2 ;;
        --model-replicas)      h_need_value "$1" "${2:-}"; _set FLINK_AI_MODEL_REPLICAS "$2"; shift 2 ;;
        --model-cpu-request)   h_need_value "$1" "${2:-}"; _set FLINK_AI_MODEL_CPU_REQUEST "$2"; shift 2 ;;
        --model-cpu-limit)     h_need_value "$1" "${2:-}"; _set FLINK_AI_MODEL_CPU_LIMIT "$2"; shift 2 ;;
        --model-mem-request)   h_need_value "$1" "${2:-}"; _set FLINK_AI_MODEL_MEM_REQUEST "$2"; shift 2 ;;
        --model-mem-limit)     h_need_value "$1" "${2:-}"; _set FLINK_AI_MODEL_MEM_LIMIT "$2"; shift 2 ;;
        --cache-size)          _val "$@"; _set FLINK_AI_MODEL_CACHE_SIZE "$2"; shift 2 ;;
        --cache-storage-class) _val "$@"; _set FLINK_AI_MODEL_CACHE_STORAGE_CLASS "$2"; shift 2 ;;
        --functions)           _set FLINK_AI_FUNCTIONS true; shift ;;
        --no-functions)        _set FLINK_AI_FUNCTIONS false; shift ;;
        --functions-jar)       _val "$@"; _set FLINK_AI_FUNCTIONS_JAR "$2"; shift 2 ;;
        --functions-jar-file)  _val "$@"; _set FLINK_AI_FUNCTIONS_JAR_FILE "$2"; shift 2 ;;
        --artifact-name)       h_need_value "$1" "${2:-}"; _set FLINK_AI_ARTIFACT_NAME "$2"; shift 2 ;;
        --obc)                 _set FLINK_AI_ARTIFACTS_BUCKET_SOURCE obc; shift ;;
        --existing-bucket)     _set FLINK_AI_ARTIFACTS_BUCKET_SOURCE existing; shift ;;
        --obc-name)            h_need_value "$1" "${2:-}"; _set FLINK_AI_ARTIFACTS_OBC_NAME "$2"; shift 2 ;;
        --bucket)              _val "$@"; _set FLINK_AI_ARTIFACTS_S3_BUCKET "$2"; shift 2 ;;
        --endpoint)            _val "$@"; _set FLINK_AI_ARTIFACTS_S3_ENDPOINT "$2"; shift 2 ;;
        --access-key)          _val "$@"; _set FLINK_AI_ARTIFACTS_S3_ACCESS_KEY "$2"; shift 2 ;;
        --secret-key)          _val "$@"; _set FLINK_AI_ARTIFACTS_S3_SECRET_KEY "$2"; shift 2 ;;
        --artifacts-secret)    _val "$@"; _set FLINK_AI_ARTIFACTS_SECRET "$2"; shift 2 ;;
        --compile-workers)     h_need_value "$1" "${2:-}"; _set FLINK_AI_COMPILE_WORKERS "$2"; shift 2 ;;
        --network-policy)      _set FLINK_AI_NETWORK_POLICY true; shift ;;
        --no-network-policy)   _set FLINK_AI_NETWORK_POLICY false; shift ;;
        --llm)                 _set FLINK_AI_LLM_ENABLED true; shift ;;
        --no-llm)              _set FLINK_AI_LLM_ENABLED false; shift ;;
        --llm-allowed-endpoints) _val "$@"; _set FLINK_AI_LLM_ALLOWED_ENDPOINTS "${2//[[:space:]]/}"; _llm_implied=true; shift 2 ;;
        --llm-model-name)      _val "$@"; _set FLINK_AI_LLM_MODEL_NAME "$2"; _llm_implied=true; shift 2 ;;
        --llm-endpoint)        _val "$@"; _set FLINK_AI_LLM_ENDPOINT "$2"; _llm_implied=true; shift 2 ;;
        --llm-model)           _val "$@"; _set FLINK_AI_LLM_MODEL "$2"; _llm_implied=true; shift 2 ;;
        --llm-api-key)         _val "$@"; _set FLINK_AI_LLM_API_KEY "$2"; shift 2 ;;
        --llm-system-prompt)   _val "$@"; _set FLINK_AI_LLM_SYSTEM_PROMPT "$2"; shift 2 ;;
        --no-chain)            _set FLINK_AI_CHAIN false; shift ;;
        --chain)               _set FLINK_AI_CHAIN true; shift ;;
        --rewrite)             REWRITE=true; shift ;;
        --dry-run)             DRY_RUN=true; shift ;;
        -h|--help)             awk '/^# =+$/ { n++; next } n == 1' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done
if ${_llm_implied} && ! (( ${+FLAG[FLINK_AI_LLM_ENABLED]} )); then
    _set FLINK_AI_LLM_ENABLED true
fi

# ------------------------------------------------------------------------------
# Validation of the flag values (the full rules run later in flink_ai_check_config).
# ------------------------------------------------------------------------------
_err=0
for _k in FLINK_AI_MODEL_REPLICAS FLINK_AI_COMPILE_WORKERS; do
    if (( ${+FLAG[$_k]} )) && [[ "${FLAG[$_k]}" != <-> ]]; then
        echo "[ERROR] ${_k} must be a whole number (got '${FLAG[$_k]}')." >&2; _err=1
    fi
done
if (( ${+FLAG[FLINK_AI_MODELS]} )); then
    for _m in ${(s:,:)FLAG[FLINK_AI_MODELS]}; do
        [[ "${_m}" == (ttm|flowstate|patchtst) ]] || { echo "[ERROR] --models: unknown model '${_m}' (ttm, flowstate, patchtst)." >&2; _err=1; }
    done
    [[ -n "${FLAG[FLINK_AI_MODELS]}" ]] || { echo "[ERROR] --models needs at least one model." >&2; _err=1; }
fi
for _k in "${FLAG_ORDER[@]}"; do
    if [[ "${FLAG[$_k]}" == *[\"\\\`\$\|]* || "${FLAG[$_k]}" == *$'\n'* ]]; then
        echo "[ERROR] ${_k}: the value contains a character that cannot be saved safely (\" \\ \` \$ | or a newline)." >&2
        _err=1
    fi
done
(( _err == 0 )) || exit 1

_is_secret() { (( ${SECRET_NAMES[(Ie)$1]} )); }
# Shown instead of a value: keys are never echoed back.
_shown() { if _is_secret "$1"; then [[ -n "$2" ]] && print -r -- "(set)" || print -r -- "(empty)"; else print -r -- "$2"; fi; }

if [[ ! -f "${VARS_FILE}" ]]; then
    echo "[ERROR] ${VARS_FILE} not found. Create it first with" >&2
    echo "[ERROR] scripts/install_confluent_platform/0_confluent_prepare_template_config.sh or the notebook." >&2
    exit 1
fi

_file_value() {
    local line
    line="$(grep -E "^export $1=" "${VARS_FILE}" 2>/dev/null | tail -1)" || true
    line="${line#export $1=}"
    case "${line}" in
        \"*) line="${line#\"}"; line="${line%%\"*}" ;;
        \'*) line="${line#\'}"; line="${line%%\'*}" ;;
        *)   line="${line%%[[:space:]]*}" ;;
    esac
    print -r -- "${line}"
}
_file_has() { grep -qE "^export $1=" "${VARS_FILE}" 2>/dev/null; }
_block_present() { grep -qxF "${BEGIN_MARKER}" "${VARS_FILE}" 2>/dev/null; }

if ! _file_has PROJECT_CONFLUENT_FLINK; then
    echo "[WARN] ${VARS_FILE##*/} has no Flink add-on settings (PROJECT_CONFLUENT_FLINK) - add them with" >&2
    echo "[WARN] ../0_flink_prepare_template_config.sh; Flink AI runs on top of the Flink add-on." >&2
fi

# ------------------------------------------------------------------------------
# Existing block, no --rewrite: only the values given as flags change.
# ------------------------------------------------------------------------------
if _block_present && ! ${REWRITE}; then
    if (( ! ${#FLAG_ORDER} )); then
        echo "[INFO] The Flink AI block is already in ${VARS_FILE##*/} - nothing changed."
        echo "[INFO] Pass flags to change single values, or --rewrite to replace the block."
        exit 0
    fi
    _n=${#FLAG_ORDER} _i=0
    for _k in "${FLAG_ORDER[@]}"; do
        (( _i += 1 ))
        _old="$(_file_value "${_k}")"
        if _file_has "${_k}" && [[ "${_old}" == "${FLAG[$_k]}" ]]; then
            echo "[${_i}/${_n}] ${_k}: unchanged ($(_shown "${_k}" "${_old}"))"
            continue
        fi
        if ${DRY_RUN}; then
            echo "[${_i}/${_n}] [DRY-RUN] ${_k}: $(_shown "${_k}" "${_old}") -> $(_shown "${_k}" "${FLAG[$_k]}")"
            continue
        fi
        cf_persist_var "${VARS_FILE}" "${_k}" "${FLAG[$_k]}" >/dev/null
        echo "[${_i}/${_n}] ${_k}: $(_shown "${_k}" "${_old}") -> $(_shown "${_k}" "${FLAG[$_k]}")"
    done
    ${DRY_RUN} && { echo "[INFO] --dry-run: ${VARS_FILE##*/} not changed."; exit 0; }
    if ! zsh -n "${VARS_FILE}" 2>/dev/null; then
        echo "[ERROR] ${VARS_FILE##*/} is no longer valid shell after the update - check it by hand." >&2
        exit 1
    fi
    mcm_generator_register "${VARS_FILE}"
    exit 0
fi

# ------------------------------------------------------------------------------
# Build the block: defaults, overlaid with the flags.
# ------------------------------------------------------------------------------
typeset -A V
V=(
    FLINK_AI_ENABLED true
    FLINK_AI_CHAIN true
    FLINK_AI_COMPUTE_POOL cp-pool-ai
    FLINK_AI_MODELS ttm
    FLINK_AI_MODELS_IMAGE ""
    FLINK_AI_MODEL_REPLICAS 1
    FLINK_AI_MODEL_CPU_REQUEST 1
    FLINK_AI_MODEL_CPU_LIMIT 4
    FLINK_AI_MODEL_MEM_REQUEST 1Gi
    FLINK_AI_MODEL_MEM_LIMIT 3Gi
    FLINK_AI_MODEL_CACHE_SIZE 5Gi
    FLINK_AI_MODEL_CACHE_STORAGE_CLASS ""
    FLINK_AI_FUNCTIONS true
    FLINK_AI_FUNCTIONS_JAR ""
    FLINK_AI_FUNCTIONS_JAR_FILE ""
    FLINK_AI_ARTIFACT_NAME ai-functions.jar
    FLINK_AI_ARTIFACTS_BUCKET_SOURCE obc
    FLINK_AI_ARTIFACTS_OBC_NAME cmf-artifacts
    FLINK_AI_ARTIFACTS_S3_BUCKET ""
    FLINK_AI_ARTIFACTS_S3_ENDPOINT ""
    FLINK_AI_ARTIFACTS_S3_ACCESS_KEY ""
    FLINK_AI_ARTIFACTS_S3_SECRET_KEY ""
    FLINK_AI_ARTIFACTS_SECRET ""
    FLINK_AI_COMPILE_WORKERS 1
    FLINK_AI_NETWORK_POLICY true
    FLINK_AI_LLM_ENABLED false
    FLINK_AI_LLM_ALLOWED_ENDPOINTS ""
    FLINK_AI_LLM_MODEL_NAME ""
    FLINK_AI_LLM_ENDPOINT ""
    FLINK_AI_LLM_MODEL ""
    FLINK_AI_LLM_API_KEY ""
    FLINK_AI_LLM_SYSTEM_PROMPT ""
)
_kept=()
if _block_present; then
    # --rewrite keeps the saved keys and the bucket the enable step generated: a reset must not lose them.
    for _k in "${SECRET_NAMES[@]}" FLINK_AI_ARTIFACTS_S3_BUCKET FLINK_AI_ARTIFACTS_S3_ENDPOINT; do
        if ! (( ${+FLAG[$_k]} )) && [[ -n "$(_file_value "${_k}")" ]]; then
            V[$_k]="$(_file_value "${_k}")"
            _kept+=("${_k}")
        fi
    done
fi
for _k in "${FLAG_ORDER[@]}"; do V[$_k]="${FLAG[$_k]}"; done

if [[ "${V[FLINK_AI_ARTIFACTS_BUCKET_SOURCE]}" == existing && ( -z "${V[FLINK_AI_ARTIFACTS_S3_BUCKET]}" || -z "${V[FLINK_AI_ARTIFACTS_S3_ENDPOINT]}" ) ]]; then
    echo "[WARN] --existing-bucket without --bucket/--endpoint: set FLINK_AI_ARTIFACTS_S3_BUCKET and _S3_ENDPOINT before 1.1_flink_ai_enable.sh." >&2
fi

# _block <shown|real> - the block text; "shown" replaces every key with (set)/(empty).
_block() {
    local how="$1" k
    typeset -A O
    for k in "${(@k)V}"; do O[$k]="${V[$k]}"; done
    if [[ "${how}" == shown ]]; then
        for k in "${SECRET_NAMES[@]}"; do O[$k]="$(_shown "${k}" "${V[$k]}")"; done
    fi
    cat <<EOF
${BEGIN_MARKER}
# Written by install_confluent_platform_flink_addon/flink_ai_addon/0_flink_ai_prepare_template_config.sh.
# NOT replaced on re-runs (edits here survive); --rewrite resets it. See flink_ai_addon/README.md.
#
# Flink AI on Confluent Manager for Apache Flink 2.5+: AI_FORECAST / AI_DETECT_ANOMALIES
# (cp-flink-models model servers + the UDF jar as a CMF artifact, called from a Flink 2.3
# compute pool) and LLM inference (CREATE MODEL ... WITH ('provider'='openai') / ML_PREDICT).
# 1.1_flink_ai_enable.sh sets it up, utility_scripts_confluent_flink_ai/x.0_flink_ai_disable.sh removes it.

# ---- Switches -------------------------------------------------------------------
# Master switch. 1.1_flink_ai_enable.sh saves true, x.0_flink_ai_disable.sh saves false.
export FLINK_AI_ENABLED="${O[FLINK_AI_ENABLED]}"
# true = full_installprocess-confluent_flink.sh runs the Flink AI chain (step "ai").
export FLINK_AI_CHAIN="${O[FLINK_AI_CHAIN]}"
# Flink 2.3 SHARED compute pool the AI statements run on (made by x.5_flink_compute_pool.sh).
export FLINK_AI_COMPUTE_POOL="${O[FLINK_AI_COMPUTE_POOL]}"

# ---- Time-series model servers (cp-flink-models) ----------------------------------
# One model server per model: ttm, flowstate, patchtst (comma list). x86 nodes need AVX2.
export FLINK_AI_MODELS="${O[FLINK_AI_MODELS]}"
# Empty = the version catalog's image (flink/ai_models_image).
export FLINK_AI_MODELS_IMAGE="${O[FLINK_AI_MODELS_IMAGE]}"
export FLINK_AI_MODEL_REPLICAS="${O[FLINK_AI_MODEL_REPLICAS]}"
# Docs sizing; the server runs one thread per CPU of the limit.
export FLINK_AI_MODEL_CPU_REQUEST="${O[FLINK_AI_MODEL_CPU_REQUEST]}"
export FLINK_AI_MODEL_CPU_LIMIT="${O[FLINK_AI_MODEL_CPU_LIMIT]}"
export FLINK_AI_MODEL_MEM_REQUEST="${O[FLINK_AI_MODEL_MEM_REQUEST]}"
export FLINK_AI_MODEL_MEM_LIMIT="${O[FLINK_AI_MODEL_MEM_LIMIT]}"
# PVC per model for the Hugging Face download cache; "" = emptyDir (re-download on every start).
export FLINK_AI_MODEL_CACHE_SIZE="${O[FLINK_AI_MODEL_CACHE_SIZE]}"
# Empty = the cluster's default StorageClass.
export FLINK_AI_MODEL_CACHE_STORAGE_CLASS="${O[FLINK_AI_MODEL_CACHE_STORAGE_CLASS]}"
# true = only pods of the Flink namespace may call the model servers (they have no auth).
export FLINK_AI_NETWORK_POLICY="${O[FLINK_AI_NETWORK_POLICY]}"

# ---- AI functions (UDF jar as a CMF artifact) ---------------------------------------
# true = upload the jar and CREATE FUNCTION AI_FORECAST / AI_DETECT_ANOMALIES.
export FLINK_AI_FUNCTIONS="${O[FLINK_AI_FUNCTIONS]}"
# Maven coordinates; empty = the version catalog's (flink/ai_functions_jar).
export FLINK_AI_FUNCTIONS_JAR="${O[FLINK_AI_FUNCTIONS_JAR]}"
# Air gap: a local copy of the jar instead of the download.
export FLINK_AI_FUNCTIONS_JAR_FILE="${O[FLINK_AI_FUNCTIONS_JAR_FILE]}"
export FLINK_AI_ARTIFACT_NAME="${O[FLINK_AI_ARTIFACT_NAME]}"
# Compile workers (cmf.statementService.workers.count) - only they load artifacts.
export FLINK_AI_COMPILE_WORKERS="${O[FLINK_AI_COMPILE_WORKERS]}"

# ---- CMF artifact storage (S3) --------------------------------------------------------
# obc = an ODF NooBaa ObjectBucketClaim in the Flink namespace | existing = your bucket.
export FLINK_AI_ARTIFACTS_BUCKET_SOURCE="${O[FLINK_AI_ARTIFACTS_BUCKET_SOURCE]}"
export FLINK_AI_ARTIFACTS_OBC_NAME="${O[FLINK_AI_ARTIFACTS_OBC_NAME]}"
# obc: filled in by 1.1_flink_ai_enable.sh; existing: required.
export FLINK_AI_ARTIFACTS_S3_BUCKET="${O[FLINK_AI_ARTIFACTS_S3_BUCKET]}"
export FLINK_AI_ARTIFACTS_S3_ENDPOINT="${O[FLINK_AI_ARTIFACTS_S3_ENDPOINT]}"
# existing only. Keep this file private.
export FLINK_AI_ARTIFACTS_S3_ACCESS_KEY="${O[FLINK_AI_ARTIFACTS_S3_ACCESS_KEY]}"
export FLINK_AI_ARTIFACTS_S3_SECRET_KEY="${O[FLINK_AI_ARTIFACTS_S3_SECRET_KEY]}"
# Secret with AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY; empty = the claim's (obc) or cmf-artifacts-s3 (existing).
export FLINK_AI_ARTIFACTS_SECRET="${O[FLINK_AI_ARTIFACTS_SECRET]}"

# ---- LLM inference (CREATE MODEL / ML_PREDICT, provider openai) -----------------------
export FLINK_AI_LLM_ENABLED="${O[FLINK_AI_LLM_ENABLED]}"
# cmf.sql.models.allowedEndpoints: base URLs models may call (CMF refuses to start on a bad entry).
export FLINK_AI_LLM_ALLOWED_ENDPOINTS="${O[FLINK_AI_LLM_ALLOWED_ENDPOINTS]}"
# Optional seed model the enable step creates (x.1_flink_ai_llm_model.sh --create).
export FLINK_AI_LLM_MODEL_NAME="${O[FLINK_AI_LLM_MODEL_NAME]}"
# Full URL ending chat/completions or embeddings.
export FLINK_AI_LLM_ENDPOINT="${O[FLINK_AI_LLM_ENDPOINT]}"
export FLINK_AI_LLM_MODEL="${O[FLINK_AI_LLM_MODEL]}"
# May be a dummy for an unauthenticated endpoint. Keep this file private.
export FLINK_AI_LLM_API_KEY="${O[FLINK_AI_LLM_API_KEY]}"
export FLINK_AI_LLM_SYSTEM_PROMPT="${O[FLINK_AI_LLM_SYSTEM_PROMPT]}"
${END_MARKER}
EOF
}

_summary() {
    local k note
    for k in FLINK_AI_ENABLED FLINK_AI_CHAIN FLINK_AI_MODELS FLINK_AI_COMPUTE_POOL FLINK_AI_ARTIFACTS_BUCKET_SOURCE \
             FLINK_AI_FUNCTIONS FLINK_AI_LLM_ENABLED FLINK_AI_LLM_MODEL_NAME "${SECRET_NAMES[@]}"; do
        note=""
        (( ${_kept[(Ie)$k]} )) && note=" (kept)"
        printf '  %-40s %s\n' "${k}" "$(_shown "${k}" "${V[$k]}")${note}"
    done
}

if ${DRY_RUN}; then
    if _block_present; then
        echo "[INFO] --dry-run: the block in ${VARS_FILE##*/} would be replaced with (key values not shown):"
    else
        echo "[INFO] --dry-run: this block would be appended to ${VARS_FILE##*/} (key values not shown):"
    fi
    echo ""
    _block shown
    exit 0
fi

# ------------------------------------------------------------------------------
# Write: replace the block in place, or append it. Both keep the file's mode.
# ------------------------------------------------------------------------------
cp -p "${VARS_FILE}" "${VARS_FILE}.bak"
chmod go-rwx "${VARS_FILE}.bak" 2>/dev/null || true
_tmpdir="$(mktemp -d "${TMPDIR:-/tmp}/flink-ai-gen.XXXXXX")"
chmod 700 "${_tmpdir}"
{
    ( umask 077; _block real > "${_tmpdir}/block" )
    _how="$(python3 - "${VARS_FILE}" "${_tmpdir}/block" "${BEGIN_MARKER}" "${END_MARKER}" <<'PY'
import re, sys

vars_path, block_path, begin, end = sys.argv[1:5]
text = open(vars_path).read()
block = open(block_path).read().rstrip("\n")
pattern = re.compile(r"^" + re.escape(begin) + r"$.*?^" + re.escape(end) + r"$", re.DOTALL | re.M)
if pattern.search(text):
    text = pattern.sub(lambda _: block, text, count=1)
    how = "replaced"
else:
    text = text.rstrip("\n") + "\n\n" + block + "\n"
    how = "appended"
with open(vars_path, "w") as fh:
    fh.write(text)
print(how)
PY
)"
} always {
    rm -rf "${_tmpdir}"
}

if ! zsh -n "${VARS_FILE}" 2>/dev/null; then
    echo "[ERROR] Rewritten ${VARS_FILE##*/} is not valid shell - restoring the backup." >&2
    cat "${VARS_FILE}.bak" > "${VARS_FILE}"
    exit 1
fi

echo "[INFO] Flink AI block ${_how} in ${VARS_FILE##*/} (backup: ${VARS_FILE##*/}.bak)"
_summary
echo ""
echo "[INFO] Next: flink_ai_addon/1.0_flink_ai_preflight.sh"
mcm_generator_register "${VARS_FILE}"
