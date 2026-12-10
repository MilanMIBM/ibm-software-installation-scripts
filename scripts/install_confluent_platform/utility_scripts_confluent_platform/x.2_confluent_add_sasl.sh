#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

SECONDS=0
trap '(( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
: "${ENV_TARGET:=confluent}"
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; source "${_b}/env_bootstrap.sh"; unset _b
source "${_CP4D_REPO_ROOT}/src/helpers/confluent_helpers.sh"

# ==============================================================================
# Confluent Platform - SASL authentication for Kafka clients
# ------------------------------------------------------------------------------
# Turns on SASL on the broker listeners and mints per-client credentials. This
# is a DIFFERENT axis from the web UI auth in the other x.2 scripts: those
# protect Control Center, this protects the Kafka protocol, which is otherwise
# open to anyone who can reach port 29092.
#
# What is configured comes from confluent_vars.sh (or the flags below):
#   CONFLUENT_SASL_PROTOCOL    SASL_PLAINTEXT (default) | SASL_SSL
#   CONFLUENT_SASL_MECHANISM   SCRAM-SHA-512 (default) | SCRAM-SHA-256 | PLAIN -
#                              what broker-to-broker traffic and the components use
#   CONFLUENT_INTERNAL_KAFKA_SASL_MECHANISMS   what the in-cluster listeners
#                              accept, default PLAIN,SCRAM-SHA-512
#   CONFLUENT_EXTERNAL_KAFKA_SASL_MECHANISMS   what the EXTERNAL listener
#                              accepts, default PLAIN,SCRAM-SHA-512
#
# SCRAM stores credentials in Kafka's own metadata, so clients are added and
# revoked with kafka-configs while the brokers run, and the password never
# crosses the wire. PLAIN validates against a static user list built from the
# credentials secret when each broker starts, so adding a client rolls the
# brokers, and the password is sent as-is - use it with SASL_SSL.
#
# Listener layout after this runs:
#   CONTROLLER  (29093) PLAINTEXT  - KRaft quorum, never leaves the pod network
#   PLAINTEXT   (29092) <protocol> - platform components and in-cluster apps
#   PLAINTEXT_HOST (9092) <protocol> - same, via the broker Service
#
# SASL_PLAINTEXT authenticates but does not encrypt; SCRAM's challenge-response
# keeps the password itself off the wire, PLAIN does not. SASL_SSL adds TLS from
# a private CA generated into CONFLUENT_INTERNAL_TLS_SECRET; clients trust it
# via configs/confluent_platform_config/confluent_kafka_internal_ca.crt.
#
# DISRUPTIVE: every broker restarts, and every component is reconfigured. Topic
# data is preserved.
#
# Operator mode (CFK) and the admin / inter-broker password: CFK rolls the
# brokers one at a time, so a new admin password would leave the cluster split
# between old and new inter-broker passwords mid-roll. --rotate therefore
# rotates the client users only there. --rotate-admin rotates the admin
# password as a planned FULL OUTAGE:
#   1. new admin password into CONFLUENT_SASL_SECRET (the old one is kept in
#      memory only, to roll back)
#   2. re-derive the CFK secrets (confluent-sasl-cfk-server / -client)
#   3. wait until CFK has rewritten the listener apikeys secrets with it
#      (force-reconcile after 60s); if it never does, restore the old password
#      and stop BEFORE anything restarts
#   4. delete every KRaft controller and every broker pod at once, so no broker
#      ever runs with a mixed inter-broker password; wait until all are Ready
#   5. CONFLUENT_OPERATOR_SASL_IMPL=scram: re-register the SCRAM credentials
#   6. restart every component (Schema Registry, Connect, ksqlDB, REST Proxy,
#      Control Center) and wait until Ready
#   7. verify on the internal listener: old password refused, new one accepted
# then the local client files are rewritten as on every run. Kafka is DOWN for
# every client from step 4 until the brokers are Ready again.
#
# Usage:
#   ./x.2_confluent_add_sasl.sh [--clients a,b,c] [--rotate] [--rotate-admin]
#                               [--disable]
#                               [--protocol P] [--mechanism M]
#                               [--internal-mechanisms M[,M]]
#                               [--external-mechanisms M[,M]] [--rotate-tls]
#                               [--yes] [--dry-run] [--no-status]
#
#   --clients a,b,c          application client names to provision (default:
#                            from CONFLUENT_SASL_CLIENTS)
#   --rotate                 regenerate all SASL passwords (operator mode: the
#                            client passwords only, see above)
#   --rotate-admin           operator mode: regenerate the admin / inter-broker
#                            password with a FULL OUTAGE (all brokers and
#                            controllers restart at once). Needs --yes or an
#                            interactive confirmation. Combine with --rotate to
#                            rotate the client passwords in the same outage.
#   --disable                revert the listeners to PLAINTEXT, keep the credentials
#   --protocol P             in-cluster protocol: SASL_PLAINTEXT or SASL_SSL
#   --mechanism M            mechanism the platform uses (inter-broker, components):
#                            SCRAM-SHA-512, SCRAM-SHA-256 or PLAIN
#   --internal-mechanisms L  mechanisms the in-cluster listeners accept, comma-separated
#   --external-mechanisms L  EXTERNAL listener mechanisms, comma-separated
#   --rotate-tls             regenerate the in-cluster CA and broker certificate
#   --yes                    skip the confirmation prompt
#   --dry-run                report what would change, change nothing
#   --no-status              skip the closing status report
#
# --protocol/--mechanism/--internal-mechanisms/--external-mechanisms are written back to
# confluent_vars.sh. They have to be: 1.1_confluent_install.sh re-reads that
# file, and a later run that reverted the mechanism would lock every client out.
#
# --rotate-admin timeouts (seconds, environment): CONFLUENT_SASL_APIKEYS_TIMEOUT
# (CFK rewrites the apikeys secrets, default 300), CONFLUENT_SASL_RESTART_TIMEOUT
# (pods Ready after the restarts, default 1200).
# ==============================================================================

