#!/bin/zsh
# ==============================================================================
# flink_ai_scripts_lib.sh - functions shared by the scripts in flink_ai_addon/
# (sourced, never executed)
# ------------------------------------------------------------------------------
# Loaded after env_bootstrap.sh, common_helpers.sh, confluent_helpers.sh and
# confluent_flink_ai_helpers.sh. Only what more than one script of this folder
# needs: the vars file, CMF statements / artifacts through the confluent CLI and
# CMF REST, the model servers, the 1.1_flink_install.sh re-run and the bucket.
# Nothing runs on source.
#
# CONTRACT-DEVIATION (section 5.3 lists the files of the folder): this library is
# an extra file, as cpc_scripts_lib.sh is for the CPC add-on.
# ==============================================================================

[[ -n "${_FAIL_LOADED:-}" ]] && return 0
_FAIL_LOADED=1

FAI_DIR="${${(%):-%x}:A:h}"
FAI_FLINK_DIR="${FAI_DIR:h}"
FAI_FLINK_UTIL_DIR="${FAI_FLINK_DIR}/utility_scripts_confluent_flink"
FAI_POOL_SCRIPT="${FAI_FLINK_UTIL_DIR}/x.5_flink_compute_pool.sh"
FAI_STMT_PREFIX="flink-ai"
: "${FAI_POLL_INTERVAL:=${CFO_POLL_INTERVAL:-5}}"
[[ "${FAI_POLL_INTERVAL}" == <-> ]] && (( FAI_POLL_INTERVAL > 0 )) || FAI_POLL_INTERVAL=5

# fai_usage <script> - the header block between the first two "# ====" lines.
fai_usage() {
    awk '/^# =+$/ { n++; next } n == 1' "$1" | sed 's/^# \{0,1\}//'
}

fai_require_helpers() {
    if ! (( ${+functions[flink_ai_enabled]} )); then
        print -r -- "[ERROR] src/helpers/confluent_flink_ai_helpers.sh is missing or did not load - cannot continue." >&2
        exit 1
    fi
}

# fai_defaults - the section 5.1 defaults for every Flink AI variable that is unset (never the secrets).
fai_defaults() {
    : "${FLINK_AI_CHAIN:=true}"
    : "${FLINK_AI_COMPUTE_POOL:=cp-pool-ai}"
    : "${FLINK_AI_MODELS:=ttm}"
    : "${FLINK_AI_MODEL_REPLICAS:=1}"
    : "${FLINK_AI_FUNCTIONS:=true}"
    : "${FLINK_AI_ARTIFACT_NAME:=ai-functions.jar}"
    : "${FLINK_AI_ARTIFACTS_BUCKET_SOURCE:=obc}"
    : "${FLINK_AI_ARTIFACTS_OBC_NAME:=cmf-artifacts}"
    : "${FLINK_AI_ARTIFACTS_S3_BUCKET:=}"
    : "${FLINK_AI_ARTIFACTS_S3_ENDPOINT:=}"
    : "${FLINK_AI_COMPILE_WORKERS:=1}"
    : "${FLINK_AI_NETWORK_POLICY:=true}"
    : "${FLINK_AI_LLM_ENABLED:=false}"
    : "${FLINK_AI_LLM_ALLOWED_ENDPOINTS:=}"
    : "${FLINK_AI_LLM_MODEL_NAME:=}"
    : "${FLINK_ENVIRONMENT:=cp-env}"
    : "${FLINK_CMF_RELEASE_NAME:=cmf}"
    : "${FLINK_CMF_SERVICE:=cmf-service}"
    : "${FLINK_CMF_PORT:=80}"
    : "${FLINK_AI_OBC_STORAGE_CLASS:=openshift-storage.noobaa.io}"
}

fai_true() { [[ "${(L)${1//[[:space:]]/}}" == true ]]; }

