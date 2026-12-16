#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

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
[[ -f "${_CP4D_REPO_ROOT}/src/helpers/confluent_tiered_storage_helpers.sh" ]] && source "${_CP4D_REPO_ROOT}/src/helpers/confluent_tiered_storage_helpers.sh"
source "${SCRIPT_DIR}/tier_scripts_lib.sh"

# ==============================================================================
# Confluent Tiered Storage - bucket and credentials Secret
# ------------------------------------------------------------------------------
# Prepares what the brokers need before tiering is switched on:
#
#   [1/3] bucket
#         obc:      ObjectBucketClaim CONFLUENT_TIER_OBC_NAME in the Kafka
#                   namespace (ODF NooBaa), waits for Bound, then saves
#                   CONFLUENT_TIER_S3_BUCKET / _S3_ENDPOINT / _S3_REGION to
#                   confluent_vars.sh (in-cluster http://s3.openshift-storage.svc:80)
#         existing: checks CONFLUENT_TIER_S3_BUCKET and the S3 keys are set
#   [2/3] Secret CONFLUENT_TIER_CREDENTIALS_SECRET, key s3-credentials.properties
#         (accessKey= / secretKey=) from the OBC's Secret or the existing keys,
#         applied idempotently; the keys never reach argv, the terminal or a
#         file that stays on disk
#   [3/3] summary
#
# Safe to re-run. Does not touch the brokers: 1.2_tier_enable.sh rolls them.
#
# Usage:
#   ./1.1_tier_bucket.sh [--dry-run] [--timeout S] [--from-platform-chain]
#
# Options:
#   --dry-run              report what would change, change nothing
#   --timeout S            seconds to wait for the claim to be Bound (300)
#   --from-platform-chain  called by ../full_installprocess-confluent_platform.sh
#                          before its install step: nothing to do (exit 0) when
#                          CONFLUENT_TIER_ENABLED is not true
#   -h, --help             this text
# ==============================================================================

DRY_RUN=false
FROM_CHAIN=false
TIMEOUT=300
while (( $# > 0 )); do
    case "$1" in
        --dry-run)             DRY_RUN=true; shift ;;
        --timeout)             h_need_value "$1" "${2:-}"; TIMEOUT="$2"; shift 2 ;;
        --from-platform-chain) FROM_CHAIN=true; shift ;;
        -h|--help)             tierl_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done
[[ "${TIMEOUT}" == <1-> ]] || { echo "[ERROR] --timeout must be a positive number of seconds." >&2; exit 1; }
export DRY_RUN

tierl_require_helpers
tierl_require_configured
tierl_defaults
if ${FROM_CHAIN} && ! tier_enabled; then
    echo "[INFO] CONFLUENT_TIER_ENABLED=${CONFLUENT_TIER_ENABLED:-} - tiered storage is configured but not enabled"
    echo "[INFO] (removed with x.0_tier_disable.sh --remove?); the platform chain prepares no bucket."
    exit 0
fi
eval "${OC_LOGIN:-true}"

NS="${PROJECT_CONFLUENT_SERVER:-}"
SRC="${CONFLUENT_TIER_BUCKET_SOURCE}"
[[ -n "${NS}" ]] || { echo "[ERROR] PROJECT_CONFLUENT_SERVER is not set." >&2; exit 1; }
if ! oc get namespace "${NS}" >/dev/null 2>&1; then
    echo "[ERROR] Project '${NS}' does not exist - run ../1.0_confluent_prep.sh (or the platform installer) first." >&2
    exit 1
fi
if [[ "${SRC}" != (obc|existing) ]]; then
    echo "[ERROR] CONFLUENT_TIER_BUCKET_SOURCE='${SRC}' must be obc or existing." >&2
    exit 1
fi

echo "=============================================================================="
echo " Confluent Tiered Storage bucket - project '${NS}' (source ${SRC})"
echo "=============================================================================="

