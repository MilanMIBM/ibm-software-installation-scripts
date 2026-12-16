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
# Flink AI add-on - LLM models (CREATE MODEL / ML_PREDICT, provider openai)
# ------------------------------------------------------------------------------
# Manages models of any OpenAI-compatible endpoint in the environment catalog
# (_env_<FLINK_ENVIRONMENT>.default), run on the Flink 2.3 pool FLINK_AI_COMPUTE_POOL.
#
#   --create NAME --endpoint URL --model ID [--api-key-file F | --api-key-env VAR]
#            [--system-prompt TEXT]
#       1. the endpoint's base URL must be in FLINK_AI_LLM_ALLOWED_ENDPOINTS
#          (cmf.sql.models.allowedEndpoints); when it is not, it is added, saved
#          with FLINK_AI_LLM_ENABLED=true and ../../1.1_flink_install.sh re-run
#          (CMF restarts)
#       2. CMF Secret + EnvironmentSecretMapping <name>-credentials holding the
#          endpoint and the API key (the key is read from the file or variable,
#          default FLINK_AI_LLM_API_KEY; never on argv, a 0600 temp file only)
#       3. CREATE MODEL NAME INPUT (prompt STRING) OUTPUT (response STRING)
#          WITH ('provider'='openai', 'credentials-secret-id'=..., 'model'=...)
#          (a model this script made before is dropped first)
#   --delete NAME            DROP MODEL, its statements, secret mapping and secret
#   --list                   SHOW MODELS (and this script's model statements)
#   --test NAME [--prompt T] CREATE VIEW flink_ai_llm_test_NAME over VALUES (T), then
#                            SELECT * FROM ML_PREDICT(TABLE <view>, MODEL NAME,
#                            DESCRIPTOR(prompt)) - prints the response, drops the view
#
#   --yes      no confirmation before a CMF restart (allow-list change)
#   --dry-run  print what would happen, change nothing (no CMF connection)
#
# Exit status: 0 ok, 1 error, 2 blocked.
# ==============================================================================

ACTION="" NAME="" ENDPOINT="" MODEL="" KEY_FILE="" KEY_ENV="FLINK_AI_LLM_API_KEY" PROMPT_SYS="" PROMPT=""
ASSUME_YES=false DRY_RUN=false
_act() { [[ -z "${ACTION}" ]] || { echo "[ERROR] Pick one of --create, --delete, --list, --test." >&2; exit 1; }; ACTION="$1"; }
while (( $# > 0 )); do
    case "$1" in
        --create)        h_need_value "$1" "${2:-}"; _act create; NAME="$2"; shift 2 ;;
        --delete)        h_need_value "$1" "${2:-}"; _act delete; NAME="$2"; shift 2 ;;
        --test)          h_need_value "$1" "${2:-}"; _act test; NAME="$2"; shift 2 ;;
        --list)          _act list; shift ;;
        --endpoint)      h_need_value "$1" "${2:-}"; ENDPOINT="$2"; shift 2 ;;
        --model)         h_need_value "$1" "${2:-}"; MODEL="$2"; shift 2 ;;
        --api-key-file)  h_need_value "$1" "${2:-}"; KEY_FILE="$2"; shift 2 ;;
        --api-key-env)   h_need_value "$1" "${2:-}"; KEY_ENV="$2"; shift 2 ;;
        --system-prompt) (( $# >= 2 )) || { echo "[ERROR] --system-prompt requires a value." >&2; exit 1; }; PROMPT_SYS="$2"; shift 2 ;;
        --prompt)        (( $# >= 2 )) || { echo "[ERROR] --prompt requires a value." >&2; exit 1; }; PROMPT="$2"; shift 2 ;;
        --yes|-y)        ASSUME_YES=true; shift ;;
        --dry-run)       DRY_RUN=true; shift ;;
        -h|--help)       fai_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done
[[ -n "${ACTION}" ]] || { echo "[ERROR] Pick one of --create, --delete, --list, --test (see --help)." >&2; exit 1; }

