#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

SECONDS=0
trap '(( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
source "${SCRIPT_DIR}/../../../src/helpers/common_helpers.sh"
source "${SCRIPT_DIR}/../../../src/helpers/confluent_helpers.sh"

# ==============================================================================
# Confluent Tiered Storage - add the tiered storage settings to confluent_vars.sh
# ------------------------------------------------------------------------------
# Writes the Tiered Storage block into
# configs/confluent_platform_config/confluent_vars.sh, between the lines
#   # >>> confluent tiered storage (added by install_confluent_tiered_storage_addon) >>>
#   # <<< confluent tiered storage (added by install_confluent_tiered_storage_addon) <<<
# The block is written ONCE: hand edits inside it survive. Run again with flags
# to change single values (rewritten in place); --rewrite replaces the whole
# block with defaults + flags (S3 keys already saved are kept unless
# --access-key / --secret-key name new ones).
#
# Pure file rewrite: never sources the config, never contacts the cluster.
# The file keeps its mode (it may hold secrets) - it is written in place.
#
#   ./0_tier_prepare_template_config.sh                       # ODF NooBaa bucket (OBC), tiering on
#   ./0_tier_prepare_template_config.sh --existing-bucket --bucket my-bucket \
#       --endpoint https://s3.example.com --access-key "$AK" --secret-key "$SK"
#   ./0_tier_prepare_template_config.sh --pause               # new topics stop tiering
#   ./0_tier_prepare_template_config.sh --hotset-ms 3600000 --dry-run
#
# Options:
#   --obc                      bucket from an ODF NooBaa ObjectBucketClaim (default)
#   --existing-bucket          a bucket you provide (S3 or S3-compatible)
#   --obc-name NAME            ObjectBucketClaim name (confluent-tiered-storage)
#   --storage-class SC         OBC storage class (openshift-storage.noobaa.io)
#   --bucket NAME              CONFLUENT_TIER_S3_BUCKET (existing; obc fills it)
#   --endpoint URL             CONFLUENT_TIER_S3_ENDPOINT (empty = AWS; obc fills it)
#   --region REGION            CONFLUENT_TIER_S3_REGION (us-east-1)
#   --prefix PREFIX            key prefix inside the bucket
#   --access-key KEY           CONFLUENT_TIER_S3_ACCESS_KEY (existing; never echoed)
#   --secret-key KEY           CONFLUENT_TIER_S3_SECRET_KEY (existing; never echoed)
#   --path-style | --no-path-style   force path-style S3 access (default on)
#   --sse ALG                  none | AES256 | aws:kms (none)
#   --credentials-secret NAME  derived Secret the brokers mount (confluent-tier-s3-credentials)
#   --pause                    CONFLUENT_TIER_ENABLE_DEFAULT=false (default: opt-in per topic, x.1_tier_topic.sh --enable)
#   --resume                   CONFLUENT_TIER_ENABLE_DEFAULT=true (EVERY new non-compacted topic tiers, incl. Confluent
#                              internal metrics topics; the upload burst can OOM-kill the NooBaa backing-store pod)
#   --hotset-ms N              confluent.tier.local.hotset.ms (86400000; -1 = no limit)
#   --metadata-rf N            confluent.tier.metadata.replication.factor (empty = min(3, brokers))
#   --no-chain                 the platform full installer does NOT run the tier steps
#   --chain                    it does (default)
#   --rewrite                  replace an existing block (defaults + flags)
#   --dry-run                  print what would be written, write nothing
#   --target-cluster NAME      use configs/clusters/NAME (multi-cluster management)
#   -h, --help                 this text
#
# Next: 1.0_tier_preflight.sh, then full_installprocess-confluent_tiered_storage.sh.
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