ROTATE=false
ROTATE_ADMIN=false
DISABLE=false
ASSUME_YES=true
# --rotate-admin is a full outage: only an explicit --yes skips its own confirmation (ASSUME_YES defaults to true).
YES_GIVEN=false
DRY_RUN=false
RUN_STATUS=true
CLIENTS_OVERRIDE=""
ROTATE_TLS=false
# Security settings given as flags; persisted to confluent_vars.sh below.
typeset -A _SET

while (( $# > 0 )); do
    case "$1" in
        --clients)   h_need_value "$1" "${2:-}"; CLIENTS_OVERRIDE="$2"; shift 2 ;;
        --rotate)    ROTATE=true; shift ;;
        --rotate-admin) ROTATE_ADMIN=true; shift ;;
        --disable)   DISABLE=true; shift ;;
        --protocol)  h_need_value "$1" "${2:-}"; _SET[CONFLUENT_SASL_PROTOCOL]="$2"; shift 2 ;;
        --mechanism) h_need_value "$1" "${2:-}"; _SET[CONFLUENT_SASL_MECHANISM]="$2"; shift 2 ;;
        --internal-mechanisms)
                     h_need_value "$1" "${2:-}"; _SET[CONFLUENT_INTERNAL_KAFKA_SASL_MECHANISMS]="$2"; shift 2 ;;
        --external-mechanisms)
                     h_need_value "$1" "${2:-}"; _SET[CONFLUENT_EXTERNAL_KAFKA_SASL_MECHANISMS]="$2"; shift 2 ;;
        --rotate-tls) ROTATE_TLS=true; shift ;;
        --yes|-y)    ASSUME_YES=true; YES_GIVEN=true; shift ;;
        --dry-run)   DRY_RUN=true; shift ;;
        --no-status) RUN_STATUS=false; shift ;;
        # From the title line to the closing rule of the header block.
        -h|--help)   sed -n '16,/^# =====/p' "$0" | sed '$d' | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Try --help." >&2; exit 1 ;;
    esac
done

if $DISABLE && { $ROTATE || $ROTATE_ADMIN || [[ -n "${CLIENTS_OVERRIDE}" ]]; }; then
    echo "[ERROR] --disable cannot be combined with --rotate, --rotate-admin or --clients." >&2
    exit 1