# fai_seconds <600s|10m|600> - whole seconds.
fai_seconds() {
    local v="${1:-600}"
    case "${v}" in
        <->)   print -r -- "${v}" ;;
        <->s)  print -r -- "${v%s}" ;;
        <->m)  print -r -- $(( ${v%m} * 60 )) ;;
        *)     print -r -- 600 ;;
    esac
}

# fai_vars_file - REPLY = the confluent_vars.sh this run loaded, else the flat default path.
fai_vars_file() {
    REPLY="${ENV_TARGET_FILE:-}"
    if [[ -z "${REPLY}" || ! -f "${REPLY}" ]]; then
        REPLY="${CONFIGS_ROOT:-${_CP4D_REPO_ROOT}/configs}/confluent_platform_config/confluent_vars.sh"
    fi
}

# fai_file_value <file> <NAME> - the value of `export NAME=...` (last line wins), empty when absent.
fai_file_value() {
    local line
    line="$(grep -E "^export $2=" "$1" 2>/dev/null | tail -1)" || true
    line="${line#export $2=}"
    case "${line}" in
        \"*) line="${line#\"}"; line="${line%%\"*}" ;;
        \'*) line="${line#\'}"; line="${line%%\'*}" ;;
        *)   line="${line%%[[:space:]]*}" ;;
    esac
    print -r -- "${line}"
}

# fai_persist <NAME> <value> - save into the vars file (cf_persist_var) and export for this run.
# DRY_RUN=true: report only. Never used for a secret.
fai_persist() {
    local name="$1" value="$2" file
    fai_vars_file; file="${REPLY}"
    if [[ "${DRY_RUN:-false}" == true ]]; then
        print -r -- "  [DRY-RUN] save ${name}=\"${value}\" to ${file##*/}"
    elif [[ "$(fai_file_value "${file}" "${name}")" == "${value}" ]] && grep -qE "^export ${name}=" "${file}" 2>/dev/null; then
        print -r -- "[INFO] ${name}=${value} already saved in ${file##*/}."
    elif [[ -f "${file}" ]]; then
        cf_persist_var "${file}" "${name}" "${value}" || return 1
    else
        print -r -- "[WARN] No vars file to save ${name} into (${file}); it applies to this run only." >&2
    fi
    typeset -gx "${name}=${value}"
}

# fai_ver_ge <a> <b> - status 0 when dotted version a >= b (non-numeric suffixes ignored).
fai_ver_ge() {
    local -a a b
    a=(${(s:.:)${1%%[^0-9.]*}}) b=(${(s:.:)${2%%[^0-9.]*}})
    local i x y
    for i in 1 2 3; do
        x="${a[$i]:-0}" y="${b[$i]:-0}"
        [[ "${x}" == <-> ]] || x=0
        [[ "${y}" == <-> ]] || y=0
        (( x > y )) && return 0
        (( x < y )) && return 1
    done
    return 0
}

fai_typed_confirm() {
    local reply=""
    printf '%s\nType %s to continue: ' "$2" "$1"
    read -r reply || true
    [[ "${reply}" == "$1" ]]
}

# fai_json <python expression over d> - stdin JSON -> the expression's value (empty on any error).
fai_json() {
    flink_ai_python -c 'import json,sys
try:
    d=json.load(sys.stdin)
    v=eval(sys.argv[1], {"d": d})
    print("" if v is None else (json.dumps(v) if isinstance(v,(dict,list)) else v))
except Exception:
    print("")' "$1" 2>/dev/null || true
}

# fai_stmt_name <suffix> - a CMF statement name of this add-on (lower case, "-" for "_").
fai_stmt_name() {
    local s="${(L)1//_/-}"
    print -r -- "${FAI_STMT_PREFIX}-${s}"
}

# ------------------------------------------------------------------------------
# CMF
# ------------------------------------------------------------------------------
# fai_cmf - CMF_URL set (route, port-forward or the caller's), confluent CLI present.
fai_cmf() {
    [[ -n "${_FAI_CMF_OK:-}" ]] && return 0
    if ! command -v confluent &>/dev/null; then
        print -r -- "[ERROR] The confluent CLI is not on PATH - CMF statements cannot be created." >&2
        return 1
    fi
    source "${FAI_FLINK_DIR}/flink_cmf_connect.sh"
    cmf_connect || return 1
    _FAI_CMF_OK=1
}