fai_require_helpers
flink_ai_configured || { echo "[ERROR] Flink AI is not configured (no Flink AI block in confluent_vars.sh) - run ../0_flink_ai_prepare_template_config.sh." >&2; exit 1; }
fai_defaults
eval "${OC_LOGIN:-true}"

if [[ -n "${NAME}" && ! "${NAME}" =~ '^[A-Za-z][A-Za-z0-9_]{0,63}$' ]]; then
    echo "[ERROR] Model name '${NAME}' must be a SQL identifier ([A-Za-z][A-Za-z0-9_]*)." >&2
    exit 1
fi
_sid=""
[[ -n "${NAME}" ]] && _sid="$(flink_ai_python "${FLINK_AI_PY}" llm-secret-id "${NAME}")"
_s_create="$(fai_stmt_name "llm-${NAME}")" _s_drop="$(fai_stmt_name "llm-drop-${NAME}")" _s_test="$(fai_stmt_name "llm-test-${NAME}")"

_connect() { ${DRY_RUN} && return 0; fai_cmf || exit 1; }

# _cmf_obj <create|update|delete> <secret|secret-mapping> <file|name> - CLI call (DRY_RUN aware).
_tmpdir=""
_cleanup() { [[ -n "${_tmpdir}" ]] && rm -rf "${_tmpdir}"; _tmpdir=""; }