fi
if $ROTATE_ADMIN && { (( ${#_SET} )) || $ROTATE_TLS; }; then
    # --rotate-admin restarts the pods with the CRs as they are; it never re-renders them (no 1.1 run).
    echo "[ERROR] --rotate-admin cannot be combined with --protocol, --mechanism, --internal-mechanisms," >&2
    echo "[ERROR] --external-mechanisms or --rotate-tls. Change those in a separate run first." >&2
    exit 1
fi

INSTALL="${SCRIPT_DIR}/../1.1_confluent_install.sh"
STATUS="${SCRIPT_DIR}/../1.2_confluent_status.sh"
[[ -f "${INSTALL}" ]] || { echo "[ERROR] Not found: ${INSTALL}" >&2; exit 1; }

eval "${OC_LOGIN}"
cf_operator_guard platform || exit $?

NS="${PROJECT_CONFLUENT_SERVER}"
: "${CONFLUENT_SASL_ADMIN_USER:=confluent-admin}"
: "${CONFLUENT_SASL_SECRET:=confluent-sasl}"
: "${CONFLUENT_SASL_CLIENTS:=app-client}"
: "${CONFLUENT_BROKER_INTERNAL_PORT:=29092}"
[[ -n "${CLIENTS_OVERRIDE}" ]] && CONFLUENT_SASL_CLIENTS="${CLIENTS_OVERRIDE}"
for _k in "${(@k)_SET}"; do typeset -gx "${_k}=${_SET[$_k]}"; done
if cf_is_operator_mode; then
    # CFK components authenticate with native PLAIN only (contract D10); SCRAM on the listeners needs the
    # configOverrides implementation (plan 15.6). Unset values take the operator-mode defaults.
    : "${CONFLUENT_SASL_MECHANISM:=PLAIN}"
    if [[ "${CONFLUENT_SASL_MECHANISM:u}" != PLAIN ]]; then
        echo "[ERROR] Operator mode uses SASL/PLAIN for the platform (CFK components support PLAIN only);" >&2
        echo "[ERROR] --mechanism / CONFLUENT_SASL_MECHANISM='${CONFLUENT_SASL_MECHANISM}' is not possible. Use --mechanism PLAIN." >&2
        exit 1
    fi
    if [[ "$(cfo_sasl_impl)" == plain ]]; then
        : "${CONFLUENT_INTERNAL_KAFKA_SASL_MECHANISMS:=PLAIN}"
        : "${CONFLUENT_EXTERNAL_KAFKA_SASL_MECHANISMS:=PLAIN}"
        if [[ "${CONFLUENT_INTERNAL_KAFKA_SASL_MECHANISMS:u},${CONFLUENT_EXTERNAL_KAFKA_SASL_MECHANISMS:u}" == *SCRAM* ]]; then
            echo "[ERROR] SCRAM needs CONFLUENT_OPERATOR_SASL_IMPL=scram (configOverrides; outside Confluent Support) or use PLAIN" >&2
            exit 1
        fi
    fi
    export CONFLUENT_SASL_MECHANISM CONFLUENT_INTERNAL_KAFKA_SASL_MECHANISMS CONFLUENT_EXTERNAL_KAFKA_SASL_MECHANISMS
elif $ROTATE_ADMIN; then
    echo "[ERROR] --rotate-admin is for operator mode (CFK). In scripts mode --rotate already rotates the admin password." >&2
    exit 1
fi
source "${SCRIPT_DIR}/../confluent_kafka_security.sh"
if ! $DISABLE; then
    kafka_security_validate || exit 1
fi

REPO_ROOT="$(cd "${SCRIPT_DIR}" && while [[ ! -f pyproject.toml ]]; do cd ..; done && pwd)"
VARS_FILE="${CONFIGS_ROOT:-${REPO_ROOT}/configs}/confluent_platform_config/confluent_vars.sh"

# persist_var <name> <value> - rewrite (or append) one export in confluent_vars.sh.
persist_var() {
    local name="$1" value="$2"
    [[ -f "${VARS_FILE}" ]] || return 0
    if grep -qE "^export ${name}=" "${VARS_FILE}"; then
        # Values are validated above to [A-Z0-9_,-], so they are sed-safe.
        sed -i.bak -E "s|^export ${name}=.*|export ${name}=\"${value}\"|" "${VARS_FILE}"
        rm -f "${VARS_FILE}.bak"
    else
        printf '\nexport %s="%s"\n' "${name}" "${value}" >> "${VARS_FILE}"
    fi
    echo "[INFO] ${name}=${value} saved to ${VARS_FILE##*/}."
}

oc get namespace "${NS}" &>/dev/null || { echo "[ERROR] Project '${NS}' does not exist." >&2; exit 1; }

if cf_is_operator_mode; then
    # State from the Kafka CR's listeners (cf_live_security), not from a broker StatefulSet.
    read -r _live_proto _live_mech _live_rest <<< "$(cf_live_security "${NS}")"
    case "${_live_proto}" in
        SASL_*) _state="SASL enabled (${_live_proto} / ${_live_mech})" ;;
        *)      _state="PLAINTEXT - Kafka is open to anyone who can reach it" ;;
    esac
else
_current="$(oc get sts broker -n "${NS}" \
    -o jsonpath='{.spec.template.spec.containers[0].env[?(@.name=="KAFKA_LISTENER_SECURITY_PROTOCOL_MAP")].value}' 2>/dev/null || true)"
case "${_current}" in
    *SASL*) read -r _live_proto _live_mech <<< "$(kafka_pod_internal_security "${NS}" broker-0)"
            _state="SASL enabled (${_live_proto} / ${_live_mech})" ;;
    *)      _state="PLAINTEXT - Kafka is open to anyone who can reach it" ;;