BEGIN_MARKER="# >>> confluent tiered storage (added by install_confluent_tiered_storage_addon) >>>"
END_MARKER="# <<< confluent tiered storage (added by install_confluent_tiered_storage_addon) <<<"
SECRET_NAMES=(CONFLUENT_TIER_S3_ACCESS_KEY CONFLUENT_TIER_S3_SECRET_KEY)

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
        --obc)                _set CONFLUENT_TIER_BUCKET_SOURCE obc; shift ;;
        --existing-bucket)    _set CONFLUENT_TIER_BUCKET_SOURCE existing; shift ;;
        --obc-name)           h_need_value "$1" "${2:-}"; _set CONFLUENT_TIER_OBC_NAME "$2"; shift 2 ;;
        --storage-class)      h_need_value "$1" "${2:-}"; _set CONFLUENT_TIER_OBC_STORAGE_CLASS "$2"; shift 2 ;;
        --bucket)             h_need_value "$1" "${2:-}"; _set CONFLUENT_TIER_S3_BUCKET "$2"; shift 2 ;;
        --endpoint)           (( $# >= 2 )) || { echo "[ERROR] --endpoint requires a value." >&2; exit 1; }
                              _set CONFLUENT_TIER_S3_ENDPOINT "$2"; shift 2 ;;
        --region)             h_need_value "$1" "${2:-}"; _set CONFLUENT_TIER_S3_REGION "$2"; shift 2 ;;
        --prefix)             (( $# >= 2 )) || { echo "[ERROR] --prefix requires a value." >&2; exit 1; }
                              _set CONFLUENT_TIER_S3_PREFIX "$2"; shift 2 ;;
        --access-key)         (( $# >= 2 )) || { echo "[ERROR] --access-key requires a value." >&2; exit 1; }
                              _set CONFLUENT_TIER_S3_ACCESS_KEY "$2"; shift 2 ;;
        --secret-key)         (( $# >= 2 )) || { echo "[ERROR] --secret-key requires a value." >&2; exit 1; }
                              _set CONFLUENT_TIER_S3_SECRET_KEY "$2"; shift 2 ;;
        --path-style)         _set CONFLUENT_TIER_S3_FORCE_PATH_STYLE true; shift ;;
        --no-path-style)      _set CONFLUENT_TIER_S3_FORCE_PATH_STYLE false; shift ;;
        --sse)                h_need_value "$1" "${2:-}"; _set CONFLUENT_TIER_S3_SSE_ALGORITHM "$2"; shift 2 ;;
        --credentials-secret) h_need_value "$1" "${2:-}"; _set CONFLUENT_TIER_CREDENTIALS_SECRET "$2"; shift 2 ;;
        --pause)              _set CONFLUENT_TIER_ENABLE_DEFAULT false; shift ;;
        --resume)             _set CONFLUENT_TIER_ENABLE_DEFAULT true; shift ;;
        --hotset-ms)          h_need_value "$1" "${2:-}"; _set CONFLUENT_TIER_HOTSET_MS "$2"; shift 2 ;;
        --metadata-rf)        h_need_value "$1" "${2:-}"; _set CONFLUENT_TIER_METADATA_RF "$2"; shift 2 ;;
        --no-chain)           _set CONFLUENT_TIER_CHAIN false; shift ;;
        --chain)              _set CONFLUENT_TIER_CHAIN true; shift ;;
        --rewrite)            REWRITE=true; shift ;;
        --dry-run)            DRY_RUN=true; shift ;;
        -h|--help)            awk '/^# =+$/ { n++; next } n == 1' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done

# ------------------------------------------------------------------------------
# Validation of the flag values (the full rules run later in tier_check_config).
# ------------------------------------------------------------------------------
_err=0
if (( ${+FLAG[CONFLUENT_TIER_HOTSET_MS]} )) && [[ "${FLAG[CONFLUENT_TIER_HOTSET_MS]}" != (<->|-1) ]]; then
    echo "[ERROR] --hotset-ms must be a whole number of milliseconds or -1 (got '${FLAG[CONFLUENT_TIER_HOTSET_MS]}')." >&2; _err=1
fi
if (( ${+FLAG[CONFLUENT_TIER_METADATA_RF]} )) && [[ "${FLAG[CONFLUENT_TIER_METADATA_RF]}" != <1-> ]]; then
    echo "[ERROR] --metadata-rf must be a positive integer (got '${FLAG[CONFLUENT_TIER_METADATA_RF]}')." >&2; _err=1
