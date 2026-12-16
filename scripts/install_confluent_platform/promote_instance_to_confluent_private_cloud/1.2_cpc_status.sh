#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -uo pipefail

SECONDS=0
trap '(( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
# --- Config target: source confluent_vars.sh LAST so its cluster/storage values
# win over the CP4D ones defined in cpd_vars.sh. Override to point these
# scripts at a different config:  ENV_TARGET=<name|path> ./<script>.sh
: "${ENV_TARGET:=confluent}"
# --- Universal env load: walk up to repo root (env_bootstrap.sh), source it once ---
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; source "${_b}/env_bootstrap.sh"; unset _b
source "${_CP4D_REPO_ROOT}/src/helpers/common_helpers.sh"
source "${_CP4D_REPO_ROOT}/src/helpers/confluent_helpers.sh"
[[ -f "${_CP4D_REPO_ROOT}/src/helpers/confluent_cpc_helpers.sh" ]] && source "${_CP4D_REPO_ROOT}/src/helpers/confluent_cpc_helpers.sh"
source "${SCRIPT_DIR}/cpc_scripts_lib.sh"

# ==============================================================================
# Confluent Private Cloud (CPC) - status (read-only)
# ------------------------------------------------------------------------------
# Reports what of CPC is active on the running cluster:
#
#   [1/4] license: which key the config hands the brokers (never the value)
#   [2/4] Intelligent Replication: the effective broker config
#         (kafka-configs --describe --all on the first broker), else the
#         StatefulSet env / Kafka CR configOverrides; plus the last broker log
#         lines that mention it
#   [3/4] Multi-Tenancy: Kafka CR spec/status.multiTenant and the tenants
#         (LogicalKafkaCluster) with their bootstrap endpoints
#   [4/4] gateway: replicas, Gateway CR phase (operator mode), /livez
#
# Usage:
#   ./1.2_cpc_status.sh [--log-lines N]
#
# Options:
#   --log-lines N   broker log lines to search for IR messages (default 2000)
#   -h, --help      this text
#
# Exit status: 0 when every requested feature is active, 1 otherwise.
# ==============================================================================

LOG_LINES=2000
while (( $# > 0 )); do
    case "$1" in
        --log-lines) h_need_value "$1" "${2:-}"; LOG_LINES="$2"; shift 2 ;;
        -h|--help)   cpcl_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done

cpcl_require_helpers
cpcl_defaults
eval "${OC_LOGIN:-true}"

NS="${PROJECT_CONFLUENT_SERVER:-}"
MODE="$(cpcl_mode)"
if ! cpc_configured; then
    echo "[ERROR] Confluent Private Cloud is not configured (no CPC block in confluent_vars.sh)." >&2
    exit 1
fi
if [[ -z "${NS}" ]] || ! oc get namespace "${NS}" >/dev/null 2>&1; then
    echo "[ERROR] Project '${NS}' does not exist." >&2
    exit 1
fi

_ok=true
_not_active() { _ok=false; }

echo "=============================================================================="
echo " Confluent Private Cloud status - project '${NS}' (${MODE} mode)"
echo "=============================================================================="
if cpc_enabled; then
    echo "  CONFLUENT_PRIVATE_CLOUD_ENABLED=true"
else
    echo "  CONFLUENT_PRIVATE_CLOUD_ENABLED=${CONFLUENT_PRIVATE_CLOUD_ENABLED:-} - CPC is not promoted (1.1_cpc_promote.sh); nothing is requested."
fi
echo ""

# ------------------------------------------------------------------------------
echo "[1/4] License"
if ! cpc_enabled; then
    _state="empty"; [[ -n "${CONFLUENT_LICENSE_KEY:-}" ]] && _state="set"
    printf '  %-18s %s\n' "brokers" "platform license (CONFLUENT_LICENSE_KEY ${_state}; value not shown)"
elif [[ -n "${CONFLUENT_CPC_LICENSE_KEY:-}" ]]; then
    printf '  %-18s %s\n' "brokers" "CPC key (CONFLUENT_CPC_LICENSE_KEY is set; value not shown)"
