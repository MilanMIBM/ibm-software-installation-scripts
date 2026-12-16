#!/bin/zsh
# ==============================================================================
# tier_scripts_lib.sh - functions shared by the scripts in
# install_confluent_tiered_storage_addon/ (sourced, never executed)
# ------------------------------------------------------------------------------
# Loaded after env_bootstrap.sh, confluent_helpers.sh and
# confluent_tiered_storage_helpers.sh. Only what more than one script of this
# folder needs: the vars file, the platform re-run, the platform/version probes
# and a Kafka client inside a broker pod. Nothing runs on source.
#
# CONTRACT-DEVIATION (§2.3 lists the files of the folder): this library is an
# extra file (as cpc_scripts_lib.sh is for the CPC add-on), so the scripts share
# one implementation instead of copies.
# ==============================================================================

[[ -n "${_TIERL_LOADED:-}" ]] && return 0
_TIERL_LOADED=1

TIERL_DIR="${${(%):-%x}:A:h}"
TIERL_PLATFORM_DIR="${TIERL_DIR:h}"
TIERL_KAFKA_RES="kafkas.platform.confluent.io"
TIERL_STATE_TOPIC="_confluent-tier-state"
: "${TIERL_POLL_INTERVAL:=${CFO_POLL_INTERVAL:-10}}"
[[ "${TIERL_POLL_INTERVAL}" == <-> ]] && (( TIERL_POLL_INTERVAL > 0 )) || TIERL_POLL_INTERVAL=10

# tierl_usage <script> - the header block between the first two "# ====" lines.
tierl_usage() {
    awk '/^# =+$/ { n++; next } n == 1' "$1" | sed 's/^# \{0,1\}//'
}

# tierl_require_helpers - confluent_tiered_storage_helpers.sh must be loaded.
tierl_require_helpers() {
    if ! (( ${+functions[tier_enabled]} )); then
        print -r -- "[ERROR] src/helpers/confluent_tiered_storage_helpers.sh is missing or did not load - cannot continue." >&2
        exit 1
    fi
}

# tierl_require_configured - the tiered storage block must be in confluent_vars.sh.
tierl_require_configured() {
    if ! tier_configured; then
        print -r -- "[ERROR] The Tiered Storage settings are not in configs/confluent_platform_config/confluent_vars.sh." >&2
        print -r -- "[ERROR] Add them with install_confluent_tiered_storage_addon/0_tier_prepare_template_config.sh or the notebook." >&2
        exit 1
    fi
}

# tierl_defaults - the §2.1 defaults for every tiered storage variable that is unset.
tierl_defaults() {
    : "${CONFLUENT_TIER_CHAIN:=true}"
    : "${CONFLUENT_TIER_BUCKET_SOURCE:=obc}"
    : "${CONFLUENT_TIER_OBC_NAME:=confluent-tiered-storage}"
    : "${CONFLUENT_TIER_OBC_STORAGE_CLASS:=openshift-storage.noobaa.io}"
    : "${CONFLUENT_TIER_S3_BUCKET:=}"
    : "${CONFLUENT_TIER_S3_ENDPOINT:=}"
    : "${CONFLUENT_TIER_S3_REGION:=us-east-1}"
    : "${CONFLUENT_TIER_S3_PREFIX:=}"
    : "${CONFLUENT_TIER_S3_FORCE_PATH_STYLE:=true}"
    : "${CONFLUENT_TIER_S3_SSE_ALGORITHM:=none}"
    : "${CONFLUENT_TIER_CREDENTIALS_SECRET:=confluent-tier-s3-credentials}"
    : "${CONFLUENT_TIER_ENABLE_DEFAULT:=false}"
    : "${CONFLUENT_TIER_HOTSET_MS:=86400000}"
    : "${CONFLUENT_TIER_METADATA_RF:=}"
    : "${CONFLUENT_ROLLOUT_TIMEOUT:=600s}"
    : "${CONFLUENT_BROKER_INTERNAL_PORT:=29092}"
    : "${CONFLUENT_SASL_SECRET:=confluent-sasl}"
    : "${CONFLUENT_SASL_ADMIN_USER:=confluent-admin}"
    CONFLUENT_TIER_BUCKET_SOURCE="${(L)CONFLUENT_TIER_BUCKET_SOURCE}"
}

