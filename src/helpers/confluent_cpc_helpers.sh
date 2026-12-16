#!/bin/zsh
# =============================================================================
# confluent_cpc_helpers.sh - Confluent Private Cloud (CPC) add-on helpers
# -----------------------------------------------------------------------------
# Used by scripts/install_confluent_platform/1.1_confluent_install.sh, the
# operator-mode helpers and promote_instance_to_confluent_private_cloud/.
#
#     source "${_CP4D_REPO_ROOT}/src/helpers/confluent_cpc_helpers.sh"
#
# Sourcing defines functions only: no output, no cluster call, no other file
# sourced. The public functions keep the caller's REPLY (and match) untouched.
# Contract: .claude/plans/confluent-private-cloud-promotion/README.md
# section 4. The config rules live in confluent_cpc.py (shared with the
# vars-generation notebook); cpc_check_config calls it.
#
#   cpc_configured              status 0 when CONFLUENT_PRIVATE_CLOUD_ENABLED is set at all
#   cpc_enabled                 status 0 when CONFLUENT_PRIVATE_CLOUD_ENABLED is true
#   cpc_flag <VAR> <default>    status 0 when the bool var (else the default) is true
#   cpc_license_key             stdout: CONFLUENT_CPC_LICENSE_KEY, else CONFLUENT_LICENSE_KEY
#   cpc_ir_enabled / cpc_mt_enabled / cpc_gateway_enabled
#   cpc_scripts_broker_env      stdout: scripts-mode broker env YAML lines (IR)
#   cpc_ir_overrides            stdout: key=value lines for Kafka configOverrides.server (IR)
#   cpc_metadata_version <ns>   stdout: the running metadata.version (e.g. 4.1-IV1), or nothing
#   cpc_metadata_version_ok <v> status 0 when <v> >= 4.1-IV1
#   cpc_check_config            [ERROR]/[WARN] lines; status 1 on any error
# Extras (not in the contract, for the promote scripts):
#   cpc_python <args...>        the repo venv's python, isolated (-I)
#   cpc_input_json [--live F]   stdout: confluent_cpc.py's input doc from the current shell's vars
#   CPC_PY                      path of confluent_cpc.py
# =============================================================================

[[ -n "${_CPC_HELPERS_LOADED:-}" ]] && return 0
_CPC_HELPERS_LOADED=1

_CPC_HELPERS_DIR="${${(%):-%x}:A:h}"
CPC_PY="${_CPC_HELPERS_DIR}/confluent_cpc.py"

# IR tuning: <var> <broker property suffix> <default>.
_CPC_IR_TUNING=(
    CONFLUENT_CPC_IR_PUSH_MAX_THREADS                push.max.threads                4
    CONFLUENT_CPC_IR_PUSH_THREADS_PER_REMOTE_BROKER  push.threads.per.remote.broker  1
    CONFLUENT_CPC_IR_PUSH_MAX_MEMORY_BUFFER_BYTES    push.max.memory.buffer.bytes    209715200
)
_CPC_IR_PREFIX="confluent.intelligent.replication"
_CPC_METADATA_MIN="4.1-IV1"

# _cpc_trim <value> - REPLY = the value without leading/trailing whitespace.
_cpc_trim() {
    setopt localoptions extendedglob
    REPLY="${1##[[:space:]]##}"
    REPLY="${REPLY%%[[:space:]]##}"
}

# _cpc_true <value> - status 0 when the value is "true" (any case, spaces trimmed).
_cpc_true() {
    _cpc_trim "${1:-}"
    [[ "${(L)REPLY}" == true ]]
}

# _cpc_is_operator_mode - cf_is_operator_mode when loaded, else the same rule
# (scripts -> scripts mode; empty or anything else -> operator), silently.
_cpc_is_operator_mode() {
    if (( ${+functions[cf_is_operator_mode]} )); then
        cf_is_operator_mode
        return
    fi
    _cpc_trim "${CONFLUENT_DEPLOY_MODE:-}"
    [[ "${(L)REPLY}" != scripts ]]
}

# _cpc_value <VAR> <default> - REPLY = the trimmed value, the default when unset or empty.
_cpc_value() {
    _cpc_trim "${(P)1:-}"
    [[ -n "${REPLY}" ]] || REPLY="$2"
}

cpc_configured() {
    (( ${+CONFLUENT_PRIVATE_CLOUD_ENABLED} ))
}

cpc_enabled() {
    local REPLY
    _cpc_true "${CONFLUENT_PRIVATE_CLOUD_ENABLED:-}"
}

cpc_flag() {   # <VAR> <default>
    local REPLY
    _cpc_value "$1" "${2:-false}"
    _cpc_true "${REPLY}"
}

# Prints the key for the caller to place; callers never log it.
cpc_license_key() {
    local REPLY
    _cpc_trim "${CONFLUENT_CPC_LICENSE_KEY:-}"
    [[ -n "${REPLY}" ]] || _cpc_trim "${CONFLUENT_LICENSE_KEY:-}"
    [[ -n "${REPLY}" ]] && print -r -- "${REPLY}"
    return 0
}

