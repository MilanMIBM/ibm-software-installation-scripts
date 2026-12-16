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
# Confluent Gateway (plain Confluent Platform) - add the settings to confluent_vars.sh
# ------------------------------------------------------------------------------
# Writes the Confluent Gateway block into
# configs/confluent_platform_config/confluent_vars.sh, between the lines
#   # >>> confluent gateway (added by install_confluent_gateway_addon) >>>
#   # <<< confluent gateway (added by install_confluent_gateway_addon) <<<
# The block is written ONCE: hand edits inside it survive. Run again with flags
# to change single values (rewritten in place); --rewrite replaces the whole
# block with defaults + flags (the license key already saved is kept unless
# --license-key-file / --license-key-stdin give a new one).
#
# This is the Confluent Gateway add-on on plain Confluent Platform (image
# confluent-gateway). The Confluent Private Cloud gateway (cpc-gateway) is a
# separate gateway: promote_instance_to_confluent_private_cloud/.
#
# Pure file rewrite: never sources the config, never contacts the cluster.
# The file keeps its mode (it holds secrets) - it is written in place.
#
#   ./0_gateway_prepare_template_config.sh                       # defaults, trial mode
#   ./0_gateway_prepare_template_config.sh --license-key-file ~/gateway.key --expose loadbalancer
#   printf '%s' "$KEY" | ./0_gateway_prepare_template_config.sh --license-key-stdin
#   ./0_gateway_prepare_template_config.sh --replicas 1 --dry-run
#
# Options:
#   --license-key-file PATH  CONFLUENT_GATEWAY_LICENSE_KEY from a file, the Gateway
#                          add-on key (never echoed; empty = CONFLUENT_LICENSE_KEY; both
#                          empty = trial mode, at most 4 routes)
#   --license-key-stdin    the same key read from stdin
#                          The key is never taken on the command line (ps, shell history).
#                          Or edit CONFLUENT_GATEWAY_LICENSE_KEY in confluent_vars.sh.
#   --enable               CONFLUENT_GATEWAY_ENABLED=true (the default)
#   --disable              CONFLUENT_GATEWAY_ENABLED=false
#   --image IMAGE          gateway image (default from the version catalog)
#   --name NAME            Gateway CR / Deployment / Service name (cp-gateway)
#   --replicas N           replicas (3)
#   --cpu-request Q        CPU request (2)        --cpu-limit Q   CPU limit (4)
#   --mem-request Q        memory request (4Gi)   --mem-limit Q   memory limit (8Gi)
#   --port N               route bootstrap port (19092; brokers +1..+N)
#   --admin-port N         admin port: /livez, /metrics (9190)
#   --expose MODE          internal | loadbalancer | nodeport
#   --license-secret NAME  Secret holding the license (confluent-gateway-cp-licenses)
#   --init-image IMAGE     operator mode: init image (empty = the platform's CFK init image)
#   --no-chain             the platform full installer does NOT deploy the gateway
#   --chain                it does (default)
#   --rewrite              replace an existing block (defaults + flags)
#   --dry-run              print what would be written, write nothing
#   --target-cluster NAME  use configs/clusters/NAME (multi-cluster management)
#   -h, --help             this text
#
# Next: 1.0_gateway_preflight.sh, then 1.1_gateway_apply.sh (or
# full_installprocess-confluent_gateway.sh).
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