esac
fi

_client_list="${CONFLUENT_SASL_CLIENTS//,/ }"

if $ROTATE && ! $ROTATE_ADMIN && cf_is_operator_mode; then
    # Operator mode: CFK rolls the brokers one at a time, so a new admin (inter-broker) password would leave
    # the cluster split between old and new passwords mid-roll. --rotate rotates the client users only.
    if [[ -z "${_client_list//[[:space:]]/}" ]]; then
        echo "[ERROR] Operator mode: --rotate rotates client passwords only, and no client users are configured" >&2
        echo "[ERROR] (CONFLUENT_SASL_CLIENTS / --clients is empty). Nothing to rotate." >&2
        exit 1
    fi
    echo "[INFO] Operator mode: --rotate regenerates the client passwords only (${_client_list})."
    echo "[WARN] The admin / inter-broker password ('${CONFLUENT_SASL_ADMIN_USER}') is NOT rotated: the rolling restart"
    echo "[WARN] would run brokers with mixed inter-broker passwords. Rotate it with --rotate-admin, a planned full"
    echo "[WARN] outage (every broker and controller restarts at once)."
fi

if $ROTATE_ADMIN; then
    # Needs a cluster that already authenticates with the admin password (contract: SASL on the Kafka CR).
    if [[ "${_live_proto}" != SASL_* ]]; then
        echo "[ERROR] --rotate-admin needs SASL enabled on the Kafka CR (now: ${_state}). Enable it first (no --rotate-admin)." >&2
        exit 1
    fi
    if [[ -z "$(oc get secret "${CONFLUENT_SASL_SECRET}" -n "${NS}" \
            -o jsonpath="{.data.${CONFLUENT_SASL_ADMIN_USER}}" 2>/dev/null || true)" ]]; then
        echo "[ERROR] Secret '${CONFLUENT_SASL_SECRET}' has no entry for '${CONFLUENT_SASL_ADMIN_USER}'; nothing to rotate." >&2
        exit 1
    fi
    echo "[INFO] Operator mode: --rotate-admin regenerates the admin / inter-broker password ('${CONFLUENT_SASL_ADMIN_USER}')"
    if $ROTATE; then
        echo "[INFO] and, with --rotate, the client passwords (${_client_list})."
    else
        echo "[INFO] only; client passwords are kept (add --rotate to rotate them in the same outage)."
    fi
    echo "[WARN] FULL OUTAGE: every KRaft controller and every broker restarts at once, then every component."
fi

echo "=============================================================================="
echo " Kafka client authentication (SASL) - project '${NS}'"
echo "=============================================================================="
echo "  current : ${_state}"
if $DISABLE; then
    echo "  target  : PLAINTEXT (authentication removed)"