fai_stmt_phase() {   # <name>
    confluent flink statement describe "$1" --environment "${FLINK_ENVIRONMENT}" --url "${CMF_URL}" -o json 2>/dev/null \
        | fai_json 'd.get("status",{}).get("phase","")'
}

fai_stmt_detail() {   # <name>
    confluent flink statement describe "$1" --environment "${FLINK_ENVIRONMENT}" --url "${CMF_URL}" -o json 2>/dev/null \
        | fai_json 'd.get("status",{}).get("detail","")'
}

fai_stmt_delete() {   # <name>
    if [[ "${DRY_RUN:-false}" == true ]]; then
        print -r -- "  [DRY-RUN] confluent flink statement delete $1 --environment ${FLINK_ENVIRONMENT} --force"
        return 0
    fi
    confluent flink statement delete "$1" --environment "${FLINK_ENVIRONMENT}" --url "${CMF_URL}" --force &>/dev/null || true
}

# fai_stmt_run <name> <sql> [<want phases, |-separated> [<timeout s>]] - one statement in the
# environment catalog (_env_<env>.default) on the AI pool; a stale statement of that name is deleted
# first (names are unique per environment). REPLY = the last phase seen. Status 0 when it reached a
# wanted phase (default COMPLETED), 1 otherwise (FAILED or timeout).
fai_stmt_run() {
    local name="$1" sql="$2" want="${3:-COMPLETED}" timeout="${4:-300}" waited=0 phase=""
    REPLY=""
    if [[ "${DRY_RUN:-false}" == true ]]; then
        print -r -- "  [DRY-RUN] confluent flink statement create ${name} --catalog _env_${FLINK_ENVIRONMENT} --database default" \
            "--compute-pool ${FLINK_AI_COMPUTE_POOL} --environment ${FLINK_ENVIRONMENT} --sql \"${sql}\""
        REPLY="${want%%|*}"
        return 0
    fi
    fai_stmt_delete "${name}"
    if ! confluent flink statement create "${name}" --sql "${sql}" \
            --catalog "_env_${FLINK_ENVIRONMENT}" --database default \
            --compute-pool "${FLINK_AI_COMPUTE_POOL}" --environment "${FLINK_ENVIRONMENT}" \
            --url "${CMF_URL}" >/dev/null 2>&1; then
        print -r -- "[ERROR] CMF refused statement ${name}." >&2
        REPLY="REFUSED"
        return 1
    fi
    # The CLI exit status says nothing about the outcome: CMF's phase does.
    while (( waited <= timeout )); do
        phase="$(fai_stmt_phase "${name}")"
        [[ "|${want}|" == *"|${phase}|"* ]] && { REPLY="${phase}"; return 0; }
        [[ "${phase}" == (FAILED|FAILING|STOPPED) ]] && break
        sleep "${FAI_POLL_INTERVAL}"
        waited=$(( waited + FAI_POLL_INTERVAL ))
    done
    REPLY="${phase:-unknown}"
    local detail
    detail="$(fai_stmt_detail "${name}")"
    print -r -- "[ERROR] Statement ${name} is ${REPLY}${detail:+: ${detail}}" >&2
    return 1
}