# ==============================================================================
case "${ACTION}" in
create)
    [[ -n "${ENDPOINT}" && -n "${MODEL}" ]] || { echo "[ERROR] --create needs --endpoint and --model." >&2; exit 1; }
    # The CMF allow list is only rendered while the add-on is on (flink_ai_cmf_values returns 3 otherwise).
    flink_ai_enabled || { echo "[BLOCKED] Flink AI is not enabled (FLINK_AI_ENABLED is not true) - CMF would not get the allow list. Run ../1.1_flink_ai_enable.sh first." >&2; exit 1; }
    _entry="$(flink_ai_python "${FLINK_AI_PY}" allowed-endpoint "${ENDPOINT}")" \
        || { echo "[ERROR] --endpoint must be an http(s) URL ending with chat/completions or embeddings." >&2; exit 1; }
    _key=""
    if [[ -n "${KEY_FILE}" ]]; then
        [[ -r "${KEY_FILE}" ]] || { echo "[ERROR] --api-key-file ${KEY_FILE} is not readable." >&2; exit 1; }
        _key="$(<"${KEY_FILE}")"
        _key="${_key//[$'\r\n']/}"
    else
        _key="${(P)KEY_ENV:-}"
    fi
    [[ -n "${_key}" ]] || { echo "[ERROR] No API key (--api-key-file, or the variable ${KEY_ENV}); use a dummy value for an unauthenticated endpoint." >&2; exit 1; }

    echo "[1/3] Allowed endpoint ${_entry}"
    if flink_ai_llm_enabled && flink_ai_python "${FLINK_AI_PY}" endpoint-allowed "${ENDPOINT}" "${FLINK_AI_LLM_ALLOWED_ENDPOINTS}"; then
        echo "[OK] Already allowed by FLINK_AI_LLM_ALLOWED_ENDPOINTS."
    else
        _list="${FLINK_AI_LLM_ALLOWED_ENDPOINTS}"
        flink_ai_python "${FLINK_AI_PY}" endpoint-allowed "${ENDPOINT}" "${_list}" || _list="${_list:+${_list},}${_entry}"
        if ! ${DRY_RUN} && ! ${ASSUME_YES}; then
            printf 'CMF restarts to allow %s. Continue? [y/N] ' "${_entry}"
            read -r _ans || true
            [[ "${_ans}" == (y|Y|yes|YES) ]] || { echo "[INFO] Aborted - nothing changed."; exit 1; }
        fi
        fai_persist FLINK_AI_LLM_ALLOWED_ENDPOINTS "${_list}" || exit 1
        fai_persist FLINK_AI_LLM_ENABLED true || exit 1
        fai_rerun_flink_install || { echo "[ERROR] ../../1.1_flink_install.sh failed - the allow list is not applied." >&2; exit 1; }
    fi

    _connect
    echo "[2/3] CMF Secret + EnvironmentSecretMapping ${_sid}"
    if ${DRY_RUN}; then
        echo "  [DRY-RUN] confluent flink secret create|update <0600 temp file: endpoint + api-key> (key not shown)"
        echo "  [DRY-RUN] confluent flink secret-mapping create <${_sid} -> ${_sid}> --environment ${FLINK_ENVIRONMENT}"
    else
        _tmpdir="$(mktemp -d "${TMPDIR:-/tmp}/flink-ai-llm.XXXXXX")"
        chmod 700 "${_tmpdir}"
        {
            ( umask 077; export _FAI_LLM_KEY="${_key}"
              flink_ai_python "${FLINK_AI_PY}" llm-secret --name "${NAME}" --endpoint "${ENDPOINT}" --key-env _FAI_LLM_KEY \
                  > "${_tmpdir}/secret.json" ) || exit 1
            if confluent flink secret describe "${_sid}" --url "${CMF_URL}" &>/dev/null; then
                confluent flink secret update "${_tmpdir}/secret.json" --url "${CMF_URL}" >/dev/null 2>&1 \
                    || { echo "[ERROR] CMF refused the secret update for ${_sid}." >&2; exit 1; }
            else
                confluent flink secret create "${_tmpdir}/secret.json" --url "${CMF_URL}" >/dev/null 2>&1 \
                    || { echo "[ERROR] CMF refused secret ${_sid}." >&2; exit 1; }
            fi
            rm -f "${_tmpdir}/secret.json"
            flink_ai_python "${FLINK_AI_PY}" llm-secret-mapping --name "${NAME}" > "${_tmpdir}/mapping.json"
            if ! confluent flink secret-mapping describe "${_sid}" --environment "${FLINK_ENVIRONMENT}" --url "${CMF_URL}" &>/dev/null; then
                confluent flink secret-mapping create "${_tmpdir}/mapping.json" --environment "${FLINK_ENVIRONMENT}" \
                    --url "${CMF_URL}" >/dev/null 2>&1 \
                    || { echo "[ERROR] CMF refused secret mapping ${_sid}." >&2; exit 1; }
            fi
        } always {
            _cleanup
        }
        echo "[OK] Secret ${_sid} (endpoint + api-key, values not shown) mapped into ${FLINK_ENVIRONMENT}."
    fi
    unset _key

    echo "[3/3] CREATE MODEL ${NAME}"
    if ! ${DRY_RUN} && [[ -n "$(fai_stmt_phase "${_s_create}")" ]]; then
        echo "  ${NAME} was created by this script before - dropping it first."
        fai_stmt_run "${_s_drop}" "$(flink_ai_python "${FLINK_AI_PY}" sql drop-model --name "${NAME}")" COMPLETED 180 \
            || echo "[WARN] DROP MODEL ${NAME} did not complete (${REPLY}) - CREATE MODEL may say it exists." >&2
        fai_stmt_delete "${_s_drop}"
    fi
    _sql="$(_FAI_PROMPT="${PROMPT_SYS}" flink_ai_python "${FLINK_AI_PY}" sql create-model --name "${NAME}" --model "${MODEL}" \
        --secret-id "${_sid}" --system-prompt-env _FAI_PROMPT)" || exit 1
    fai_stmt_run "${_s_create}" "${_sql}" COMPLETED 180 \
        || { echo "[ERROR] CREATE MODEL ${NAME} did not complete (${REPLY})." >&2; exit 1; }
    echo "[OK] Model ${NAME} -> ${MODEL} at ${ENDPOINT}. Try: $0:t --test ${NAME}"
    ;;