else
    echo "  target  : ${CONFLUENT_SASL_PROTOCOL} in-cluster, accepting $(kafka_internal_mechanisms)"
    echo "            (brokers and components use ${CONFLUENT_SASL_MECHANISM})"
    echo "            SASL_SSL / ${CONFLUENT_EXTERNAL_KAFKA_SASL_MECHANISMS} on the EXTERNAL listener (when enabled)"
    echo "  admin   : ${CONFLUENT_SASL_ADMIN_USER} (used by the platform components)"
    echo "  clients : ${_client_list}"
fi
if $ROTATE_ADMIN; then
    echo "  restarts: FULL OUTAGE - all KRaft controllers and all brokers at once, then every component"
    echo "            (topic data is kept; no 1.1 run, the CRs are not changed)"
else
    echo "  restarts: all ${CONFLUENT_BROKER_REPLICAS:-?} brokers and every component (topic data is kept)"
fi
echo ""

if $DRY_RUN; then
    if $ROTATE_ADMIN; then
        echo "[INFO] --rotate-admin would:"
        echo "  1. write a new '${CONFLUENT_SASL_ADMIN_USER}' password$($ROTATE && echo ' and new client passwords') into secret '${CONFLUENT_SASL_SECRET}'"
        echo "  2. re-derive ${CFO_SASL_SERVER_SECRET:-confluent-sasl-cfk-server} / ${CFO_SASL_CLIENT_SECRET:-confluent-sasl-cfk-client}"
        echo "  3. wait for the listener apikeys secrets to carry it (force-reconcile after 60s; roll back if never)"
        echo "  4. delete every ${CF_KRAFT_CR:-kraftcontroller} and ${CF_KAFKA_CR:-kafka} pod at once and wait until Ready"
        [[ "$(cfo_sasl_impl)" == scram ]] && echo "  5. re-register the SCRAM credentials"
        echo "  6. restart the component pods and wait until Ready"
        echo "  7. verify on the internal listener: old password refused, new one accepted"
    fi
    echo "[INFO] --dry-run: no changes made."
    exit 0
fi

if $ROTATE_ADMIN && ! $YES_GIVEN; then
    if [[ ! -t 0 ]]; then
        echo "[ERROR] --rotate-admin causes a full Kafka outage; pass --yes to run it without a terminal." >&2
        exit 1
    fi
    echo "--rotate-admin is a FULL OUTAGE: every KRaft controller and every broker in '${NS}' is deleted at once."
    echo "Kafka is unavailable to every client until the brokers are Ready again, then every component restarts."
    h_confirm "Take Kafka down and rotate the '${CONFLUENT_SASL_ADMIN_USER}' password?" || { echo "[INFO] Aborted."; exit 0; }
    echo ""
fi

if ! $ASSUME_YES; then
    if $DISABLE; then
        echo "This REMOVES Kafka authentication: any client that can reach the brokers may connect."
    else
        echo "This restarts every broker and component. Clients using the old settings will fail until reconfigured."
    fi
    cf_continue_or_abort
fi

# ------------------------------------------------------------------------------
# Step 1 - credentials
# ------------------------------------------------------------------------------
echo "------------------------------------------------------------------------------"
echo " Step 1/3: credentials"
echo "------------------------------------------------------------------------------"

for _k in "${(@ok)_SET}"; do persist_var "${_k}" "${(P)_k}"; done

gen_pw() { LC_ALL=C head -c 4096 /dev/urandom | LC_ALL=C tr -dc 'A-Za-z0-9._~-' | cut -c1-24; }

if $DISABLE; then
    export CONFLUENT_SASL_ENABLED="false"
    echo "[INFO] SASL will be disabled; credentials in secret '${CONFLUENT_SASL_SECRET}' are left in place"
    echo "[INFO] so they can be reused if you re-enable it. Delete the secret to discard them."