elif [[ -n "${CONFLUENT_LICENSE_KEY:-}" ]]; then
    printf '  %-18s %s\n' "brokers" "CONFLUENT_LICENSE_KEY (fallback; no CPC key set - CPC features need a CPC entitlement)"
else
    printf '  %-18s %s\n' "brokers" "no key configured - stored license or trial"
fi

# ------------------------------------------------------------------------------
# IR: effective config inside the first broker, with the admin client config the
# platform uses for its own kafka-configs calls (confluent_kafka_security.sh).
# ------------------------------------------------------------------------------
echo "[2/4] Intelligent Replication"
_ir_want=false
cpc_ir_enabled && _ir_want=true
cpcl_broker_pod; read -r _pod _ctr <<< "${REPLY}"
_cargs=()
[[ "${_ctr}" != "-" ]] && _cargs=(-c "${_ctr}")
if [[ "${MODE}" == operator ]]; then _port=9071 _bid=0 _trust="/mnt/sslcerts/cacerts.pem"
else _port="${CONFLUENT_BROKER_INTERNAL_PORT}" _bid=1 _trust="/etc/confluent/internal-tls/ca.crt"; fi

_ir_effective="" _ir_source=""
if oc get pod "${_pod}" -n "${NS}" >/dev/null 2>&1; then
    source "${CPCL_PLATFORM_DIR}/confluent_kafka_security.sh" >/dev/null 2>&1 || true
    _cfg=()
    if (( ${+functions[kafka_pod_internal_security]} )); then
        read -r _proto _mech <<< "$(kafka_pod_internal_security "${NS}" "${_pod}" 2>/dev/null)"
        if [[ "${_proto:-PLAINTEXT}" == SASL_* ]]; then
            _admin_pw="$(kafka_secret_credentials "${NS}" 2>/dev/null | sed -n "s/^${CONFLUENT_SASL_ADMIN_USER}=//p" | head -1)"
            [[ "${_proto}" == SASL_SSL ]] || _trust=""
            # Over stdin into a 0600 file in the pod, never on a command line (same as kafka_register_scram_users).
            if kafka_client_properties "${_proto}" "${_mech}" "${CONFLUENT_SASL_ADMIN_USER}" "${_admin_pw}" "${_trust}" \
                    | oc exec -i "${_pod}" "${_cargs[@]}" -n "${NS}" -- sh -c 'umask 077; cat > /tmp/.cpc-status.properties' >/dev/null 2>&1; then
                _cfg=(--command-config /tmp/.cpc-status.properties)
            fi
            unset _admin_pw
        fi
    fi
    _desc="$(oc exec "${_pod}" "${_cargs[@]}" -n "${NS}" -- kafka-configs --bootstrap-server "localhost:${_port}" "${_cfg[@]}" \
        --entity-type brokers --entity-name "${_bid}" --describe --all 2>/dev/null | grep 'intelligent.replication' || true)"
    (( ${#_cfg} )) && oc exec "${_pod}" "${_cargs[@]}" -n "${NS}" -- rm -f /tmp/.cpc-status.properties >/dev/null 2>&1
    if [[ -n "${_desc}" ]]; then
        _ir_source="effective broker config (kafka-configs on ${_pod}, broker ${_bid})"
        _ir_effective="$(print -r -- "${_desc}" | sed -n 's/^[[:space:]]*confluent\.intelligent\.replication\.enable=\([a-zA-Z]*\).*/\1/p' | head -1)"
        print -r -- "${_desc}" | sed 's/^[[:space:]]*/    /' | cut -c1-160
    fi
fi
if [[ -z "${_ir_source}" ]]; then
    # Fallback: what the platform renders (not verified on a running broker).
    if [[ "${MODE}" == operator ]]; then
        _over="$(oc get "${CPCL_KAFKA_RES}" kafka -n "${NS}" -o jsonpath='{.spec.configOverrides.server}' 2>/dev/null || true)"
        [[ "${_over}" == *"confluent.intelligent.replication.enable=true"* ]] && _ir_effective=true || _ir_effective=false
        _ir_source="Kafka CR configOverrides (broker not queried)"
    else
        _env="$(oc get statefulset broker -n "${NS}" \
            -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="KAFKA_CONFLUENT_INTELLIGENT_REPLICATION_ENABLE")].value}' 2>/dev/null || true)"
        _ir_effective="${_env:-false}"
        _ir_source="StatefulSet env (broker not queried)"
    fi
fi
# The config can say true while the broker refused it at start-up (live itz-bqahlr,
# CP 8.4.1 on an Enterprise trial): "Intelligent replication requires a Confluent
# Private Cloud (CPC) license. Disabling intelligent replication." - check the
# whole log of the current container, not just the tail.
# (count, not grep -q: under pipefail an early grep exit fails the pipeline)
_ir_refused="$(oc logs "${_pod}" "${_cargs[@]}" -n "${NS}" 2>/dev/null | grep -c 'Disabling intelligent replication' || true)"
if [[ "${_ir_effective}" == true && "${_ir_refused:-0}" != 0 ]]; then
    _ir_effective=false
    _ir_source="${_ir_source}; the broker disabled it at start-up: no CPC license"
fi
printf '  %-18s %s\n' "requested" "${_ir_want}" "effective" "${_ir_effective:-unknown} - ${_ir_source}"
if ${_ir_want} && [[ "${_ir_effective}" != true ]]; then
    echo "  [WARN] Intelligent Replication is requested but not active (license entitlement? metadata.version >= 4_1_IV1? broker roll done?)."
    _not_active
fi
_logs="$(oc logs "${_pod}" "${_cargs[@]}" -n "${NS}" --tail="${LOG_LINES}" 2>/dev/null | grep -i 'ntelligent' | tail -n 5 || true)"
if [[ -n "${_logs}" ]]; then
    echo "  last broker log lines mentioning it (${_pod}):"
    print -r -- "${_logs}" | cut -c1-200 | sed 's/^/    /'
else
    echo "  no broker log line mentions Intelligent Replication (last ${LOG_LINES} lines of ${_pod})."
fi

# ------------------------------------------------------------------------------
echo "[3/4] Multi-Tenancy"
_mt_want=false
cpc_mt_enabled && _mt_want=true
if [[ "${MODE}" != operator ]]; then
    printf '  %-18s %s\n' "state" "not available in scripts mode"
    if cpc_enabled && cpc_flag CONFLUENT_CPC_MULTI_TENANCY false; then
        echo "  [BLOCKED] CONFLUENT_CPC_MULTI_TENANCY=true needs operator mode."
        _not_active
    fi
else
    _spec="$(oc get "${CPCL_KAFKA_RES}" kafka -n "${NS}" -o jsonpath='{.spec.multiTenant.enabled}' 2>/dev/null || true)"
    _status="$(oc get "${CPCL_KAFKA_RES}" kafka -n "${NS}" -o jsonpath='{.status.multiTenant}' 2>/dev/null || true)"
    printf '  %-18s %s\n' "requested" "${_mt_want}" "spec" "${_spec:-false}" "status" "${_status:-none}"
    _mt_active=false
    [[ "${_spec}" == true && "${(L)_status}" != *false* ]] && _mt_active=true
    if ${_mt_want} && ! ${_mt_active}; then
        echo "  [WARN] Multi-Tenancy is requested but not active."
        _not_active
    fi
    echo "  tenants (LogicalKafkaCluster):"
    cpcl_lkc_list "${NS}"
fi

# ------------------------------------------------------------------------------
echo "[4/4] Gateway"
if cpc_gateway_enabled; then
    if ! cpcl_gateway_status "${NS}"; then
        echo "  [WARN] The gateway is requested but not ready."
        _not_active
    fi
elif cpcl_gateway_present "${NS}"; then
    echo "  not requested, but gateway objects exist:"
    cpcl_gateway_status "${NS}" || true
else
    printf '  %-18s %s\n' "state" "not requested"
fi

echo ""
if ${_ok}; then
    echo "[INFO] Every requested Confluent Private Cloud feature is active."
    exit 0
fi
echo "[WARN] One or more requested Confluent Private Cloud features are not active (see above)."
exit 1