delete)
    _connect
    echo "[1/2] DROP MODEL ${NAME}"
    fai_stmt_run "${_s_drop}" "$(flink_ai_python "${FLINK_AI_PY}" sql drop-model --name "${NAME}")" COMPLETED 180 \
        || echo "[WARN] DROP MODEL ${NAME} did not complete (${REPLY}) - it may not exist." >&2
    for _s in "${_s_drop}" "${_s_create}" "${_s_test}"; do fai_stmt_delete "${_s}"; done
    echo "[2/2] Secret mapping + secret ${_sid}"
    cf_dry_run --ignore-errors confluent flink secret-mapping delete "${_sid}" --environment "${FLINK_ENVIRONMENT}" --url "${CMF_URL:-}" --force
    cf_dry_run --ignore-errors confluent flink secret delete "${_sid}" --url "${CMF_URL:-}" --force
    echo "[OK] Model ${NAME} removed (the allow list is kept)."
    ;;
list)
    _connect
    _s_show="$(fai_stmt_name llm-show-models)"
    if fai_stmt_run "${_s_show}" "$(flink_ai_python "${FLINK_AI_PY}" sql show-models)" "RUNNING|COMPLETED" 120; then
        ${DRY_RUN} || { echo "  Models in _env_${FLINK_ENVIRONMENT}.default:"; fai_stmt_results "${_s_show}" 100; }
    fi
    fai_stmt_delete "${_s_show}"
    if ! ${DRY_RUN}; then
        echo "  Created by this script (statements ${FAI_STMT_PREFIX}-llm-*):"
        confluent flink statement list --environment "${FLINK_ENVIRONMENT}" --url "${CMF_URL}" -o json 2>/dev/null \
            | fai_json '"\n".join("    " + s["metadata"]["name"][len("flink-ai-llm-"):] + " (" + s.get("status",{}).get("phase","?") + ")" for s in (d if isinstance(d,list) else d.get("items",[])) if s.get("metadata",{}).get("name","").startswith("flink-ai-llm-") and not s["metadata"]["name"].startswith(("flink-ai-llm-drop-","flink-ai-llm-test-","flink-ai-llm-show-")))'
    fi
    ;;
test)
    _connect
    _prompt="${PROMPT:-Answer with one word: is the sky blue?}"
    # ML_PREDICT takes a table name only (TABLE (VALUES ...) does not parse), so the prompt goes into a view.
    _s_view="$(fai_stmt_name "llm-test-view-${NAME}")" _s_dview="$(fai_stmt_name "llm-test-dropview-${NAME}")"
    _drop_view() {
        fai_stmt_delete "${_s_test}"
        fai_stmt_run "${_s_dview}" "$(flink_ai_python "${FLINK_AI_PY}" sql drop-predict-test-view --name "${NAME}")" COMPLETED 120 || true
        fai_stmt_delete "${_s_dview}"
        fai_stmt_delete "${_s_view}"
    }
    fai_stmt_run "${_s_dview}" "$(flink_ai_python "${FLINK_AI_PY}" sql drop-predict-test-view --name "${NAME}")" COMPLETED 120 || true
    fai_stmt_delete "${_s_dview}"
    fai_stmt_run "${_s_view}" "$(flink_ai_python "${FLINK_AI_PY}" sql predict-test-view --name "${NAME}" --prompt "${_prompt}")" \
        COMPLETED 120 || { echo "[ERROR] the test view for ${NAME} was not created (${REPLY})." >&2; _drop_view; exit 1; }
    fai_stmt_run "${_s_test}" "$(flink_ai_python "${FLINK_AI_PY}" sql predict-test --name "${NAME}")" \
        "RUNNING|COMPLETED" 300 || { echo "[ERROR] ML_PREDICT on ${NAME} failed (${REPLY})." >&2; _drop_view; exit 1; }
    if ! ${DRY_RUN}; then
        sleep "${FAI_POLL_INTERVAL}"
        echo "  prompt | response:"
        fai_stmt_results "${_s_test}" 5
    fi
    _drop_view
    echo "[OK] ML_PREDICT ran on ${FLINK_AI_COMPUTE_POOL}."
    ;;
esac
${DRY_RUN} && echo "[INFO] --dry-run complete. Nothing was changed."
exit 0