# fai_stmt_results <name> [<max rows>] - prints the rows of an interactive statement.
# UNVERIFIED: CMF REST GET /cmf/api/v1/environments/<env>/statements/<name>/results and its
# {"results": {"data": [{"row": [...]}]}} shape (Confluent Cloud's statement-results shape).
fai_stmt_results() {
    local name="$1" max="${2:-10}"
    curl -s --max-time 30 "${CMF_URL}/cmf/api/v1/environments/${FLINK_ENVIRONMENT}/statements/${name}/results" 2>/dev/null \
        | flink_ai_python -c 'import json,sys
max_rows=int(sys.argv[1])
try:
    d=json.load(sys.stdin)
except Exception:
    print("  (no results returned)"); sys.exit(0)
def rows(node):
    if isinstance(node, dict):
        if "row" in node and isinstance(node["row"], list):
            yield node["row"]
        for v in node.values():
            yield from rows(v)
    elif isinstance(node, list):
        for v in node:
            yield from rows(v)
n=0
for r in rows(d):
    print("  " + " | ".join("" if c is None else str(c) for c in r)); n+=1
    if n>=max_rows: break
if n==0:
    print("  (no rows yet)")' "${max}" 2>/dev/null || print -r -- "  (results could not be read)"
}

# ------------------------------------------------------------------------------
# Re-run of ../1.1_flink_install.sh (CMF values + statement defaults in one code path)
# ------------------------------------------------------------------------------
fai_rerun_flink_install() {
    local install="${FAI_FLINK_DIR}/1.1_flink_install.sh" rc=0
    [[ -f "${install}" ]] || { print -r -- "[ERROR] Not found: ${install}" >&2; return 1; }
    if [[ "${DRY_RUN:-false}" == true ]]; then
        print -r -- "[INFO] --dry-run: running ../1.1_flink_install.sh --skip-operator --no-status --dry-run"
        print -r -- "[NOTE] The dry run saved nothing, and the installer re-reads the vars file, so its preview shows the" \
            "CURRENT saved FLINK_AI_* settings, not the result of this run."
        "${install}" --skip-operator --no-status --dry-run || rc=$?
        (( rc == 0 )) || print -r -- "[WARN] The Flink installer's dry run exited ${rc} - a real run would stop there." >&2
        return 0
    fi
    "${install}" --skip-operator --no-status
}

# ------------------------------------------------------------------------------
# Bucket (CMF artifact storage)
# ------------------------------------------------------------------------------
fai_obc_helpers() {
    (( ${+functions[obc_ensure]} )) && return 0
    local f="${_CP4D_REPO_ROOT}/src/helpers/odf_object_bucket.sh"
    [[ -f "${f}" ]] && source "${f}"
    (( ${+functions[obc_ensure]} )) || {
        print -r -- "[ERROR] src/helpers/odf_object_bucket.sh is missing - the ODF bucket cannot be created." >&2
        return 1
    }
}

# fai_existing_secret <ns> - the Secret with AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY built from
# FLINK_AI_ARTIFACTS_S3_ACCESS_KEY / _SECRET_KEY, applied over stdin (never on argv or disk).
fai_existing_secret() {
    local ns="$1" name
    name="$(flink_ai_artifacts_secret)"
    if [[ -n "${FLINK_AI_ARTIFACTS_SECRET:-}" ]]; then
        if [[ "${DRY_RUN:-false}" == true ]]; then
            print -r -- "  [DRY-RUN] check Secret ${name} in ${ns} (FLINK_AI_ARTIFACTS_SECRET, yours)"
            return 0
        fi
        oc get secret "${name}" -n "${ns}" &>/dev/null \
            || { print -r -- "[ERROR] FLINK_AI_ARTIFACTS_SECRET=${name} does not exist in ${ns}." >&2; return 1; }
        print -r -- "[OK] Secret ${name} (FLINK_AI_ARTIFACTS_SECRET) present."
        return 0
    fi
    if [[ -z "${FLINK_AI_ARTIFACTS_S3_ACCESS_KEY:-}" || -z "${FLINK_AI_ARTIFACTS_S3_SECRET_KEY:-}" ]]; then
        print -r -- "[ERROR] FLINK_AI_ARTIFACTS_S3_ACCESS_KEY / _SECRET_KEY are empty (existing bucket source)." >&2
        return 1
    fi
    if [[ "${DRY_RUN:-false}" == true ]]; then
        print -r -- "  [DRY-RUN] oc apply Secret ${name} -n ${ns} (AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY from the config, over stdin)"
        return 0
    fi
    _FAI_AK="${FLINK_AI_ARTIFACTS_S3_ACCESS_KEY}" _FAI_SK="${FLINK_AI_ARTIFACTS_S3_SECRET_KEY}" \
    flink_ai_python -c 'import json,os,sys
print(json.dumps({"apiVersion":"v1","kind":"Secret","type":"Opaque",
  "metadata":{"name":sys.argv[1],"namespace":sys.argv[2],
              "labels":{"app.kubernetes.io/part-of":"confluent-flink","confluent.ibm-scripts/addon":"flink-ai"}},
  "stringData":{"AWS_ACCESS_KEY_ID":os.environ["_FAI_AK"],"AWS_SECRET_ACCESS_KEY":os.environ["_FAI_SK"]}}))' \
        "${name}" "${ns}" | oc apply -f - >/dev/null \
        || { print -r -- "[ERROR] Could not apply Secret ${name} in ${ns}." >&2; return 1; }
    print -r -- "[OK] Secret ${name} applied (keys not shown)."
}