# tierl_mode - "operator" or "scripts".
tierl_mode() { cf_is_operator_mode && print -r -- operator || print -r -- scripts; }

# tierl_python <args...> - the repo venv's python, isolated.
tierl_python() {
    if [[ -x "${_CP4D_REPO_ROOT}/.venv/bin/python" ]]; then
        "${_CP4D_REPO_ROOT}/.venv/bin/python" -I "$@"
    else
        python3 -I "$@"
    fi
}

# tierl_seconds <600s|10m|600> - whole seconds.
tierl_seconds() {
    local v="${1:-600}"
    case "${v}" in
        <->)   print -r -- "${v}" ;;
        <->s)  print -r -- "${v%s}" ;;
        <->m)  print -r -- $(( ${v%m} * 60 )) ;;
        *)     print -r -- 600 ;;
    esac
}

# tierl_vars_file - REPLY = the confluent_vars.sh this run loaded (ENV_TARGET_FILE), else the flat default path.
tierl_vars_file() {
    REPLY="${ENV_TARGET_FILE:-}"
    if [[ -z "${REPLY}" || ! -f "${REPLY}" ]]; then
        REPLY="${CONFIGS_ROOT:-${_CP4D_REPO_ROOT}/configs}/confluent_platform_config/confluent_vars.sh"
    fi
}