else
    export CONFLUENT_SASL_ENABLED="true"

    # The admin password the RUNNING cluster knows, captured before a rotation
    # overwrites the secret: registering the new SCRAM credentials has to
    # authenticate with the old one.
    _auth_pw="$(oc get secret "${CONFLUENT_SASL_SECRET}" -n "${NS}" \
        -o jsonpath="{.data.${CONFLUENT_SASL_ADMIN_USER}}" 2>/dev/null | base64 --decode 2>/dev/null || true)"

    # Reuse stored passwords unless rotating, so existing clients keep working.
    # _old_pw keeps the stored values in memory only, so --rotate-admin can put them back.
    typeset -A _pw _old_pw
    for _u in "${CONFLUENT_SASL_ADMIN_USER}" ${=_client_list}; do
        _existing="$(oc get secret "${CONFLUENT_SASL_SECRET}" -n "${NS}" \
            -o jsonpath="{.data.${_u}}" 2>/dev/null | base64 --decode 2>/dev/null || true)"
        [[ -n "${_existing}" ]] && _old_pw[$_u]="${_existing}"
        _regen=${ROTATE}
        if [[ "${_u}" == "${CONFLUENT_SASL_ADMIN_USER}" ]] && cf_is_operator_mode; then
            # Operator mode: only --rotate-admin (full outage) touches the admin / inter-broker password, see above.
            _regen=${ROTATE_ADMIN}
        fi
        if [[ -n "${_existing}" ]] && ! ${_regen}; then
            _pw[$_u]="${_existing}"
        else
            _pw[$_u]="$(gen_pw)"
        fi
    done
    unset _existing _regen
    if $ROTATE_ADMIN; then
        # Step 7 proves the old password is refused, so the new one must differ.
        while [[ "${_pw[${CONFLUENT_SASL_ADMIN_USER}]}" == "${_old_pw[${CONFLUENT_SASL_ADMIN_USER}]:-}" ]]; do
            _pw[${CONFLUENT_SASL_ADMIN_USER}]="$(gen_pw)"
        done
    fi

    _args=()
    for _u in "${(@k)_pw}"; do _args+=(--from-literal="${_u}=${_pw[$_u]}"); done
    oc create secret generic "${CONFLUENT_SASL_SECRET}" "${_args[@]}" \
        -n "${NS}" --dry-run=client -o yaml | oc apply -f - >/dev/null
    echo "[INFO] Credentials stored in secret '${CONFLUENT_SASL_SECRET}'."

    # SCRAM credentials live in Kafka metadata. They must exist BEFORE the
    # brokers restart into SASL, or the components cannot authenticate and the
    # cluster will not form. Written over whatever the brokers currently speak
    # (PLAINTEXT on a first enable, the live SASL listener when adding clients).
    # Nothing to do when no listener uses SCRAM: PLAIN reads the secret itself.
    if cf_is_operator_mode; then
        # Operator mode: the listeners keep PLAIN for the platform, so nothing breaks before the roll; the
        # SCRAM users (impl scram) are registered after 1.1 has re-derived the CFK secrets (step 2).
        :
    elif [[ -n "$(kafka_scram_mechanisms_in_use)" ]]; then
        echo "[INFO] Registering SCRAM credentials in Kafka..."
        _pairs=()
        for _u in "${(@k)_pw}"; do _pairs+=("${_u}=${_pw[$_u]}"); done
        if ! kafka_register_scram_users "${NS}" "${_auth_pw:-${_pw[${CONFLUENT_SASL_ADMIN_USER}]}}" "${_pairs[@]}"; then
            echo "[ERROR] The brokers are unchanged; nothing was broken." >&2
            exit 1
        fi
    fi

    if [[ "${CONFLUENT_SASL_PROTOCOL}" == "SASL_SSL" ]]; then
        kafka_ensure_internal_tls "${NS}" "${ROTATE_TLS}" || exit 1
    fi
fi

# ------------------------------------------------------------------------------
# Step 2 - reconfigure and restart the platform
# ------------------------------------------------------------------------------
echo ""
echo "------------------------------------------------------------------------------"
echo " Step 2/3: reconfigure brokers and components"
echo "------------------------------------------------------------------------------"

"${INSTALL}"