# fai_bucket <ns> - obc: ObjectBucketClaim (Bound) + persist bucket/endpoint; existing: the Secret.
fai_bucket() {
    local ns="$1"
    if [[ "${(L)FLINK_AI_ARTIFACTS_BUCKET_SOURCE}" == existing ]]; then
        print -r -- "[INFO] Existing bucket ${FLINK_AI_ARTIFACTS_S3_BUCKET:-?} at ${FLINK_AI_ARTIFACTS_S3_ENDPOINT:-?}."
        fai_existing_secret "${ns}"
        return
    fi
    fai_obc_helpers || return 1
    local -a dry=()
    [[ "${DRY_RUN:-false}" == true ]] && dry=(--dry-run)
    OBC_ADDON_LABEL=flink-ai obc_ensure "${ns}" "${FLINK_AI_ARTIFACTS_OBC_NAME}" \
        --storage-class "${FLINK_AI_OBC_STORAGE_CLASS}" "${dry[@]}" \
        || { print -r -- "[ERROR] ObjectBucketClaim ${FLINK_AI_ARTIFACTS_OBC_NAME} is not Bound in ${ns}." >&2; return 1; }
    if [[ "${DRY_RUN:-false}" == true ]]; then
        print -r -- "  [DRY-RUN] save FLINK_AI_ARTIFACTS_S3_BUCKET / FLINK_AI_ARTIFACTS_S3_ENDPOINT from the claim"
        return 0
    fi
    local bucket endpoint
    bucket="$(obc_bucket_name "${ns}" "${FLINK_AI_ARTIFACTS_OBC_NAME}" 2>/dev/null || true)"
    endpoint="$(obc_endpoint "${ns}" "${FLINK_AI_ARTIFACTS_OBC_NAME}" 2>/dev/null || true)"
    if [[ -z "${bucket}" || -z "${endpoint}" ]]; then
        print -r -- "[ERROR] The claim ${FLINK_AI_ARTIFACTS_OBC_NAME} has no bucket name / endpoint yet." >&2
        return 1
    fi
    fai_persist FLINK_AI_ARTIFACTS_S3_BUCKET "${bucket}" || return 1
    fai_persist FLINK_AI_ARTIFACTS_S3_ENDPOINT "${endpoint}" || return 1
    oc get secret "$(flink_ai_artifacts_secret)" -n "${ns}" &>/dev/null \
        || { print -r -- "[ERROR] Secret $(flink_ai_artifacts_secret) of the claim is missing in ${ns}." >&2; return 1; }
    print -r -- "[OK] Bucket ${bucket} at ${endpoint} (credentials: Secret $(flink_ai_artifacts_secret))."
}

# ------------------------------------------------------------------------------
# Model servers
# ------------------------------------------------------------------------------
fai_models_dir() { print -r -- "${MCM_CLUSTER_ROOT:-${FAI_FLINK_DIR}}/flink_vars/rendered/flink-ai-models"; }

