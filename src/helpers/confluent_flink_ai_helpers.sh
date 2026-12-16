#!/bin/zsh
# =============================================================================
# confluent_flink_ai_helpers.sh - Flink AI add-on helpers (items 1 + 2 of the
# Confluent add-ons wave 2: AI_FORECAST / AI_DETECT_ANOMALIES and CREATE MODEL)
# -----------------------------------------------------------------------------
# Used by install_confluent_platform_flink_addon/1.1_flink_install.sh, its full
# installer and x.0 uninstall twins, and flink_ai_addon/.
#
#     [[ -f "${_CP4D_REPO_ROOT}/src/helpers/confluent_flink_ai_helpers.sh" ]] \
#         && source "${_CP4D_REPO_ROOT}/src/helpers/confluent_flink_ai_helpers.sh"
#
# Sourcing defines functions only: no output, no cluster call, no other file
# sourced. Contract: .claude/plans/confluent-addons-wave2/README.md section 5.
# The rules and every rendered document live in confluent_flink_ai.py.
#
#   flink_ai_configured                 status 0 when FLINK_AI_ENABLED is set at all
#   flink_ai_enabled                    status 0 when FLINK_AI_ENABLED is true
#   flink_ai_llm_enabled                ... and FLINK_AI_LLM_ENABLED is true
#   flink_ai_python <args...>           the repo venv's python, isolated (-I)
#   flink_ai_py <confluent_flink_ai.py args...>
#                                       the module with only its input vars exported
#                                       (the three secrets only so it can see they are set)
#   flink_ai_check_config               [ERROR]/[WARN] lines; status 1 on any error
#   flink_ai_artifacts_secret           stdout: the Secret CMF + the AI pool read the bucket with
#   flink_ai_values_ready               status 0 when the bucket + endpoint are known
#   flink_ai_cmf_values <out>           writes the CMF values file; status 0 written,
#                                       3 add-on off, 1 error
#   flink_ai_statement_defaults <out>   writes the statementDefaults JSON; 0 written, 3 none
#   flink_ai_model_names                stdout: one model per line (FLINK_AI_MODELS)
#   flink_ai_cmf_cleanup <url> <env>    deletes the UDF artifact through CMF REST (DRY_RUN aware)
#   flink_ai_uninstall_cleanup <ns> [--keep-data] [--dry-run]
#                                       model servers, NetworkPolicy, cache PVCs, the
#                                       derived S3 secret and (without --keep-data) the OBC
# =============================================================================

[[ -n "${_FLINK_AI_HELPERS_LOADED:-}" ]] && return 0
_FLINK_AI_HELPERS_LOADED=1

_FLINK_AI_HELPERS_DIR="${${(%):-%x}:A:h}"
FLINK_AI_PY="${_FLINK_AI_HELPERS_DIR}/confluent_flink_ai.py"
FLINK_AI_MODEL_SELECTOR="app.kubernetes.io/component=flink-ai-model"
FLINK_AI_NETWORK_POLICY_NAME="flink-ai-model-servers"
FLINK_AI_EXISTING_SECRET="cmf-artifacts-s3"

# _flink_ai_true <value> - status 0 for "true" (any case, spaces trimmed).
_flink_ai_true() {
    local v="${1:-}"
    v="${v//[[:space:]]/}"
    [[ "${(L)v}" == true ]]
}

flink_ai_configured() {
    (( ${+FLINK_AI_ENABLED} ))
}

flink_ai_enabled() {
    _flink_ai_true "${FLINK_AI_ENABLED:-}"
}

flink_ai_llm_enabled() {
    flink_ai_enabled && _flink_ai_true "${FLINK_AI_LLM_ENABLED:-false}"
}

flink_ai_python() {
    local venv="${_FLINK_AI_HELPERS_DIR:h:h}/.venv/bin/python"
    if [[ -x "${venv}" ]]; then
        "${venv}" -I "$@"
    else
        python3 -I "$@"
    fi
}

# flink_ai_py <args...> - confluent_flink_ai.py in a subshell that exports only its allowed
# input vars that are set; the secret vars are exported only so the module can tell they are
# set (it reads nothing else of them, and nothing reaches argv or disk).
flink_ai_py() {
    local names
    names="$(flink_ai_python "${FLINK_AI_PY}" list-inputs)" || return 1
    (
        local n
        for n in ${(f)names} FLINK_AI_ARTIFACTS_S3_ACCESS_KEY FLINK_AI_ARTIFACTS_S3_SECRET_KEY FLINK_AI_LLM_API_KEY; do
            (( ${(P)+n} )) && export "${n}"
        done
        flink_ai_python "${FLINK_AI_PY}" "$@"
    )
}

flink_ai_check_config() {
    flink_ai_py check --from-env
}

flink_ai_artifacts_secret() {
    if [[ -n "${FLINK_AI_ARTIFACTS_SECRET:-}" ]]; then
        print -r -- "${FLINK_AI_ARTIFACTS_SECRET}"
    elif [[ "${(L)${FLINK_AI_ARTIFACTS_BUCKET_SOURCE:-obc}}" == existing ]]; then
        print -r -- "${FLINK_AI_EXISTING_SECRET}"
    else
        print -r -- "${FLINK_AI_ARTIFACTS_OBC_NAME:-cmf-artifacts}"
    fi
}

flink_ai_values_ready() {
    [[ -n "${FLINK_AI_ARTIFACTS_S3_BUCKET:-}" && -n "${FLINK_AI_ARTIFACTS_S3_ENDPOINT:-}" ]]
}