BEGIN_MARKER="# >>> confluent gateway (added by install_confluent_gateway_addon) >>>"
END_MARKER="# <<< confluent gateway (added by install_confluent_gateway_addon) <<<"
LICENSE_VAR="CONFLUENT_GATEWAY_LICENSE_KEY"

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
        --license-key|--license-key=*)
                          echo "[ERROR] --license-key would put the key on the command line (ps, shell history)." >&2
                          echo "[ERROR] Use --license-key-file PATH or --license-key-stdin, or edit" >&2
                          echo "[ERROR] CONFLUENT_GATEWAY_LICENSE_KEY in confluent_vars.sh." >&2
                          exit 1 ;;
        --license-key-file)
                          h_need_value "$1" "${2:-}"
                          [[ -r "$2" && ! -d "$2" ]] || { echo "[ERROR] --license-key-file: cannot read '$2'." >&2; exit 1; }
                          _set CONFLUENT_GATEWAY_LICENSE_KEY "$(<"$2")"; shift 2 ;;
        --license-key-stdin)
                          _set CONFLUENT_GATEWAY_LICENSE_KEY "$(cat)"; shift ;;
        --enable)         _set CONFLUENT_GATEWAY_ENABLED true; shift ;;
        --disable)        _set CONFLUENT_GATEWAY_ENABLED false; shift ;;
        --image)          h_need_value "$1" "${2:-}"; _set CONFLUENT_GATEWAY_IMAGE "$2"; shift 2 ;;
        --name)           h_need_value "$1" "${2:-}"; _set CONFLUENT_GATEWAY_NAME "$2"; shift 2 ;;
        --replicas)       h_need_value "$1" "${2:-}"; _set CONFLUENT_GATEWAY_REPLICAS "$2"; shift 2 ;;
        --cpu-request)    h_need_value "$1" "${2:-}"; _set CONFLUENT_GATEWAY_CPU_REQUEST "$2"; shift 2 ;;
        --cpu-limit)      h_need_value "$1" "${2:-}"; _set CONFLUENT_GATEWAY_CPU_LIMIT "$2"; shift 2 ;;
        --mem-request)    h_need_value "$1" "${2:-}"; _set CONFLUENT_GATEWAY_MEM_REQUEST "$2"; shift 2 ;;
        --mem-limit)      h_need_value "$1" "${2:-}"; _set CONFLUENT_GATEWAY_MEM_LIMIT "$2"; shift 2 ;;
        --port)           h_need_value "$1" "${2:-}"; _set CONFLUENT_GATEWAY_PORT "$2"; shift 2 ;;
        --admin-port)     h_need_value "$1" "${2:-}"; _set CONFLUENT_GATEWAY_ADMIN_PORT "$2"; shift 2 ;;
        --expose)         h_need_value "$1" "${2:-}"; _set CONFLUENT_GATEWAY_EXPOSE "${(L)2}"; shift 2 ;;
        --license-secret) h_need_value "$1" "${2:-}"; _set CONFLUENT_GATEWAY_LICENSE_SECRET "$2"; shift 2 ;;
        --init-image)     h_need_value "$1" "${2:-}"; _set CONFLUENT_GATEWAY_INIT_IMAGE "$2"; shift 2 ;;
        --no-chain)       _set CONFLUENT_GATEWAY_CHAIN false; shift ;;
        --chain)          _set CONFLUENT_GATEWAY_CHAIN true; shift ;;
        --rewrite)        REWRITE=true; shift ;;
        --dry-run)        DRY_RUN=true; shift ;;
        -h|--help)        awk '/^# =+$/ { n++; next } n == 1' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done

# ------------------------------------------------------------------------------
# Validation of the flag values (the full rules run later in gw_check_config).
# ------------------------------------------------------------------------------
_err=0
for _k in CONFLUENT_GATEWAY_REPLICAS CONFLUENT_GATEWAY_PORT CONFLUENT_GATEWAY_ADMIN_PORT; do
    if (( ${+FLAG[$_k]} )) && [[ "${FLAG[$_k]}" != <1-> ]]; then
        echo "[ERROR] ${_k} must be a positive integer (got '${FLAG[$_k]}')." >&2; _err=1
    fi
done
for _k in CONFLUENT_GATEWAY_PORT CONFLUENT_GATEWAY_ADMIN_PORT; do
    if (( ${+FLAG[$_k]} )) && [[ "${FLAG[$_k]}" == <1-> ]] && (( FLAG[$_k] > 65535 )); then
        echo "[ERROR] ${_k} must be <= 65535 (got '${FLAG[$_k]}')." >&2; _err=1
    fi
done
if (( ${+FLAG[CONFLUENT_GATEWAY_EXPOSE]} )) && [[ "${FLAG[CONFLUENT_GATEWAY_EXPOSE]}" != (internal|loadbalancer|nodeport) ]]; then
    echo "[ERROR] --expose expects internal, loadbalancer or nodeport (got '${FLAG[CONFLUENT_GATEWAY_EXPOSE]}')." >&2; _err=1
fi
for _k in CONFLUENT_GATEWAY_NAME CONFLUENT_GATEWAY_LICENSE_SECRET; do
    if (( ${+FLAG[$_k]} )) && [[ ! "${FLAG[$_k]}" =~ '^[a-z0-9]([-a-z0-9]{0,54}[a-z0-9])?$' ]]; then
        echo "[ERROR] ${_k} must be a DNS-1123 label of at most 56 characters (got '${FLAG[$_k]}')." >&2; _err=1
    fi
done
for _k in CONFLUENT_GATEWAY_CPU_REQUEST CONFLUENT_GATEWAY_CPU_LIMIT CONFLUENT_GATEWAY_MEM_REQUEST CONFLUENT_GATEWAY_MEM_LIMIT; do
    if (( ${+FLAG[$_k]} )) && [[ ! "${FLAG[$_k]}" =~ '^[0-9]+(\.[0-9]+)?(m|k|M|G|T|Ki|Mi|Gi|Ti)?$' ]]; then
        echo "[ERROR] ${_k} is not a Kubernetes quantity (got '${FLAG[$_k]}')." >&2; _err=1
    fi