fai_models_render() {   # <ns> - FAI_MANIFEST = the manifest.json
    local ns="$1" dir pull=false
    dir="$(fai_models_dir)"
    if [[ -n "${CONFLUENT_PULL_SECRET:-}" ]] && oc get secret "${CONFLUENT_PULL_SECRET}" -n "${ns}" &>/dev/null; then
        pull=true
    fi
    flink_ai_py render-models --from-env --out "${dir}" --pull-secret-present "${pull}" >/dev/null || return 1
    FAI_MANIFEST="${dir}/manifest.json"
}

fai_models_apply() {   # <ns>
    local ns="$1" dir line i=0 n
    fai_models_render "${ns}" || return 1
    dir="${FAI_MANIFEST:h}"
    local -a files=(${(f)"$(fai_json '"\n".join(e["file"]+"\t"+e["kind"]+"/"+e["name"] for e in d)' < "${FAI_MANIFEST}")"})
    n=${#files}
    for line in "${files[@]}"; do
        (( i += 1 ))
        if [[ "${DRY_RUN:-false}" == true ]]; then
            print -r -- "  [${i}/${n}] [DRY-RUN] oc apply -f ${line%%$'\t'*} (${line#*$'\t'})"
        else
            oc apply -n "${ns}" -f "${dir}/${line%%$'\t'*}" >/dev/null \
                || { print -r -- "[ERROR] oc apply ${line#*$'\t'} failed." >&2; return 1; }
            print -r -- "  [${i}/${n}] applied ${line#*$'\t'}"
        fi
    done
}

fai_models_wait() {   # <ns> [timeout s]
    local ns="$1" timeout="${2:-900}" m i=0 n
    local -a names=(${(f)"$(flink_ai_model_names)"})
    n=${#names}
    for m in "${names[@]}"; do
        (( i += 1 ))
        if [[ "${DRY_RUN:-false}" == true ]]; then
            print -r -- "  [${i}/${n}] [DRY-RUN] oc rollout status deployment/flink-ai-model-${m} -n ${ns} --timeout=${timeout}s"
            continue
        fi
        print -r -- "  [${i}/${n}] waiting for flink-ai-model-${m} (first start downloads the model, up to ${timeout}s)..."
        if ! oc rollout status "deployment/flink-ai-model-${m}" -n "${ns}" --timeout="${timeout}s" >/dev/null 2>&1; then
            print -r -- "[ERROR] Model server flink-ai-model-${m} is not ready after ${timeout}s:" >&2
            oc get pods -n "${ns}" -l "app.kubernetes.io/name=flink-ai-model-${m}" 2>/dev/null | sed 's/^/[ERROR]   /' >&2 || true
            return 1
        fi
        print -r -- "[OK] flink-ai-model-${m} ready."
    done
}

# fai_model_ready <ns> <model> - "ready/desired" replicas.
fai_model_ready() {
    local out
    out="$(oc get deployment "flink-ai-model-$2" -n "$1" -o jsonpath='{.status.readyReplicas}/{.spec.replicas}' 2>/dev/null || true)"
    print -r -- "${out}"
}

# ------------------------------------------------------------------------------
# UDF jar + CMF artifact
# ------------------------------------------------------------------------------
fai_cache_dir() { print -r -- "${MCM_CLUSTER_ROOT:-${FAI_FLINK_DIR}}/flink_vars/cache"; }

# fai_jar - REPLY = a verified local copy of the AI functions jar.
fai_jar() {
    REPLY=""
    if [[ -n "${FLINK_AI_FUNCTIONS_JAR_FILE:-}" ]]; then
        [[ -s "${FLINK_AI_FUNCTIONS_JAR_FILE}" ]] \
            || { print -r -- "[ERROR] FLINK_AI_FUNCTIONS_JAR_FILE=${FLINK_AI_FUNCTIONS_JAR_FILE} is missing or empty." >&2; return 1; }
        REPLY="${FLINK_AI_FUNCTIONS_JAR_FILE}"
        print -r -- "[INFO] Jar from FLINK_AI_FUNCTIONS_JAR_FILE: ${REPLY}"
        return 0
    fi
    local coords url cache file want got
    coords="${FLINK_AI_FUNCTIONS_JAR:-$(vr_catalog flink/ai_functions_jar 2>/dev/null || true)}"
    url="$(flink_ai_python "${FLINK_AI_PY}" maven-url "${coords}")" || return 1
    cache="$(fai_cache_dir)"
    file="${cache}/${url:t}"
    if [[ "${DRY_RUN:-false}" == true ]]; then
        print -r -- "  [DRY-RUN] download ${url} (+ .sha1) into ${cache}/ unless cached"
        REPLY="${file}"
        return 0
    fi
    mkdir -p "${cache}"
    if [[ -s "${file}" && -s "${file}.sha1" ]] \
            && [[ "$(flink_ai_python "${FLINK_AI_PY}" digest --algo sha1 "${file}")" == "$(awk '{print $1; exit}' "${file}.sha1")" ]]; then
        print -r -- "[INFO] Jar cached: ${file}"
        REPLY="${file}"
        return 0
    fi
    print -r -- "[INFO] Downloading ${url}"
    curl -fsSL --max-time 300 -o "${file}.part" "${url}" \
        || { rm -f "${file}.part"; print -r -- "[ERROR] Download failed: ${url} (air-gapped? set FLINK_AI_FUNCTIONS_JAR_FILE)" >&2; return 1; }
    curl -fsSL --max-time 60 -o "${file}.sha1" "${url}.sha1" \
        || { rm -f "${file}.part" "${file}.sha1"; print -r -- "[ERROR] Download failed: ${url}.sha1" >&2; return 1; }
    want="$(awk '{print $1; exit}' "${file}.sha1")"
    got="$(flink_ai_python "${FLINK_AI_PY}" digest --algo sha1 "${file}.part" 2>/dev/null || true)"
    if [[ ! -s "${file}.part" || -z "${want}" || "${got}" != "${want}" ]]; then
        rm -f "${file}.part" "${file}.sha1"
        print -r -- "[ERROR] ${url:t}: size/SHA-1 check failed (want ${want:-?}, got ${got:-?})." >&2
        return 1
    fi
    mv "${file}.part" "${file}"
    print -r -- "[OK] Jar verified (SHA-1 ${got}): ${file}"
    REPLY="${file}"
}

# fai_artifact_status - "<http code> <checksum> <phase>" of the artifact (GET), "000 - -" when unreachable.
fai_artifact_status() {
    local out code body
    out="$(curl -s --max-time 30 -w '\n%{http_code}' \
        "${CMF_URL}/cmf/api/v1/environments/${FLINK_ENVIRONMENT}/artifacts/${FLINK_AI_ARTIFACT_NAME}" 2>/dev/null || true)"
    code="${out##*$'\n'}"
    body="${out%$'\n'*}"
    [[ "${code}" == <-> ]] || code=000
    local sum phase
    sum="$(print -r -- "${body}" | fai_json 'd.get("status",{}).get("checksum","")')"
    phase="$(print -r -- "${body}" | fai_json 'd.get("status",{}).get("phase","")')"
    print -r -- "${code} ${sum:--} ${phase:--}"
}

# fai_artifact_upload <jar> - idempotent: unchanged checksum -> nothing; absent -> POST; else PUT (new version).
fai_artifact_upload() {
    local jar="$1" st code sum want tmp method url out http
    url="${CMF_URL:-<cmf>}/cmf/api/v1/environments/${FLINK_ENVIRONMENT}/artifacts"
    if [[ "${DRY_RUN:-false}" == true ]]; then
        print -r -- "  [DRY-RUN] curl -X POST|PUT ${url}[/${FLINK_AI_ARTIFACT_NAME}] -F artifact=@artifact.json -F file=@${jar:t}"
        return 0
    fi
    st="$(fai_artifact_status)"
    code="${st%% *}" sum="${${st#* }%% *}"
    want="sha256:$(flink_ai_python "${FLINK_AI_PY}" digest --algo sha256 "${jar}")"
    if [[ "${code}" == 200 && "${sum}" == "${want}" ]]; then
        print -r -- "[OK] Artifact ${FLINK_AI_ARTIFACT_NAME} already holds this jar (${want})."
        return 0
    fi
    case "${code}" in
        404) method=POST ;;
        200) method=PUT url="${url}/${FLINK_AI_ARTIFACT_NAME}" ;;
        *)   print -r -- "[ERROR] CMF artifact API answered HTTP ${code} - is cmf.artifacts enabled (1.1 re-run)?" >&2; return 1 ;;
    esac
    tmp="$(mktemp -d "${TMPDIR:-/tmp}/flink-ai-art.XXXXXX")"
    {
        flink_ai_python "${FLINK_AI_PY}" artifact-doc --name "${FLINK_AI_ARTIFACT_NAME}" > "${tmp}/artifact.json"
        # UNVERIFIED: PUT with the same two multipart parts stores a new version (docs: 409 on POST, use PUT).
        out="$(curl -s --max-time 120 -X "${method}" "${url}" \
            -F "artifact=@${tmp}/artifact.json;type=application/json" -F "file=@${jar}" -w '\n%{http_code}' 2>/dev/null || true)"
    } always {
        rm -rf "${tmp}"
    }
    http="${out##*$'\n'}"
    if [[ "${http}" != (200|201) ]]; then
        print -r -- "[ERROR] Artifact ${method} answered HTTP ${http:-none}: ${${out%$'\n'*}:0:300}" >&2
        return 1
    fi
    print -r -- "[OK] Artifact ${FLINK_AI_ARTIFACT_NAME} uploaded (${method}, ${want})."
}

