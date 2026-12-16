#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

SECONDS=0
trap '(( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
source "${SCRIPT_DIR}/../../../src/helpers/common_helpers.sh"
source "${SCRIPT_DIR}/../../../src/helpers/version_resolver.sh"
source "${SCRIPT_DIR}/../../../src/helpers/confluent_helpers.sh"

# ==============================================================================
# Confluent Private Cloud (CPC) - add the CPC settings to confluent_vars.sh
# ------------------------------------------------------------------------------
# Writes the Confluent Private Cloud block into
# configs/confluent_platform_config/confluent_vars.sh, between the lines
#   # >>> confluent private cloud (added by promote_instance_to_confluent_private_cloud) >>>
#   # <<< confluent private cloud (added by promote_instance_to_confluent_private_cloud) <<<
# The block is written ONCE: hand edits inside it survive. Run again with flags
# to change single values (rewritten in place); --rewrite replaces the whole
# block with defaults + flags (the license key already saved is kept unless
# --license-key names a new one).
#
# Pure file rewrite: never sources the config, never contacts the cluster.
# The file keeps its mode (it holds secrets) - it is written in place.
#
#   ./0_cpc_prepare_template_config.sh                          # defaults: IR on, no MT, no gateway
#   ./0_cpc_prepare_template_config.sh --license-key "$KEY" --gateway
#   ./0_cpc_prepare_template_config.sh --multi-tenancy --tenants "team-a:10485760:10485760:100"
#   ./0_cpc_prepare_template_config.sh --no-ir --dry-run
#
# Options:
#   --license-key KEY          CONFLUENT_CPC_LICENSE_KEY (never echoed; empty = the
#                              platform's CONFLUENT_LICENSE_KEY)
#   --no-ir                    Intelligent Replication off (default on)
#   --ir                       Intelligent Replication on
#   --ir-threads N             confluent.intelligent.replication.push.max.threads (4)
#   --ir-threads-per-broker N  ...push.threads.per.remote.broker (1, <= --ir-threads)
#   --ir-buffer-bytes N        ...push.max.memory.buffer.bytes (209715200)
#   --multi-tenancy            Multi-Tenancy on (operator mode only)
#   --no-multi-tenancy         Multi-Tenancy off
#   --tenants SPEC             name:ingressBps:egressBps:maxPartitions[:admin-user],...
#   --gateway                  deploy the Private Cloud Gateway
#   --no-gateway               no gateway
#   --gateway-expose MODE      internal | loadbalancer | nodeport
#   --gateway-replicas N       gateway replicas (3)
#   --gateway-image IMAGE      gateway image (default from the version catalog)
#   --no-chain                 the platform full installer does NOT run the CPC chain
#   --chain                    it does (default)
#   --rewrite                  replace an existing block (defaults + flags)
#   --dry-run                  print what would be written, write nothing
#   --target-cluster NAME      use configs/clusters/NAME (multi-cluster management)
#   -h, --help                 this text
#
# Next: 1.0_cpc_preflight.sh, then 1.1_cpc_promote.sh (or
# full_installprocess-confluent_private_cloud.sh).
# ==============================================================================

REPO_ROOT="$(cd "${SCRIPT_DIR}" && while [[ ! -f pyproject.toml ]]; do cd ..; done && pwd)"

# Multi-cluster: --target-cluster NAME writes into that cluster's folder; flat configs/ stays the default.
if [[ -f "${REPO_ROOT}/src/helpers/multi_cluster_generator_args.sh" ]]; then
    source "${REPO_ROOT}/src/helpers/multi_cluster_generator_args.sh"
    MCM_GENERATOR_URL_FILES=(confluent_platform_config/confluent_vars.sh)
    mcm_generator_setup "$@" || exit 1
    set -- "${reply[@]}"
else
    mcm_generator_register() { :; }
fi
VARS_FILE="${CONFIGS_ROOT:-${REPO_ROOT}/configs}/confluent_platform_config/confluent_vars.sh"