# ------------------------------------------------------------------------------
echo "[1/3] Bucket"
if [[ "${SRC}" == obc ]]; then
    if ! obc_storage_class_present "${CONFLUENT_TIER_OBC_STORAGE_CLASS}"; then
        echo "[BLOCKED] StorageClass ${CONFLUENT_TIER_OBC_STORAGE_CLASS} not found - no ODF NooBaa on this cluster." >&2
        echo "[BLOCKED] Use an existing bucket: 0_tier_prepare_template_config.sh --existing-bucket --bucket ... ." >&2
        exit 2
    fi
    _dry=()
    ${DRY_RUN} && _dry=(--dry-run)
    OBC_ADDON_LABEL=tiered-storage obc_ensure "${NS}" "${CONFLUENT_TIER_OBC_NAME}" \
        --storage-class "${CONFLUENT_TIER_OBC_STORAGE_CLASS}" --timeout "${TIMEOUT}" "${_dry[@]}" || exit 1
    if ${DRY_RUN}; then
        echo "  [DRY-RUN] save CONFLUENT_TIER_S3_BUCKET / _S3_ENDPOINT / _S3_REGION from ConfigMap ${CONFLUENT_TIER_OBC_NAME}"
    else
        _bucket="$(obc_bucket_name "${NS}" "${CONFLUENT_TIER_OBC_NAME}" || true)"
        _endpoint="$(obc_endpoint "${NS}" "${CONFLUENT_TIER_OBC_NAME}" || true)"
        _region="$(obc_region "${NS}" "${CONFLUENT_TIER_OBC_NAME}" || true)"
        if [[ -z "${_bucket}" || -z "${_endpoint}" ]]; then
            echo "[ERROR] ConfigMap ${CONFLUENT_TIER_OBC_NAME} in ${NS} has no BUCKET_NAME / BUCKET_HOST yet." >&2
            exit 1
        fi
        tierl_persist CONFLUENT_TIER_S3_BUCKET "${_bucket}"
        tierl_persist CONFLUENT_TIER_S3_ENDPOINT "${_endpoint}"
        tierl_persist CONFLUENT_TIER_S3_REGION "${_region:-us-east-1}"
    fi
else
    _missing=()
    [[ -n "${CONFLUENT_TIER_S3_BUCKET}" ]] || _missing+=(CONFLUENT_TIER_S3_BUCKET)
    [[ -n "${CONFLUENT_TIER_S3_ACCESS_KEY:-}" ]] || _missing+=(CONFLUENT_TIER_S3_ACCESS_KEY)
    [[ -n "${CONFLUENT_TIER_S3_SECRET_KEY:-}" ]] || _missing+=(CONFLUENT_TIER_S3_SECRET_KEY)
    if (( ${#_missing} )); then
        echo "[ERROR] CONFLUENT_TIER_BUCKET_SOURCE=existing needs: ${(j:, :)_missing} (0_tier_prepare_template_config.sh)." >&2
        exit 1
    fi
    echo "[INFO] Existing bucket ${CONFLUENT_TIER_S3_BUCKET} at ${CONFLUENT_TIER_S3_ENDPOINT:-AWS S3 (${CONFLUENT_TIER_S3_REGION})} - nothing to create."
fi

# ------------------------------------------------------------------------------
echo "[2/3] Credentials secret $(tier_secret_name)"
tier_ensure_credentials_secret "${NS}" || exit 1

# ------------------------------------------------------------------------------
echo "[3/3] Summary"
printf '  %-28s %s\n' \
    "bucket" "${CONFLUENT_TIER_S3_BUCKET:-(after the claim is Bound)}" \
    "endpoint" "${CONFLUENT_TIER_S3_ENDPOINT:-AWS S3}" \
    "region" "${CONFLUENT_TIER_S3_REGION}" \
    "credentials secret" "$(tier_secret_name) (key s3-credentials.properties)"
echo ""
if ${DRY_RUN}; then
    echo "[INFO] --dry-run: nothing was changed."
else
    echo "[INFO] Bucket ready. Next: 1.2_tier_enable.sh (rolls the brokers)."
fi