fai_artifact_delete() {
    if [[ "${DRY_RUN:-false}" == true ]]; then
        print -r -- "  [DRY-RUN] curl -X DELETE ${CMF_URL:-<cmf>}/cmf/api/v1/environments/${FLINK_ENVIRONMENT}/artifacts/${FLINK_AI_ARTIFACT_NAME}"
        return 0
    fi
    local code
    code="$(curl -s --max-time 60 -o /dev/null -w '%{http_code}' -X DELETE \
        "${CMF_URL}/cmf/api/v1/environments/${FLINK_ENVIRONMENT}/artifacts/${FLINK_AI_ARTIFACT_NAME}" 2>/dev/null || true)"
    case "${code}" in
        200|202|204) print -r -- "[OK] Artifact ${FLINK_AI_ARTIFACT_NAME} deleted." ;;
        404)         print -r -- "[INFO] Artifact ${FLINK_AI_ARTIFACT_NAME} not present." ;;
        *)           print -r -- "[WARN] Artifact delete answered HTTP ${code:-none}." >&2 ;;
    esac
}

# ------------------------------------------------------------------------------
# AI compute pool (P's x.5_flink_compute_pool.sh, contract 4.1)
# ------------------------------------------------------------------------------
fai_pool() {   # <x.5 args...>
    if [[ ! -f "${FAI_POOL_SCRIPT}" ]]; then
        print -r -- "[ERROR] ${FAI_POOL_SCRIPT#${_CP4D_REPO_ROOT}/} is missing - the Flink 2.3 pool cannot be managed." >&2
        return 1
    fi
    zsh "${FAI_POOL_SCRIPT}" "$@"
}

fai_pool_phase() {
    confluent flink compute-pool describe "${FLINK_AI_COMPUTE_POOL}" --environment "${FLINK_ENVIRONMENT}" \
        --url "${CMF_URL}" -o json 2>/dev/null | fai_json 'd.get("status",{}).get("phase","")'
}