BEGIN_MARKER="# >>> confluent private cloud (added by promote_instance_to_confluent_private_cloud) >>>"
END_MARKER="# <<< confluent private cloud (added by promote_instance_to_confluent_private_cloud) <<<"

# ------------------------------------------------------------------------------
# Arguments. FLAG[NAME]=value collects every value a flag sets.
# ------------------------------------------------------------------------------
typeset -A FLAG
typeset -a FLAG_ORDER
DRY_RUN=false
REWRITE=false
_set() { (( ${+FLAG[$1]} )) || FLAG_ORDER+=("$1"); FLAG[$1]="$2"; }

while (( $# > 0 )); do
    case "$1" in
        --license-key)           (( $# >= 2 )) || { echo "[ERROR] --license-key requires a value." >&2; exit 1; }
                                 _set CONFLUENT_CPC_LICENSE_KEY "$2"; shift 2 ;;
        --no-ir)                 _set CONFLUENT_CPC_INTELLIGENT_REPLICATION false; shift ;;
        --ir)                    _set CONFLUENT_CPC_INTELLIGENT_REPLICATION true; shift ;;
        --ir-threads)            h_need_value "$1" "${2:-}"; _set CONFLUENT_CPC_IR_PUSH_MAX_THREADS "$2"; shift 2 ;;
        --ir-threads-per-broker) h_need_value "$1" "${2:-}"; _set CONFLUENT_CPC_IR_PUSH_THREADS_PER_REMOTE_BROKER "$2"; shift 2 ;;
        --ir-buffer-bytes)       h_need_value "$1" "${2:-}"; _set CONFLUENT_CPC_IR_PUSH_MAX_MEMORY_BUFFER_BYTES "$2"; shift 2 ;;
        --multi-tenancy)         _set CONFLUENT_CPC_MULTI_TENANCY true; shift ;;
        --no-multi-tenancy)      _set CONFLUENT_CPC_MULTI_TENANCY false; shift ;;
        --tenants)               (( $# >= 2 )) || { echo "[ERROR] --tenants requires a value." >&2; exit 1; }
                                 _set CONFLUENT_CPC_TENANTS "$2"; shift 2 ;;
        --gateway)               _set CONFLUENT_CPC_GATEWAY_ENABLED true; shift ;;
        --no-gateway)            _set CONFLUENT_CPC_GATEWAY_ENABLED false; shift ;;
        --gateway-expose)        h_need_value "$1" "${2:-}"; _set CONFLUENT_CPC_GATEWAY_EXPOSE "${(L)2}"; shift 2 ;;
        --gateway-replicas)      h_need_value "$1" "${2:-}"; _set CONFLUENT_CPC_GATEWAY_REPLICAS "$2"; shift 2 ;;
        --gateway-image)         h_need_value "$1" "${2:-}"; _set CONFLUENT_CPC_GATEWAY_IMAGE "$2"; shift 2 ;;
        --no-chain)              _set CONFLUENT_CPC_CHAIN false; shift ;;
        --chain)                 _set CONFLUENT_CPC_CHAIN true; shift ;;
        --rewrite)               REWRITE=true; shift ;;
        --dry-run)               DRY_RUN=true; shift ;;
        -h|--help)               awk '/^# =+$/ { n++; next } n == 1' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done

# ------------------------------------------------------------------------------
# Validation of the flag values (the full rules run later in cpc_check_config).
# ------------------------------------------------------------------------------
_err=0
for _k in CONFLUENT_CPC_IR_PUSH_MAX_THREADS CONFLUENT_CPC_IR_PUSH_THREADS_PER_REMOTE_BROKER \
          CONFLUENT_CPC_IR_PUSH_MAX_MEMORY_BUFFER_BYTES CONFLUENT_CPC_GATEWAY_REPLICAS; do
    if (( ${+FLAG[$_k]} )) && [[ "${FLAG[$_k]}" != <1-> ]]; then
        echo "[ERROR] ${_k} must be a positive integer (got '${FLAG[$_k]}')." >&2; _err=1
    fi