cpc_ir_enabled() {
    local REPLY
    cpc_enabled && cpc_flag CONFLUENT_CPC_INTELLIGENT_REPLICATION true
}

cpc_mt_enabled() {
    local REPLY
    cpc_enabled && cpc_flag CONFLUENT_CPC_MULTI_TENANCY false && _cpc_is_operator_mode
}

cpc_gateway_enabled() {
    local REPLY
    cpc_enabled && cpc_flag CONFLUENT_CPC_GATEWAY_ENABLED false
}

# The scripts-mode broker StatefulSet env lines for Intelligent Replication, in
# the style of _license_env in 1.1_confluent_install.sh (12-space "- name:",
# single-quoted values), no leading or trailing blank line. Nothing when IR is
# off: the broker default (false) applies. cp-server turns
# KAFKA_CONFLUENT_INTELLIGENT_REPLICATION_PUSH_MAX_THREADS into
# confluent.intelligent.replication.push.max.threads (contract 2b).
cpc_scripts_broker_env() {
    local REPLY
    cpc_ir_enabled || return 0
    local -a lines
    local var prop def env p
    lines=("            - name: KAFKA_CONFLUENT_INTELLIGENT_REPLICATION_ENABLE"
           "              value: 'true'")
    for var prop def in "${_CPC_IR_TUNING[@]}"; do
        _cpc_value "${var}" "${def}"
        p="${_CPC_IR_PREFIX}.${prop}"
        env="KAFKA_${(U)p//./_}"
        lines+=("            - name: ${env}"
                "              value: '${REPLY//\'/\'\'}'")
    done
    print -rl -- "${lines[@]}"
}

# key=value lines for the Kafka CR's configOverrides.server (operator mode).
cpc_ir_overrides() {
    local REPLY
    cpc_ir_enabled || return 0
    local var prop def
    print -r -- "${_CPC_IR_PREFIX}.enable=true"
    for var prop def in "${_CPC_IR_TUNING[@]}"; do
        _cpc_value "${var}" "${def}"
        print -r -- "${_CPC_IR_PREFIX}.${prop}=${REPLY}"
    done
}

# cpc_normalize_metadata_version <v> - 4_1_IV1 / 4.1-IV1 / " 4.1-iv1 " -> 4.1-IV1
# (the form kafka-features prints); anything else unchanged (trimmed).
cpc_normalize_metadata_version() {
    local REPLY
    local -a match mbegin mend
    _cpc_trim "${1:-}"
    local v="${REPLY}"
    if [[ "${v}" =~ '^([0-9]+)[._]([0-9]+)[-_]([Ii][Vv])([0-9]+)([A-Za-z]*)$' ]]; then
        v="${match[1]}.${match[2]}-IV${match[4]}${match[5]}"
    fi
    print -r -- "${v}"
}

# cpc_metadata_version_ok <v> - status 0 when <v> (major.minor-IVn, either
# spelling, with an optional Confluent letter suffix such as 4.4-IV2A) is
# >= 4.1-IV1, the Intelligent Replication minimum.
cpc_metadata_version_ok() {
    local REPLY
    local -a match mbegin mend
    local v="$(cpc_normalize_metadata_version "${1:-}")"
    [[ "${v}" =~ '^([0-9]+)\.([0-9]+)-IV([0-9]+)[A-Za-z]*$' ]] || return 1
    local -a have=("${match[1]}" "${match[2]}" "${match[3]}")
    [[ "${_CPC_METADATA_MIN}" =~ '^([0-9]+)\.([0-9]+)-IV([0-9]+)$' ]]
    local -a need=("${match[@]}")
    local i
    for i in 1 2 3; do
        (( have[i] > need[i] )) && return 0
        (( have[i] < need[i] )) && return 1
    done
    return 0
}

# _cpc_parse_features - stdin: `kafka-features describe` output; stdout: the
# metadata.version FinalizedVersionLevel, normalised, or nothing.
_cpc_parse_features() {
    local REPLY
    setopt localoptions extendedglob
    local line rest
    while IFS= read -r line; do
        [[ "${line}" == *"Feature: metadata.version"[[:space:]]* || "${line}" == *"Feature: metadata.version" ]] || continue
        [[ "${line}" == *"FinalizedVersionLevel:"* ]] || continue
        rest="${line#*FinalizedVersionLevel:}"
        rest="${${rest##[[:space:]]#}%%[[:space:]]*}"
        # cp-server levels such as 4.4-IV2A are unknown to the Apache tool,
        # which then prints "UNKNOWN 0": report nothing so the caller falls back.
        [[ -n "${rest}" && "${rest}" != UNKNOWN ]] && cpc_normalize_metadata_version "${rest}"
        return 0
    done
    return 0
}