done
for _k in "${FLAG_ORDER[@]}"; do
    # Values are written inside double quotes: nothing that a sourced shell would expand or end early.
    if [[ "${FLAG[$_k]}" == *[\"\\\`\$\|]* || "${FLAG[$_k]}" == *$'\n'* ]]; then
        if [[ "${_k}" == "${LICENSE_VAR}" ]]; then
            echo "[ERROR] the license key contains a character that cannot be saved safely (\" \\ \` \$ | or a newline)." >&2
        else
            echo "[ERROR] ${_k}: the value contains a character that cannot be saved safely (\" \\ \` \$ | or a newline)." >&2
        fi
        _err=1
    fi
done
(( _err == 0 )) || exit 1

# Shown instead of a value: the license key is never echoed back.
_shown() { [[ "$1" == "${LICENSE_VAR}" ]] && { [[ -n "$2" ]] && print -r -- "(set)" || print -r -- "(empty)"; } || print -r -- "$2"; }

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
        echo "[INFO] The Confluent Gateway block is already in ${VARS_FILE##*/} - nothing changed."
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
# Build the block: defaults (contract section 3.1), overlaid with the flags.
# ------------------------------------------------------------------------------
typeset -A V
_gw_image="$(vr_catalog confluent/gateway/gateway_image 2>/dev/null || true)"
V=(
    CONFLUENT_GATEWAY_ENABLED true
    CONFLUENT_GATEWAY_CHAIN true
    CONFLUENT_GATEWAY_IMAGE "${_gw_image:-confluentinc/confluent-gateway:1.4.0}"
    CONFLUENT_GATEWAY_LICENSE_KEY ""
    CONFLUENT_GATEWAY_NAME cp-gateway
    CONFLUENT_GATEWAY_REPLICAS 3
    CONFLUENT_GATEWAY_CPU_REQUEST 2
    CONFLUENT_GATEWAY_CPU_LIMIT 4
    CONFLUENT_GATEWAY_MEM_REQUEST 4Gi
    CONFLUENT_GATEWAY_MEM_LIMIT 8Gi
    CONFLUENT_GATEWAY_PORT 19092
    CONFLUENT_GATEWAY_ADMIN_PORT 9190
    CONFLUENT_GATEWAY_EXPOSE internal
    CONFLUENT_GATEWAY_LICENSE_SECRET confluent-gateway-cp-licenses
    CONFLUENT_GATEWAY_INIT_IMAGE ""
)
_kept_license=false
if _block_present && ! (( ${+FLAG[${LICENSE_VAR}]} )) && [[ -n "$(_file_value "${LICENSE_VAR}")" ]]; then
    # --rewrite keeps the saved key: a secret must not vanish because the block was reset.
    V[${LICENSE_VAR}]="$(_file_value "${LICENSE_VAR}")"
    _kept_license=true
fi
for _k in "${FLAG_ORDER[@]}"; do V[$_k]="${FLAG[$_k]}"; done

_port="${V[CONFLUENT_GATEWAY_PORT]}" _admin="${V[CONFLUENT_GATEWAY_ADMIN_PORT]}" _brokers="$(_file_value CONFLUENT_BROKER_REPLICAS)"
[[ "${_brokers}" == <1-> ]] || _brokers=3
if [[ "${_port}" == <-> && "${_admin}" == <-> ]] && (( _admin >= _port && _admin <= _port + _brokers )); then
    echo "[ERROR] admin port ${_admin} collides with the route ports ${_port}-$(( _port + _brokers )) (bootstrap + one per broker)." >&2
    exit 1
fi
if [[ "$(_file_value CONFLUENT_PRIVATE_CLOUD_ENABLED)" == true && "$(_file_value CONFLUENT_CPC_GATEWAY_ENABLED)" == true ]] \
        && [[ "${V[CONFLUENT_GATEWAY_NAME]}" == "$(_file_value CONFLUENT_CPC_GATEWAY_NAME)" ]]; then
    echo "[ERROR] CONFLUENT_GATEWAY_NAME=${V[CONFLUENT_GATEWAY_NAME]} is also the Confluent Private Cloud gateway's name - pick another with --name." >&2
    exit 1
fi

# _block <license-shown-as> - the block text; the license value is a parameter so --dry-run never prints it.
_block() {
    local lic="$1"
    cat <<EOF
${BEGIN_MARKER}
# Written by install_confluent_gateway_addon/0_gateway_prepare_template_config.sh.
# NOT replaced on re-runs (edits here survive); --rewrite resets it. See that folder's README.md.
#
# Confluent Gateway on plain Confluent Platform: a Kafka-protocol proxy in front of
# the brokers (port strategy: bootstrap port, then one port per broker id). It is
# NOT the Confluent Private Cloud gateway (CONFLUENT_CPC_GATEWAY_*): both may run side
# by side under different names.

# ---- Switches -------------------------------------------------------------------
# 1.1_gateway_apply.sh saves true, utility_scripts_confluent_gateway/x.0_gateway_remove.sh false.
export CONFLUENT_GATEWAY_ENABLED="${V[CONFLUENT_GATEWAY_ENABLED]}"
# true = full_installprocess-confluent_platform.sh deploys the gateway after the platform.
export CONFLUENT_GATEWAY_CHAIN="${V[CONFLUENT_GATEWAY_CHAIN]}"
export CONFLUENT_GATEWAY_IMAGE="${V[CONFLUENT_GATEWAY_IMAGE]}"

# ---- License ----------------------------------------------------------------------
# A Confluent Platform Enterprise key that includes the Gateway add-on. Empty = the
# platform's CONFLUENT_LICENSE_KEY; both empty = trial mode (at most 4 routes; the
# scripts deploy one route). Keep this file private.
export CONFLUENT_GATEWAY_LICENSE_KEY="${lic}"

# ---- Deployment -------------------------------------------------------------------
# CR / Deployment / Service name (the CPC gateway defaults to confluent-gateway)
export CONFLUENT_GATEWAY_NAME="${V[CONFLUENT_GATEWAY_NAME]}"
export CONFLUENT_GATEWAY_REPLICAS="${V[CONFLUENT_GATEWAY_REPLICAS]}"
# Docs: minimum 2 vCPU / 4 GB, recommended 4 / 8.
export CONFLUENT_GATEWAY_CPU_REQUEST="${V[CONFLUENT_GATEWAY_CPU_REQUEST]}"
export CONFLUENT_GATEWAY_CPU_LIMIT="${V[CONFLUENT_GATEWAY_CPU_LIMIT]}"
export CONFLUENT_GATEWAY_MEM_REQUEST="${V[CONFLUENT_GATEWAY_MEM_REQUEST]}"
export CONFLUENT_GATEWAY_MEM_LIMIT="${V[CONFLUENT_GATEWAY_MEM_LIMIT]}"
# Route bootstrap port; brokers answer on +1..+N.
export CONFLUENT_GATEWAY_PORT="${V[CONFLUENT_GATEWAY_PORT]}"
# Admin endpoint (/livez, /metrics).
export CONFLUENT_GATEWAY_ADMIN_PORT="${V[CONFLUENT_GATEWAY_ADMIN_PORT]}"
# internal (ClusterIP) | loadbalancer | nodeport  (no OpenShift route: the gateway is not HTTP)
export CONFLUENT_GATEWAY_EXPOSE="${V[CONFLUENT_GATEWAY_EXPOSE]}"
# Secret holding the gateway license (key licenses.txt), made by the scripts.
export CONFLUENT_GATEWAY_LICENSE_SECRET="${V[CONFLUENT_GATEWAY_LICENSE_SECRET]}"
# Operator mode: the init image; empty = the CFK init image the platform uses.
export CONFLUENT_GATEWAY_INIT_IMAGE="${V[CONFLUENT_GATEWAY_INIT_IMAGE]}"
${END_MARKER}
EOF
}

_summary() {
    local _kept_note=""
    ${_kept_license} && _kept_note=" (kept)"
    printf '  %-36s %s\n' \
        "CONFLUENT_GATEWAY_ENABLED" "${V[CONFLUENT_GATEWAY_ENABLED]}" \
        "CONFLUENT_GATEWAY_CHAIN" "${V[CONFLUENT_GATEWAY_CHAIN]}" \
        "CONFLUENT_GATEWAY_LICENSE_KEY" "$(_shown "${LICENSE_VAR}" "${V[${LICENSE_VAR}]}")${_kept_note}" \
        "CONFLUENT_GATEWAY_NAME" "${V[CONFLUENT_GATEWAY_NAME]} (${V[CONFLUENT_GATEWAY_EXPOSE]}, ${V[CONFLUENT_GATEWAY_REPLICAS]} replicas)" \
        "CONFLUENT_GATEWAY_IMAGE" "${V[CONFLUENT_GATEWAY_IMAGE]}"
}

if ${DRY_RUN}; then
    _shown_lic="$(_shown "${LICENSE_VAR}" "${V[${LICENSE_VAR}]}")"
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
_tmpdir="$(mktemp -d "${TMPDIR:-/tmp}/gw-gen.XXXXXX")"
chmod 700 "${_tmpdir}"
{
    ( umask 077; _block "${V[${LICENSE_VAR}]}" > "${_tmpdir}/block" )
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

echo "[INFO] Confluent Gateway block ${_how} in ${VARS_FILE##*/} (backup: ${VARS_FILE##*/}.bak)"
_summary
echo ""
echo "[INFO] Next: install_confluent_gateway_addon/1.0_gateway_preflight.sh"
mcm_generator_register "${VARS_FILE}"