flink_ai_cmf_values() {   # <out>
    local out="$1" rc=0
    flink_ai_enabled || return 3
    local -a extra=()
    # The Helm Flink operator path keeps the CMF pod's uid 1001 (anyuid); pin it on the compile worker too.
    if (( ${+functions[cf_flink_is_olm]} )) && ! cf_flink_is_olm; then
        extra=(--pin-worker-uid)
    fi
    flink_ai_py cmf-values --from-env --out "${out}" --secret "$(flink_ai_artifacts_secret)" "${extra[@]}" >/dev/null || rc=$?
    return "${rc}"
}

flink_ai_statement_defaults() {   # <out>
    local rc=0
    flink_ai_py statement-defaults --from-env --out "$1" >/dev/null || rc=$?
    return "${rc}"
}

# flink_ai_cmf_sync_statement_defaults <cmf-url> <env> <workdir> - cfk resource mode only: CFK 3.4.1
# does not pass FlinkEnvironment.spec.statementDefaults on to CMF (live itz-bqahlr), so the
# ai.models.* defaults are merged into the CMF environment over REST (GET, merge, POST). With the
# add-on disabled the ai.models.* keys are removed. Status 0 when in sync or updated.
flink_ai_cmf_sync_statement_defaults() {
    local url="$1" env="$2" dir="$3" rc=0 code
    local cur="${dir}/cmf-environment-current.json" body="${dir}/cmf-environment-ai-defaults.json"
    curl -sk -f -o "${cur}" "${url}/cmf/api/v1/environments/${env}" || { echo "[WARN] Flink AI: could not read CMF environment ${env}." >&2; return 1; }
    flink_ai_py env-post-body --env-json "${cur}" --out "${body}" --from-env >/dev/null || rc=$?
    if (( rc == 3 )); then
        echo "[INFO] Flink AI: CMF environment ${env} statement defaults already in sync."
        rm -f "${cur}"
        return 0
    fi
    (( rc == 0 )) || { rm -f "${cur}"; return 1; }
    code="$(curl -sk -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' \
        --data-binary @"${body}" "${url}/cmf/api/v1/environments")"
    rm -f "${cur}"
    if [[ "${code}" == 2?? ]]; then
        echo "[INFO] Flink AI: statement defaults written to CMF environment ${env} (REST; CFK does not sync them)."
        return 0
    fi
    echo "[WARN] Flink AI: CMF answered HTTP ${code} writing the statement defaults of ${env}." >&2
    return 1
}

flink_ai_model_names() {
    flink_ai_py model-names
}

# _flink_ai_run <cmd...> - runs it, or prints "  [DRY-RUN] <cmd>" when _FAI_DRY=true; errors ignored.
_flink_ai_run() {
    if [[ "${_FAI_DRY:-false}" == true ]]; then
        print -r -- "  [DRY-RUN] $*"
    else
        "$@" >/dev/null 2>&1 || true
    fi
}

flink_ai_cmf_cleanup() {   # <cmf-url> <environment> [--dry-run]
    local url="$1" env="$2" _FAI_DRY="${DRY_RUN:-false}"
    [[ "${3:-}" == --dry-run ]] && _FAI_DRY=true
    [[ -n "${url}" && -n "${env}" ]] || return 0
    local art="${FLINK_AI_ARTIFACT_NAME:-ai-functions.jar}"
    print -r -- "  Flink AI: UDF artifact ${art} in ${env}"
    _flink_ai_run curl -s -X DELETE "${url}/cmf/api/v1/environments/${env}/artifacts/${art}" -o /dev/null
    return 0
}

flink_ai_uninstall_cleanup() {   # <ns> [--keep-data] [--dry-run]
    local ns="$1" keep_data=false _FAI_DRY="${DRY_RUN:-false}"
    shift || true
    while (( $# )); do
        case "$1" in
            --keep-data) keep_data=true ;;
            --dry-run)   _FAI_DRY=true ;;
        esac
        shift
    done
    [[ -n "${ns}" ]] || return 0
    print -r -- "[INFO] Flink AI: removing the model servers from '${ns}'..."
    _flink_ai_run oc delete deployment,service -n "${ns}" -l "${FLINK_AI_MODEL_SELECTOR}" --ignore-not-found
    _flink_ai_run oc delete networkpolicy "${FLINK_AI_NETWORK_POLICY_NAME}" -n "${ns}" --ignore-not-found
    if ${keep_data}; then
        print -r -- "[INFO] Flink AI: --keep-data - model cache PVCs and the artifact bucket stay."
        return 0
    fi
    _flink_ai_run oc delete pvc -n "${ns}" -l "${FLINK_AI_MODEL_SELECTOR}" --ignore-not-found
    if [[ "${(L)${FLINK_AI_ARTIFACTS_BUCKET_SOURCE:-obc}}" == existing ]]; then
        # Only the Secret the add-on derived from the keys; a user-named FLINK_AI_ARTIFACTS_SECRET is theirs.
        [[ -z "${FLINK_AI_ARTIFACTS_SECRET:-}" ]] \
            && _flink_ai_run oc delete secret "${FLINK_AI_EXISTING_SECRET}" -n "${ns}" --ignore-not-found
    else
        # reclaimPolicy Delete: the bucket and every artifact in it go with the claim.
        _flink_ai_run oc delete objectbucketclaim "${FLINK_AI_ARTIFACTS_OBC_NAME:-cmf-artifacts}" -n "${ns}" --ignore-not-found
    fi
    return 0
}