fi
if (( ${+FLAG[CONFLUENT_TIER_S3_SSE_ALGORITHM]} )) && [[ "${FLAG[CONFLUENT_TIER_S3_SSE_ALGORITHM]}" != (none|AES256|aws:kms) ]]; then
    echo "[ERROR] --sse expects none, AES256 or aws:kms (got '${FLAG[CONFLUENT_TIER_S3_SSE_ALGORITHM]}')." >&2; _err=1
fi
if [[ -n "${FLAG[CONFLUENT_TIER_S3_ENDPOINT]:-}" && "${FLAG[CONFLUENT_TIER_S3_ENDPOINT]}" != http(s|)://* ]]; then
    echo "[ERROR] --endpoint must start with http:// or https:// (got '${FLAG[CONFLUENT_TIER_S3_ENDPOINT]}')." >&2; _err=1
fi
for _k in CONFLUENT_TIER_OBC_NAME CONFLUENT_TIER_CREDENTIALS_SECRET; do
    if (( ${+FLAG[$_k]} )) && [[ ! "${FLAG[$_k]}" =~ '^[a-z0-9]([-a-z0-9]*[a-z0-9])?$' ]]; then
        echo "[ERROR] ${_k} must be a DNS-1123 label (got '${FLAG[$_k]}')." >&2; _err=1
    fi
done
for _k in "${FLAG_ORDER[@]}"; do
    # Values are written inside double quotes: nothing that a sourced shell would expand or end early.
    if [[ "${FLAG[$_k]}" == *[\"\\\`\$\|]* || "${FLAG[$_k]}" == *$'\n'* ]]; then
        if (( ${SECRET_NAMES[(Ie)$_k]} )); then
            echo "[ERROR] ${_k}: the key contains a character that cannot be saved safely (\" \\ \` \$ | or a newline)." >&2
        else
            echo "[ERROR] ${_k}: the value contains a character that cannot be saved safely (\" \\ \` \$ | or a newline)." >&2
        fi
        _err=1
    fi
done
(( _err == 0 )) || exit 1

# Shown instead of a value: the S3 keys are never echoed back.
_shown() {
    if (( ${SECRET_NAMES[(Ie)$1]} )); then
        [[ -n "$2" ]] && print -r -- "(set)" || print -r -- "(empty)"
    else
        print -r -- "$2"
    fi
}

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
        echo "[INFO] The Tiered Storage block is already in ${VARS_FILE##*/} - nothing changed."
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
    if (( ${+FLAG[CONFLUENT_TIER_ENABLE_DEFAULT]} )); then
        echo "[INFO] CONFLUENT_TIER_ENABLE_DEFAULT changed: apply it with 1.2_tier_enable.sh (the brokers roll)."
    fi
    mcm_generator_register "${VARS_FILE}"
    exit 0
fi

# ------------------------------------------------------------------------------
# Build the block: defaults, overlaid with the flags.
# ------------------------------------------------------------------------------
typeset -A V
V=(
    CONFLUENT_TIER_ENABLED true
    CONFLUENT_TIER_CHAIN true
    CONFLUENT_TIER_BUCKET_SOURCE obc
    CONFLUENT_TIER_OBC_NAME confluent-tiered-storage
    CONFLUENT_TIER_OBC_STORAGE_CLASS openshift-storage.noobaa.io
    CONFLUENT_TIER_S3_BUCKET ""
    CONFLUENT_TIER_S3_ENDPOINT ""
    CONFLUENT_TIER_S3_REGION us-east-1
    CONFLUENT_TIER_S3_PREFIX ""
    CONFLUENT_TIER_S3_FORCE_PATH_STYLE true
    CONFLUENT_TIER_S3_SSE_ALGORITHM none
    CONFLUENT_TIER_S3_ACCESS_KEY ""
    CONFLUENT_TIER_S3_SECRET_KEY ""
    CONFLUENT_TIER_CREDENTIALS_SECRET confluent-tier-s3-credentials
    CONFLUENT_TIER_ENABLE_DEFAULT false   # opt-in per topic; true tiers all new topics incl. Confluent internal ones (OOM-killed NooBaa live)
    CONFLUENT_TIER_HOTSET_MS 86400000
    CONFLUENT_TIER_METADATA_RF ""
)
typeset -A _kept
for _k in "${SECRET_NAMES[@]}"; do
    if _block_present && ! (( ${+FLAG[$_k]} )) && [[ -n "$(_file_value "${_k}")" ]]; then
        # --rewrite keeps the saved keys: a secret must not vanish because the block was reset.
        V[$_k]="$(_file_value "${_k}")"
        _kept[$_k]=1
    fi
done
for _k in "${FLAG_ORDER[@]}"; do V[$_k]="${FLAG[$_k]}"; done

if [[ "${V[CONFLUENT_TIER_BUCKET_SOURCE]}" == existing ]]; then
    [[ -n "${V[CONFLUENT_TIER_S3_BUCKET]}" ]] \
        || echo "[WARN] --existing-bucket without --bucket: set CONFLUENT_TIER_S3_BUCKET before 1.1_tier_bucket.sh." >&2
    [[ -n "${V[CONFLUENT_TIER_S3_ACCESS_KEY]}" && -n "${V[CONFLUENT_TIER_S3_SECRET_KEY]}" ]] \
        || echo "[WARN] --existing-bucket without --access-key/--secret-key: set them before 1.1_tier_bucket.sh." >&2
fi

# _block <access-shown-as> <secret-shown-as> - the block text; the keys are parameters so --dry-run never prints them.
_block() {
    cat <<EOF
${BEGIN_MARKER}
# Written by install_confluent_tiered_storage_addon/0_tier_prepare_template_config.sh.
# NOT replaced on re-runs (edits here survive); --rewrite resets it. See that folder's README.md.
#
# Confluent Tiered Storage moves closed log segments of the brokers to an S3 bucket
# (here an ODF NooBaa ObjectBucketClaim by default), so topics keep long retention
# without large broker disks. 1.2_tier_enable.sh rolls the brokers with it;
# utility_scripts_confluent_tiered_storage/x.0_tier_disable.sh pauses or removes it.

# ---- Switches -------------------------------------------------------------------
# Feature on the brokers (confluent.tier.feature). false = removed: data already in
# the bucket becomes UNREADABLE - pause instead (CONFLUENT_TIER_ENABLE_DEFAULT=false).
export CONFLUENT_TIER_ENABLED="${V[CONFLUENT_TIER_ENABLED]}"
# true = full_installprocess-confluent_platform.sh runs the tier steps (bucket before the install).
export CONFLUENT_TIER_CHAIN="${V[CONFLUENT_TIER_CHAIN]}"

# ---- Bucket -----------------------------------------------------------------------
# obc = ODF NooBaa ObjectBucketClaim in the Kafka namespace | existing = your own S3 bucket.
export CONFLUENT_TIER_BUCKET_SOURCE="${V[CONFLUENT_TIER_BUCKET_SOURCE]}"
export CONFLUENT_TIER_OBC_NAME="${V[CONFLUENT_TIER_OBC_NAME]}"
export CONFLUENT_TIER_OBC_STORAGE_CLASS="${V[CONFLUENT_TIER_OBC_STORAGE_CLASS]}"
# obc: filled by 1.1_tier_bucket.sh (generated name, in-cluster endpoint). existing: required
# (endpoint empty = AWS S3).
export CONFLUENT_TIER_S3_BUCKET="${V[CONFLUENT_TIER_S3_BUCKET]}"
export CONFLUENT_TIER_S3_ENDPOINT="${V[CONFLUENT_TIER_S3_ENDPOINT]}"
export CONFLUENT_TIER_S3_REGION="${V[CONFLUENT_TIER_S3_REGION]}"
# Optional key prefix inside the bucket.
export CONFLUENT_TIER_S3_PREFIX="${V[CONFLUENT_TIER_S3_PREFIX]}"
export CONFLUENT_TIER_S3_FORCE_PATH_STYLE="${V[CONFLUENT_TIER_S3_FORCE_PATH_STYLE]}"
# none | AES256 | aws:kms
export CONFLUENT_TIER_S3_SSE_ALGORITHM="${V[CONFLUENT_TIER_S3_SSE_ALGORITHM]}"
# existing source only: the S3 keys. Keep this file private.
export CONFLUENT_TIER_S3_ACCESS_KEY="$1"
export CONFLUENT_TIER_S3_SECRET_KEY="$2"
# Secret the brokers mount (key s3-credentials.properties), made by 1.1_tier_bucket.sh.
export CONFLUENT_TIER_CREDENTIALS_SECRET="${V[CONFLUENT_TIER_CREDENTIALS_SECRET]}"

# ---- Broker defaults -----------------------------------------------------------------
# confluent.tier.enable: new topics tier by default; false = paused (per topic: x.1_tier_topic.sh).
export CONFLUENT_TIER_ENABLE_DEFAULT="${V[CONFLUENT_TIER_ENABLE_DEFAULT]}"
# confluent.tier.local.hotset.ms: how long tiered segments also stay on the broker disk.
export CONFLUENT_TIER_HOTSET_MS="${V[CONFLUENT_TIER_HOTSET_MS]}"
# confluent.tier.metadata.replication.factor; empty = min(3, brokers).
export CONFLUENT_TIER_METADATA_RF="${V[CONFLUENT_TIER_METADATA_RF]}"
${END_MARKER}
EOF
}

_summary() {
    printf '  %-36s %s\n' \
        "CONFLUENT_TIER_ENABLED" "${V[CONFLUENT_TIER_ENABLED]}" \
        "CONFLUENT_TIER_CHAIN" "${V[CONFLUENT_TIER_CHAIN]}" \
        "CONFLUENT_TIER_BUCKET_SOURCE" "${V[CONFLUENT_TIER_BUCKET_SOURCE]}" \
        "CONFLUENT_TIER_S3_BUCKET" "${V[CONFLUENT_TIER_S3_BUCKET]:-(filled by 1.1_tier_bucket.sh)}" \
        "CONFLUENT_TIER_S3_ACCESS_KEY" "$(_shown CONFLUENT_TIER_S3_ACCESS_KEY "${V[CONFLUENT_TIER_S3_ACCESS_KEY]}")${_kept[CONFLUENT_TIER_S3_ACCESS_KEY]:+ (kept)}" \
        "CONFLUENT_TIER_S3_SECRET_KEY" "$(_shown CONFLUENT_TIER_S3_SECRET_KEY "${V[CONFLUENT_TIER_S3_SECRET_KEY]}")${_kept[CONFLUENT_TIER_S3_SECRET_KEY]:+ (kept)}" \
        "CONFLUENT_TIER_ENABLE_DEFAULT" "${V[CONFLUENT_TIER_ENABLE_DEFAULT]}" \
        "CONFLUENT_TIER_HOTSET_MS" "${V[CONFLUENT_TIER_HOTSET_MS]}"
}

if ${DRY_RUN}; then
    if _block_present; then
        echo "[INFO] --dry-run: the block in ${VARS_FILE##*/} would be replaced with (key values not shown):"
    else
        echo "[INFO] --dry-run: this block would be appended to ${VARS_FILE##*/} (key values not shown):"
    fi
    echo ""
    _block "$(_shown CONFLUENT_TIER_S3_ACCESS_KEY "${V[CONFLUENT_TIER_S3_ACCESS_KEY]}")" \
           "$(_shown CONFLUENT_TIER_S3_SECRET_KEY "${V[CONFLUENT_TIER_S3_SECRET_KEY]}")"
    exit 0
fi

# ------------------------------------------------------------------------------
# Write: replace the block in place, or append it. Both keep the file's mode
# (open for writing, never a new file) and a symlinked config stays a symlink.
# ------------------------------------------------------------------------------
cp -p "${VARS_FILE}" "${VARS_FILE}.bak"
chmod go-rwx "${VARS_FILE}.bak" 2>/dev/null || true
_tmpdir="$(mktemp -d "${TMPDIR:-/tmp}/tier-gen.XXXXXX")"
chmod 700 "${_tmpdir}"
{
    ( umask 077; _block "${V[CONFLUENT_TIER_S3_ACCESS_KEY]}" "${V[CONFLUENT_TIER_S3_SECRET_KEY]}" > "${_tmpdir}/block" )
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

echo "[INFO] Tiered Storage block ${_how} in ${VARS_FILE##*/} (backup: ${VARS_FILE##*/}.bak)"
_summary
echo ""
echo "[INFO] Next: install_confluent_tiered_storage_addon/1.0_tier_preflight.sh"
mcm_generator_register "${VARS_FILE}"