if cf_is_operator_mode && ! $DISABLE && [[ "$(cfo_sasl_impl)" == scram ]]; then
    # CONFLUENT_OPERATOR_SASL_IMPL=scram: SCRAM credentials live in Kafka; register them over the internal
    # listener with the (new) admin password now that the brokers run with the re-derived PLAIN secrets.
    if (( ! ${+functions[kafka_register_scram_users_cfk]} )); then
        echo "[ERROR] kafka_register_scram_users_cfk is missing from confluent_kafka_security.sh." >&2
        exit 1
    fi
    echo "[INFO] Registering SCRAM credentials in Kafka (CONFLUENT_OPERATOR_SASL_IMPL=scram)..."
    _pairs=()
    for _u in "${(@k)_pw}"; do _pairs+=("${_u}=${_pw[$_u]}"); done
    if ! kafka_register_scram_users_cfk "${NS}" "${_pw[${CONFLUENT_SASL_ADMIN_USER}]}" "${_pairs[@]}"; then
        echo "[ERROR] Registering the SCRAM users failed; PLAIN clients are unaffected." >&2
        exit 1
    fi
fi

# ------------------------------------------------------------------------------
# Step 3 - client connection details
# ------------------------------------------------------------------------------
echo ""
echo "------------------------------------------------------------------------------"
echo " Step 3/3: client configuration"
echo "------------------------------------------------------------------------------"

if $DISABLE; then
    echo "[WARN] Kafka now accepts unauthenticated connections."
elif cf_is_operator_mode; then
    # Operator mode: the same file, with the CFK bootstrap (Kafka CR status) and the CA of the active TLS source.
    OUT="${CONFIGS_ROOT:-${REPO_ROOT}/configs}/confluent_platform_config/confluent_sasl_clients.properties"
    mkdir -p "$(dirname "${OUT}")"
    _bootstrap="$(cf_bootstrap_internal "${NS}")"
    _truststore=""
    if [[ "${CONFLUENT_SASL_PROTOCOL}" == "SASL_SSL" ]]; then
        _ca_out="${CONFIGS_ROOT:-${REPO_ROOT}/configs}/confluent_platform_config/confluent_kafka_internal_ca.crt"
        cf_ca_pem "${NS}" internal > "${_ca_out}"
        _truststore="${_ca_out}"
    fi
    {
        echo "# Written by $(basename $0) on $(date -u +"%Y-%m-%dT%H:%M:%SZ")"
        echo "# Kafka client properties for the SASL-enabled cluster in '${NS}' (operator mode)."
        echo "# One block per client - copy the one you need into your client config."
        echo "# In-cluster listener: ${CONFLUENT_SASL_PROTOCOL}, accepting $(kafka_internal_mechanisms)."
        echo "# Each block uses ${CONFLUENT_SASL_MECHANISM}. To use another accepted mechanism,"
        echo "# replace BOTH sasl.* lines of the block with one of the pairs listed under it."
        echo ""
        for _u in ${=_client_list}; do
            _p="$(oc get secret "${CONFLUENT_SASL_SECRET}" -n "${NS}" -o jsonpath="{.data.${_u}}" 2>/dev/null | base64 --decode || true)"
            [[ -z "${_p}" ]] && continue
            echo "# ---- ${_u} ----"
            echo "# bootstrap.servers=${_bootstrap}"
            kafka_client_properties "${CONFLUENT_SASL_PROTOCOL}" "${CONFLUENT_SASL_MECHANISM}" \
                "${_u}" "${_p}" "${_truststore:+/path/to/confluent_kafka_internal_ca.crt}" | sed 's/^/# /'
            kafka_client_alternatives "${_u}" "${_p}" "$(kafka_internal_mechanisms)" "${CONFLUENT_SASL_MECHANISM}"
            echo ""
        done
    } > "${OUT}"
    chmod 600 "${OUT}"
    echo "[INFO] Client properties written to ${OUT##*/} (mode 600)."
    echo ""
    echo "  bootstrap.servers=${_bootstrap}"
    echo "  security.protocol=${CONFLUENT_SASL_PROTOCOL}"
    echo "  sasl.mechanism=${CONFLUENT_SASL_MECHANISM}   (the listeners accept: $(kafka_internal_mechanisms))"
    [[ -n "${_truststore}" ]] && echo "  ssl.truststore.type=PEM  (CA: ${_truststore#${REPO_ROOT}/})"
    echo ""
    echo "  Read a client's password with:"
    echo "    oc get secret ${CONFLUENT_SASL_SECRET} -n ${NS} -o jsonpath='{.data.<client>}' | base64 --decode"
    echo ""
    # The details file (1.3) carries the client security settings the other tools read.
    _details="${SCRIPT_DIR}/../1.3_confluent_get_instance_details.sh"
    if [[ -f "${_details}" ]]; then
        echo "[INFO] Refreshing confluent_instance_details.sh (1.3_confluent_get_instance_details.sh)..."
        zsh "${_details}" >/dev/null 2>&1 || echo "[WARN] Could not refresh the details file; run 1.3 by hand."
    fi
    echo "  Add a client later:  $(basename $0) --clients existing,new"