# cpc_metadata_version <ns> - runs kafka-features describe inside a broker
# (scripts: pod broker-0 container broker, localhost:CONFLUENT_BROKER_INTERNAL_PORT;
# operator: pod kafka-0 container kafka, localhost:9071) authenticated the way
# kafka_register_scram_users does: nothing on PLAINTEXT, else the admin
# credential over the live protocol, written into the pod over stdin and
# removed afterwards. Prints nothing when it cannot be read. Always status 0.
cpc_metadata_version() {
    local REPLY
    local ns="${1:-}"
    [[ -n "${ns}" ]] || return 0
    local sec="${_CPC_HELPERS_DIR:h:h}/scripts/install_confluent_platform/confluent_kafka_security.sh"
    if (( ! ${+functions[kafka_pod_internal_security]} )); then
        [[ -f "${sec}" ]] && source "${sec}" >/dev/null 2>&1
    fi
    local pod container port truststore
    if _cpc_is_operator_mode; then
        pod=kafka-0 container=kafka port=9071 truststore=/mnt/sslcerts/cacerts.pem
    else
        pod=broker-0 container=broker port="${CONFLUENT_BROKER_INTERNAL_PORT:-29092}"
        truststore="${CONFLUENT_BROKER_TLS_DIR:-/etc/confluent/internal-tls}/ca.crt"
    fi
    local live_proto="PLAINTEXT" live_mech="-"
    if (( ${+functions[kafka_pod_internal_security]} )); then
        read -r live_proto live_mech <<< "$(kafka_pod_internal_security "${ns}" "${pod}" 2>/dev/null)"
        [[ -n "${live_proto}" ]] || live_proto=PLAINTEXT
    fi
    local -a cfg=()
    local cfg_file=/tmp/.cpc-kafka-features.properties out=""
    if [[ "${live_proto}" == SASL_* ]]; then
        (( ${+functions[kafka_client_properties]} )) || return 0
        local user="${CONFLUENT_SASL_ADMIN_USER:-confluent-admin}" pw
        pw="$(oc get secret "${CONFLUENT_SASL_SECRET:-confluent-sasl}" -n "${ns}" \
            -o jsonpath="{.data.${user//./\\.}}" 2>/dev/null | base64 --decode 2>/dev/null || true)"
        [[ -n "${pw}" ]] || return 0
        [[ "${live_proto}" == SASL_SSL ]] || truststore=""
        kafka_client_properties "${live_proto}" "${live_mech}" "${user}" "${pw}" "${truststore}" \
            | oc exec -i "${pod}" -c "${container}" -n "${ns}" -- sh -c "umask 077; cat > ${cfg_file}" \
            >/dev/null 2>&1 || return 0
        cfg=(--command-config "${cfg_file}")
    fi
    out="$(oc exec "${pod}" -c "${container}" -n "${ns}" -- kafka-features \
        --bootstrap-server "localhost:${port}" "${cfg[@]}" describe 2>/dev/null || true)"
    (( ${#cfg} )) && oc exec "${pod}" -c "${container}" -n "${ns}" -- rm -f "${cfg_file}" >/dev/null 2>&1
    local v
    v="$(print -r -- "${out}" | _cpc_parse_features)"
    if [[ -z "${v}" ]]; then
        # Fallback: the level the broker published at start-up, e.g.
        # "... with metadata.version Optional[4.4-IV2A]."
        local logline
        logline="$(oc logs "${pod}" -c "${container}" -n "${ns}" 2>/dev/null \
            | grep -o 'with metadata.version Optional\[[^]]*\]' | tail -1 || true)"
        logline="${logline#*Optional\[}"
        logline="${logline%\]}"
        [[ -n "${logline}" ]] && v="$(cpc_normalize_metadata_version "${logline}")"
    fi
    [[ -n "${v}" ]] && print -r -- "${v}"
    return 0
}

# cpc_python <args...> - the repo venv's python (PyYAML), isolated (-I).
cpc_python() {
    local venv="${_CPC_HELPERS_DIR:h:h}/.venv/bin/python"
    if [[ -x "${venv}" ]]; then
        "${venv}" -I "$@"
    else
        python3 -I "$@"
    fi
}

# _cpc_with_inputs <confluent_cpc.py args...> - runs confluent_cpc.py in a
# subshell that exports only the allowed input vars that are set, and passes
# the license keys' presence as flags (never the keys).
_cpc_with_inputs() {
    local REPLY
    local names
    names="$(cpc_python "${CPC_PY}" list-inputs)" || return 1
    local lic=false cpc=false
    _cpc_trim "${CONFLUENT_CPC_LICENSE_KEY:-}"; [[ -n "${REPLY}" ]] && { cpc=true; lic=true; }
    _cpc_trim "${CONFLUENT_LICENSE_KEY:-}"; [[ -n "${REPLY}" ]] && lic=true
    (
        local n
        for n in ${(f)names}; do
            (( ${(P)+n} )) && export "${n}"
        done
        cpc_python "${CPC_PY}" "$@" --license-present "${lic}" --cpc-license-present "${cpc}"
    )
}

# cpc_input_json [--live <live.json>] - the input doc for render-gateway / render-tenants.
cpc_input_json() {
    _cpc_with_inputs input-from-env "$@"
}

cpc_check_config() {
    _cpc_with_inputs check --from-env
}