# tierl_file_value <file> <NAME> - the value of `export NAME=...` (last line wins), empty when absent.
tierl_file_value() {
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

# tierl_persist <NAME> <value> - save into the vars file (cf_persist_var) and export for this run.
# DRY_RUN=true: report only. Never used for the S3 keys.
tierl_persist() {
    local name="$1" value="$2" file
    tierl_vars_file; file="${REPLY}"
    if [[ "${DRY_RUN:-false}" == true ]]; then
        print -r -- "  [DRY-RUN] save ${name}=\"${value}\" to ${file##*/}"
    elif [[ "$(tierl_file_value "${file}" "${name}")" == "${value}" ]] && grep -qE "^export ${name}=" "${file}" 2>/dev/null; then
        print -r -- "[INFO] ${name}=${value} already saved in ${file##*/}."
    elif [[ -f "${file}" ]]; then
        cf_persist_var "${file}" "${name}" "${value}" || return 1
    else
        print -r -- "[WARN] No vars file to save ${name} into (${file}); it applies to this run only." >&2
    fi
    typeset -gx "${name}=${value}"
}

# tierl_ver_ge <a> <b> - status 0 when dotted version a >= b (non-numeric suffixes ignored).
tierl_ver_ge() {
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

# tierl_cp_version <ns> - the running Confluent Platform version (broker image tag), else CONFLUENT_VERSION.
tierl_cp_version() {
    local img
    if cf_is_operator_mode; then
        img="$(oc get "${TIERL_KAFKA_RES}" kafka -n "$1" -o jsonpath='{.spec.image.application}' 2>/dev/null || true)"
    else
        img="$(oc get statefulset broker -n "$1" -o jsonpath='{.spec.template.spec.containers[0].image}' 2>/dev/null || true)"
    fi
    if [[ -z "${img}" || "${img}" == *@* ]]; then
        print -r -- "${CONFLUENT_VERSION:-}"
    else
        print -r -- "${img##*:}"
    fi
}

# tierl_platform_present <ns> - the broker workload of this mode exists.
tierl_platform_present() {
    if cf_is_operator_mode; then
        [[ -n "$(oc get "${TIERL_KAFKA_RES}" kafka -n "$1" -o name --ignore-not-found 2>/dev/null)" ]]
    else
        [[ -n "$(oc get statefulset broker -n "$1" -o name --ignore-not-found 2>/dev/null)" ]]
    fi
}

# tierl_broker_replicas <ns> - the running broker count (Kafka CR / StatefulSet), else CONFLUENT_BROKER_REPLICAS.
tierl_broker_replicas() {
    local n
    if cf_is_operator_mode; then
        n="$(oc get "${TIERL_KAFKA_RES}" kafka -n "$1" -o jsonpath='{.spec.replicas}' 2>/dev/null || true)"
    else
        n="$(oc get statefulset broker -n "$1" -o jsonpath='{.spec.replicas}' 2>/dev/null || true)"
    fi
    [[ "${n}" == <-> ]] || n="${CONFLUENT_BROKER_REPLICAS:-3}"
    print -r -- "${n}"
}

# tierl_platform_in_sync <ns> - status 0 when the brokers already carry exactly the wanted tier settings
# (every overrides line, the mounted Secret, the creds checksum when known). Unsure = 1 (re-run needed).
tierl_platform_in_sync() {
    local ns="$1" want sum have line secret
    want="$(tier_overrides 2>/dev/null)" || return 1
    secret="$(tier_secret_name)"
    sum="$(tier_creds_checksum "${ns}")"
    if cf_is_operator_mode; then
        have="$(oc get "${TIERL_KAFKA_RES}" kafka -n "${ns}" -o jsonpath='{.spec.configOverrides.server}' 2>/dev/null)" || return 1
        if [[ -n "${want}" ]]; then
            for line in ${(f)want}; do
                [[ "${have}" == *"\"${line}\""* ]] || return 1
            done
            [[ "$(oc get "${TIERL_KAFKA_RES}" kafka -n "${ns}" -o jsonpath='{.spec.mountedSecrets[*].secretRef}' 2>/dev/null)" == *"${secret}"* ]] || return 1
            if [[ -n "${sum}" ]]; then
                [[ "$(oc get "${TIERL_KAFKA_RES}" kafka -n "${ns}" -o jsonpath='{.spec.podTemplate.annotations.confluent\.ibm-scripts/tier-creds-checksum}' 2>/dev/null)" == "${sum}" ]] || return 1
            fi
        else
            [[ "${have}" != *confluent.tier.feature=true* ]] || return 1
        fi
        return 0
    fi
    local env_json want_env
    env_json="$(oc get statefulset broker -n "${ns}" -o jsonpath='{.spec.template.spec.containers[0].env}' 2>/dev/null)" || return 1
    [[ -n "${env_json}" ]] || return 1
    want_env="$(tier_scripts_broker_env 2>/dev/null)" || return 1
    # The StatefulSet env (it holds the license) goes over stdin, never argv.
    print -r -- "${env_json}" | TIER_WANT_ENV="${want_env}" tierl_python -c '
import json, os, re, sys
env = {e.get("name"): e.get("value") for e in json.load(sys.stdin) if isinstance(e, dict)}
want = {k: v.replace("\x27\x27", "\x27") for k, v in
        re.findall(r"-\s*name:\s*(\S+)\s*\n\s*value:\s*\x27((?:[^\x27]|\x27\x27)*)\x27", os.environ["TIER_WANT_ENV"])}
now = {k: v for k, v in env.items() if k.startswith("KAFKA_CONFLUENT_TIER_")}
sys.exit(0 if now == want else 1)
' || return 1
    if [[ -n "${sum}" ]]; then
        [[ "$(oc get statefulset broker -n "${ns}" -o jsonpath='{.spec.template.metadata.annotations.confluent\.ibm-scripts/tier-creds-checksum}' 2>/dev/null)" == "${sum}" ]] || return 1
    fi
    return 0
}

# ------------------------------------------------------------------------------
# Platform re-run: ../1.1_confluent_install.sh dispatches to operator/1.1 in
# operator mode (which waits for the Kafka roll itself); scripts-mode 1.1
# applies and returns, so the StatefulSet rollout is awaited here.
# ------------------------------------------------------------------------------
tierl_rerun_platform() {
    local install="${TIERL_PLATFORM_DIR}/1.1_confluent_install.sh" ns="${PROJECT_CONFLUENT_SERVER:-}"
    [[ -f "${install}" ]] || { print -r -- "[ERROR] Not found: ${install}" >&2; return 1; }
    if [[ "${DRY_RUN:-false}" == true ]]; then
        if cf_is_operator_mode; then
            print -r -- "[INFO] --dry-run: running the platform installer with --dry-run (operator mode)."
            local rc=0
            "${install}" --dry-run || rc=$?
            (( rc == 0 )) || print -r -- "[WARN] The platform installer's dry run exited ${rc} - a real run would stop there (see above)." >&2
        else
            print -r -- "  [DRY-RUN] ${install#${_CP4D_REPO_ROOT}/} (scripts-mode 1.1 has no --dry-run: not run)"
            print -r -- "  [DRY-RUN] oc rollout status statefulset/broker -n ${ns}"
        fi
        return 0
    fi
    "${install}" || return $?
    if ! cf_is_operator_mode; then
        print -r -- "[INFO] Waiting for the broker rollout to finish..."
        oc rollout status statefulset/broker -n "${ns}" --timeout="${CONFLUENT_ROLLOUT_TIMEOUT:-600s}" \
            || { print -r -- "[WARN] The broker rollout did not complete in time." >&2; return 1; }
    fi
    return 0
}

# ------------------------------------------------------------------------------
# Kafka client inside the first broker pod, authenticated as
# cpc_metadata_version does: nothing on PLAINTEXT, else the admin credential
# over the live protocol, written into the pod over stdin (umask 077) and
# removed by tierl_client_cleanup.
#   tierl_client_setup <ns>   sets TIERL_POD TIERL_CONTAINER TIERL_BOOTSTRAP TIERL_CFG (file in the pod or "")
#   tierl_exec <ns> <cmd...>  oc exec into that pod/container
# ------------------------------------------------------------------------------
TIERL_POD="" TIERL_CONTAINER="" TIERL_BOOTSTRAP="" TIERL_CFG=""
tierl_client_setup() {
    local ns="$1" port truststore
    local sec="${_CP4D_REPO_ROOT}/scripts/install_confluent_platform/confluent_kafka_security.sh"
    if (( ! ${+functions[kafka_pod_internal_security]} )); then
        [[ -f "${sec}" ]] && source "${sec}" >/dev/null 2>&1
    fi
    if cf_is_operator_mode; then
        TIERL_POD=kafka-0 TIERL_CONTAINER=kafka port=9071 truststore=/mnt/sslcerts/cacerts.pem
    else
        TIERL_POD=broker-0 TIERL_CONTAINER=broker port="${CONFLUENT_BROKER_INTERNAL_PORT:-29092}"
        truststore="${CONFLUENT_BROKER_TLS_DIR:-/etc/confluent/internal-tls}/ca.crt"
    fi
    TIERL_BOOTSTRAP="localhost:${port}" TIERL_CFG=""
    local live_proto="PLAINTEXT" live_mech="-"
    if (( ${+functions[kafka_pod_internal_security]} )); then
        read -r live_proto live_mech <<< "$(kafka_pod_internal_security "${ns}" "${TIERL_POD}" 2>/dev/null)"
        [[ -n "${live_proto}" ]] || live_proto=PLAINTEXT
    fi
    [[ "${live_proto}" == SASL_* ]] || return 0
    (( ${+functions[kafka_client_properties]} )) || return 1
    local user="${CONFLUENT_SASL_ADMIN_USER:-confluent-admin}" pw
    pw="$(oc get secret "${CONFLUENT_SASL_SECRET:-confluent-sasl}" -n "${ns}" \
        -o jsonpath="{.data.${user//./\\.}}" 2>/dev/null | base64 --decode 2>/dev/null || true)"
    [[ -n "${pw}" ]] || return 1
    [[ "${live_proto}" == SASL_SSL ]] || truststore=""
    TIERL_CFG=/tmp/.tier-client.properties
    kafka_client_properties "${live_proto}" "${live_mech}" "${user}" "${pw}" "${truststore}" \
        | oc exec -i "${TIERL_POD}" -c "${TIERL_CONTAINER}" -n "${ns}" -- sh -c "umask 077; cat > ${TIERL_CFG}" \
        >/dev/null 2>&1 || { TIERL_CFG=""; return 1; }
    return 0
}

tierl_client_cleanup() {
    [[ -n "${TIERL_CFG}" && -n "${TIERL_POD}" ]] || return 0
    oc exec "${TIERL_POD}" -c "${TIERL_CONTAINER}" -n "$1" -- rm -f "${TIERL_CFG}" >/dev/null 2>&1 || true
    TIERL_CFG=""
}

tierl_exec() {
    local ns="$1"
    shift
    oc exec "${TIERL_POD}" -c "${TIERL_CONTAINER}" -n "${ns}" -- "$@" </dev/null
}

# tierl_cmd_config - the --command-config arguments (none on PLAINTEXT).
tierl_cmd_config() {
    [[ -n "${TIERL_CFG}" ]] && print -rn -- "--command-config ${TIERL_CFG}"
    return 0
}

# tierl_typed_confirm <expected> <prompt> - the user must type <expected> exactly.
tierl_typed_confirm() {
    local reply=""
    printf '%s\nType %s to continue: ' "$2" "$1"
    read -r reply || true
    [[ "${reply}" == "$1" ]]
}