else
    OUT="${CONFIGS_ROOT:-${REPO_ROOT}/configs}/confluent_platform_config/confluent_sasl_clients.properties"
    mkdir -p "$(dirname "${OUT}")"
    _admin_pw="$(oc get secret "${CONFLUENT_SASL_SECRET}" -n "${NS}" -o jsonpath="{.data.${CONFLUENT_SASL_ADMIN_USER}}" | base64 --decode)"

    _truststore=""
    if [[ "${CONFLUENT_SASL_PROTOCOL}" == "SASL_SSL" ]]; then
        _ca_out="${CONFIGS_ROOT:-${REPO_ROOT}/configs}/confluent_platform_config/confluent_kafka_internal_ca.crt"
        oc get secret "${CONFLUENT_INTERNAL_TLS_SECRET}" -n "${NS}" \
            -o jsonpath='{.data.ca\.crt}' | base64 --decode > "${_ca_out}"
        _truststore="${_ca_out}"
    fi

    {
        echo "# Written by $(basename $0) on $(date -u +"%Y-%m-%dT%H:%M:%SZ")"
        echo "# Kafka client properties for the SASL-enabled cluster in '${NS}'."
        echo "# One block per client - copy the one you need into your client config."
        echo "# In-cluster listener: ${CONFLUENT_SASL_PROTOCOL}, accepting $(kafka_internal_mechanisms)."
        echo "# Each block uses ${CONFLUENT_SASL_MECHANISM}. To use another accepted mechanism,"
        echo "# replace BOTH sasl.* lines of the block with one of the pairs listed under it."
        echo ""
        for _u in ${=_client_list}; do
            _p="$(oc get secret "${CONFLUENT_SASL_SECRET}" -n "${NS}" -o jsonpath="{.data.${_u}}" 2>/dev/null | base64 --decode || true)"
            [[ -z "${_p}" ]] && continue
            echo "# ---- ${_u} ----"
            echo "# bootstrap.servers=broker-headless.${NS}.svc.cluster.local:${CONFLUENT_BROKER_INTERNAL_PORT}"
            kafka_client_properties "${CONFLUENT_SASL_PROTOCOL}" "${CONFLUENT_SASL_MECHANISM}" \
                "${_u}" "${_p}" "${_truststore:+/path/to/confluent_kafka_internal_ca.crt}" | sed 's/^/# /'
            # One ready-made pair per other accepted mechanism.
            kafka_client_alternatives "${_u}" "${_p}" "$(kafka_internal_mechanisms)" "${CONFLUENT_SASL_MECHANISM}"
            echo ""
        done
    } > "${OUT}"
    chmod 600 "${OUT}"

    echo "[INFO] Client properties written to ${OUT##*/} (mode 600)."
    echo ""
    echo "  bootstrap.servers=broker-headless.${NS}.svc.cluster.local:${CONFLUENT_BROKER_INTERNAL_PORT}"
    echo "  security.protocol=${CONFLUENT_SASL_PROTOCOL}"
    echo "  sasl.mechanism=${CONFLUENT_SASL_MECHANISM}   (the listeners accept: $(kafka_internal_mechanisms))"
    [[ -n "${_truststore}" ]] && echo "  ssl.truststore.type=PEM  (CA: ${_truststore#${REPO_ROOT}/})"
    echo ""
    echo "  Read a client's password with:"
    echo "    oc get secret ${CONFLUENT_SASL_SECRET} -n ${NS} -o jsonpath='{.data.<client>}' | base64 --decode"
    echo ""
    echo "  Add a client later:  $(basename $0) --clients existing,new"
fi

cf_closing_status "${RUN_STATUS}" "${STATUS}"