done
if (( ${+FLAG[CONFLUENT_CPC_GATEWAY_EXPOSE]} )) && [[ "${FLAG[CONFLUENT_CPC_GATEWAY_EXPOSE]}" != (internal|loadbalancer|nodeport) ]]; then
    echo "[ERROR] --gateway-expose expects internal, loadbalancer or nodeport (got '${FLAG[CONFLUENT_CPC_GATEWAY_EXPOSE]}')." >&2; _err=1
fi
if [[ -n "${FLAG[CONFLUENT_CPC_TENANTS]:-}" ]]; then
    for _t in ${(s:,:)FLAG[CONFLUENT_CPC_TENANTS]}; do
        if [[ ! "${_t}" =~ '^[a-z0-9]([a-z0-9-]*[a-z0-9])?:[0-9]*:[0-9]*:[0-9]*(:[A-Za-z0-9_.@-]+)?$' ]]; then
            echo "[ERROR] --tenants entry '${_t}' is not name:ingressBps:egressBps:maxPartitions[:admin-user]." >&2; _err=1
        fi
    done
fi
for _k in "${FLAG_ORDER[@]}"; do
    # Values are written inside double quotes: nothing that a sourced shell would expand or end early.
    if [[ "${FLAG[$_k]}" == *[\"\\\`\$\|]* || "${FLAG[$_k]}" == *$'\n'* ]]; then
        if [[ "${_k}" == CONFLUENT_CPC_LICENSE_KEY ]]; then
            echo "[ERROR] --license-key contains a character that cannot be saved safely (\" \\ \` \$ | or a newline)." >&2
        else
            echo "[ERROR] ${_k}: the value contains a character that cannot be saved safely (\" \\ \` \$ | or a newline)." >&2
        fi
        _err=1
    fi
done
(( _err == 0 )) || exit 1

# Shown instead of a value: the license key is never echoed back.
_shown() { [[ "$1" == CONFLUENT_CPC_LICENSE_KEY ]] && { [[ -n "$2" ]] && print -r -- "(set)" || print -r -- "(empty)"; } || print -r -- "$2"; }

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

# ------------------------------------------------------------------------------
# Existing block, no --rewrite: only the values given as flags change.
# ------------------------------------------------------------------------------
if _block_present && ! ${REWRITE}; then
    if (( ! ${#FLAG_ORDER} )); then
        echo "[INFO] The Confluent Private Cloud block is already in ${VARS_FILE##*/} - nothing changed."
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
        # cf_persist_var prints the value it saved: silenced, the line below says what changed.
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
_gw_image="$(vr_catalog confluent/cpc/gateway_image 2>/dev/null || true)"
V=(
    CONFLUENT_PRIVATE_CLOUD_ENABLED true
    CONFLUENT_CPC_CHAIN true
    CONFLUENT_CPC_LICENSE_KEY ""
    CONFLUENT_CPC_INTELLIGENT_REPLICATION true
    CONFLUENT_CPC_IR_PUSH_MAX_THREADS 4
    CONFLUENT_CPC_IR_PUSH_THREADS_PER_REMOTE_BROKER 1
    CONFLUENT_CPC_IR_PUSH_MAX_MEMORY_BUFFER_BYTES 209715200
    CONFLUENT_CPC_MULTI_TENANCY false
    CONFLUENT_CPC_MT_CREATE_TENANT_NAME_SERVICES false
    CONFLUENT_CPC_TENANTS ""
    CONFLUENT_CPC_GATEWAY_ENABLED false
    CONFLUENT_CPC_GATEWAY_IMAGE "${_gw_image:-confluentinc/cpc-gateway:1.4.0}"
    CONFLUENT_CPC_GATEWAY_NAME confluent-gateway
    CONFLUENT_CPC_GATEWAY_REPLICAS 3
    CONFLUENT_CPC_GATEWAY_CPU_REQUEST 2
    CONFLUENT_CPC_GATEWAY_CPU_LIMIT 4
    CONFLUENT_CPC_GATEWAY_MEM_REQUEST 4Gi
    CONFLUENT_CPC_GATEWAY_MEM_LIMIT 8Gi
    CONFLUENT_CPC_GATEWAY_PORT 19092
    CONFLUENT_CPC_GATEWAY_ADMIN_PORT 9190
    CONFLUENT_CPC_GATEWAY_EXPOSE internal
    CONFLUENT_CPC_GATEWAY_LICENSE_SECRET confluent-gateway-licenses
    CONFLUENT_CPC_GATEWAY_INIT_IMAGE ""
)
_kept_license=false
if _block_present && ! (( ${+FLAG[CONFLUENT_CPC_LICENSE_KEY]} )) && [[ -n "$(_file_value CONFLUENT_CPC_LICENSE_KEY)" ]]; then
    # --rewrite keeps the saved key: a secret must not vanish because the block was reset.
    V[CONFLUENT_CPC_LICENSE_KEY]="$(_file_value CONFLUENT_CPC_LICENSE_KEY)"
    _kept_license=true
fi
for _k in "${FLAG_ORDER[@]}"; do V[$_k]="${FLAG[$_k]}"; done

_per="${V[CONFLUENT_CPC_IR_PUSH_THREADS_PER_REMOTE_BROKER]}" _max="${V[CONFLUENT_CPC_IR_PUSH_MAX_THREADS]}"
if [[ "${_per}" == <-> && "${_max}" == <-> ]] && (( _per > _max )); then
    echo "[ERROR] --ir-threads-per-broker (${_per}) must be <= --ir-threads (${_max})." >&2
    exit 1
fi
_platform_mode="$(_file_value CONFLUENT_DEPLOY_MODE)"
if [[ "${V[CONFLUENT_CPC_MULTI_TENANCY]}" == true && "${(L)_platform_mode//[[:space:]]/}" == scripts ]]; then
    echo "[WARN] Multi-Tenancy needs operator mode; ${VARS_FILE##*/} says CONFLUENT_DEPLOY_MODE=scripts, so the CPC scripts will refuse it ([BLOCKED])." >&2
fi

# _block <license-shown-as> - the block text; the license value is a parameter so --dry-run never prints it.
_block() {
    local lic="$1"
    cat <<EOF
${BEGIN_MARKER}
# Written by promote_instance_to_confluent_private_cloud/0_cpc_prepare_template_config.sh.
# NOT replaced on re-runs (edits here survive); --rewrite resets it. See that folder's README.md.
#
# Confluent Private Cloud (CPC) is Confluent Platform with a CPC-entitled license:
# the same cp-server images, plus Intelligent Replication, Multi-Tenancy and the
# Private Cloud Gateway. 1.1_cpc_promote.sh turns an installed platform into CPC,
# utility_scripts_confluent_private_cloud/x.0_cpc_deactivate.sh turns it back.

# ---- Switches -------------------------------------------------------------------
# Master switch. 1.1_cpc_promote.sh saves true, x.0_cpc_deactivate.sh saves false.
export CONFLUENT_PRIVATE_CLOUD_ENABLED="${V[CONFLUENT_PRIVATE_CLOUD_ENABLED]}"
# true = full_installprocess-confluent_platform.sh runs the CPC chain after the platform.
export CONFLUENT_CPC_CHAIN="${V[CONFLUENT_CPC_CHAIN]}"

# ---- License ----------------------------------------------------------------------
# The CPC-entitled key. Replaces CONFLUENT_LICENSE_KEY on the brokers while CPC is
# enabled (a change rolls every broker). Empty = CONFLUENT_LICENSE_KEY is used, and
# the CPC features stay off without a CPC entitlement. Keep this file private.
export CONFLUENT_CPC_LICENSE_KEY="${lic}"

# ---- Intelligent Replication (CP 8.1+, both modes) ----------------------------------
# Leaders push to followers instead of followers pulling. Cluster-wide, needs
# metadata.version >= 4_1_IV1; on/off and the tuning below roll the brokers.
export CONFLUENT_CPC_INTELLIGENT_REPLICATION="${V[CONFLUENT_CPC_INTELLIGENT_REPLICATION]}"
# confluent.intelligent.replication.push.max.threads
export CONFLUENT_CPC_IR_PUSH_MAX_THREADS="${V[CONFLUENT_CPC_IR_PUSH_MAX_THREADS]}"
# ...push.threads.per.remote.broker (must be <= the max above)
export CONFLUENT_CPC_IR_PUSH_THREADS_PER_REMOTE_BROKER="${V[CONFLUENT_CPC_IR_PUSH_THREADS_PER_REMOTE_BROKER]}"
# ...push.max.memory.buffer.bytes
export CONFLUENT_CPC_IR_PUSH_MAX_MEMORY_BUFFER_BYTES="${V[CONFLUENT_CPC_IR_PUSH_MAX_MEMORY_BUFFER_BYTES]}"

# ---- Multi-Tenancy (CP 8.4 + CFK 3.4, operator mode ONLY) -----------------------------
# Needs TLS internal + external listeners (SASL_SSL), RBAC/MDS, >= 3 brokers. Enabling
# rolls every broker; disabling is refused while any tenant (LogicalKafkaCluster) exists.
export CONFLUENT_CPC_MULTI_TENANCY="${V[CONFLUENT_CPC_MULTI_TENANCY]}"
# spec.multiTenant.createTenantNameServices of the Kafka CR
export CONFLUENT_CPC_MT_CREATE_TENANT_NAME_SERVICES="${V[CONFLUENT_CPC_MT_CREATE_TENANT_NAME_SERVICES]}"
# Optional seed tenants, comma separated: name:ingressBps:egressBps:maxPartitions[:admin-user]
# (an empty quota field is omitted). Created by 1.1_cpc_promote.sh; manage them later
# with utility_scripts_confluent_private_cloud/x.2_cpc_tenant.sh.
export CONFLUENT_CPC_TENANTS="${V[CONFLUENT_CPC_TENANTS]}"

# ---- Private Cloud Gateway ----------------------------------------------------------
# A Kafka-protocol proxy in front of the brokers (port strategy: bootstrap port, then
# one port per broker id). Without a CPC key it runs in trial mode (max 4 routes).
export CONFLUENT_CPC_GATEWAY_ENABLED="${V[CONFLUENT_CPC_GATEWAY_ENABLED]}"
export CONFLUENT_CPC_GATEWAY_IMAGE="${V[CONFLUENT_CPC_GATEWAY_IMAGE]}"
# CR / Deployment / Service name
export CONFLUENT_CPC_GATEWAY_NAME="${V[CONFLUENT_CPC_GATEWAY_NAME]}"
export CONFLUENT_CPC_GATEWAY_REPLICAS="${V[CONFLUENT_CPC_GATEWAY_REPLICAS]}"
# Docs: minimum 2 vCPU / 4 GB, recommended 4 / 8.
export CONFLUENT_CPC_GATEWAY_CPU_REQUEST="${V[CONFLUENT_CPC_GATEWAY_CPU_REQUEST]}"
export CONFLUENT_CPC_GATEWAY_CPU_LIMIT="${V[CONFLUENT_CPC_GATEWAY_CPU_LIMIT]}"
export CONFLUENT_CPC_GATEWAY_MEM_REQUEST="${V[CONFLUENT_CPC_GATEWAY_MEM_REQUEST]}"
export CONFLUENT_CPC_GATEWAY_MEM_LIMIT="${V[CONFLUENT_CPC_GATEWAY_MEM_LIMIT]}"
# Route bootstrap port; brokers answer on +1..+N.
export CONFLUENT_CPC_GATEWAY_PORT="${V[CONFLUENT_CPC_GATEWAY_PORT]}"
# Admin endpoint (/livez, /metrics).
export CONFLUENT_CPC_GATEWAY_ADMIN_PORT="${V[CONFLUENT_CPC_GATEWAY_ADMIN_PORT]}"
# internal (ClusterIP) | loadbalancer | nodeport  (no OpenShift route: the gateway is not HTTP)
export CONFLUENT_CPC_GATEWAY_EXPOSE="${V[CONFLUENT_CPC_GATEWAY_EXPOSE]}"
# Secret holding the gateway license (key licenses.txt), made by the scripts.
export CONFLUENT_CPC_GATEWAY_LICENSE_SECRET="${V[CONFLUENT_CPC_GATEWAY_LICENSE_SECRET]}"
# Operator mode: the init image; empty = the CFK init image the platform uses.
export CONFLUENT_CPC_GATEWAY_INIT_IMAGE="${V[CONFLUENT_CPC_GATEWAY_INIT_IMAGE]}"
${END_MARKER}
EOF
}

_summary() {
    local _kept_note=""
    ${_kept_license} && _kept_note=" (kept)"
    printf '  %-48s %s\n' \
        "CONFLUENT_PRIVATE_CLOUD_ENABLED" "${V[CONFLUENT_PRIVATE_CLOUD_ENABLED]}" \
        "CONFLUENT_CPC_CHAIN" "${V[CONFLUENT_CPC_CHAIN]}" \
        "CONFLUENT_CPC_LICENSE_KEY" "$(_shown CONFLUENT_CPC_LICENSE_KEY "${V[CONFLUENT_CPC_LICENSE_KEY]}")${_kept_note}" \
        "CONFLUENT_CPC_INTELLIGENT_REPLICATION" "${V[CONFLUENT_CPC_INTELLIGENT_REPLICATION]}" \
        "CONFLUENT_CPC_MULTI_TENANCY" "${V[CONFLUENT_CPC_MULTI_TENANCY]}" \
        "CONFLUENT_CPC_GATEWAY_ENABLED" "${V[CONFLUENT_CPC_GATEWAY_ENABLED]} (${V[CONFLUENT_CPC_GATEWAY_EXPOSE]}, ${V[CONFLUENT_CPC_GATEWAY_REPLICAS]} replicas)"
}

if ${DRY_RUN}; then
    _shown_lic="$(_shown CONFLUENT_CPC_LICENSE_KEY "${V[CONFLUENT_CPC_LICENSE_KEY]}")"
    if _block_present; then
        echo "[INFO] --dry-run: the block in ${VARS_FILE##*/} would be replaced with (license value not shown):"
    else
        echo "[INFO] --dry-run: this block would be appended to ${VARS_FILE##*/} (license value not shown):"
    fi
    echo ""
    _block "${_shown_lic}"
    exit 0
fi

# ------------------------------------------------------------------------------
# Write: replace the block in place, or append it. Both keep the file's mode
# (open for writing, never a new file) and a symlinked config stays a symlink.
# ------------------------------------------------------------------------------
cp -p "${VARS_FILE}" "${VARS_FILE}.bak"
chmod go-rwx "${VARS_FILE}.bak" 2>/dev/null || true
_tmpdir="$(mktemp -d "${TMPDIR:-/tmp}/cpc-gen.XXXXXX")"
chmod 700 "${_tmpdir}"
{
    ( umask 077; _block "${V[CONFLUENT_CPC_LICENSE_KEY]}" > "${_tmpdir}/block" )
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

echo "[INFO] Confluent Private Cloud block ${_how} in ${VARS_FILE##*/} (backup: ${VARS_FILE##*/}.bak)"
_summary
echo ""
echo "[INFO] Next: promote_instance_to_confluent_private_cloud/1.0_cpc_preflight.sh"
mcm_generator_register "${VARS_FILE}"
