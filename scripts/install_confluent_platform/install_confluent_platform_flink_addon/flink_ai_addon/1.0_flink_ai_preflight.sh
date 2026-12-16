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
source "${SCRIPT_DIR}/flink_ai_scripts_lib.sh"

# ==============================================================================
# Flink AI add-on - preflight (read-only)
# ------------------------------------------------------------------------------
# Checks, changing nothing:
#   [1/8] the Flink AI settings (rules in confluent_flink_ai.py)
#   [2/8] the Flink add-on is installed (CMF Deployment in PROJECT_CONFLUENT_FLINK)
#   [3/8] CMF 2.5 or later (deployed image tag, else FLINK_CMF_CHART_VERSION)
#   [4/8] the Flink operator: cp-fko 1.16.1-cp1+ (OLM CSV) or Helm chart 1.161+
#   [5/8] nodes for the model servers: AVX2 on x86 (NFD labels; WARN when the
#         labels are absent - it cannot be told), arm64 fine, others not
#   [6/8] artifact storage: obc = StorageClass + NooBaa Ready; existing = set
#   [7/8] LLM endpoints well-formed (allow list + seed model)
#   [8/8] the local confluent CLI (statements) and curl (artifact REST upload)
#
# Usage:
#   ./1.0_flink_ai_preflight.sh
#
# Exit status: 0 ok (warnings allowed), 1 a check failed, 2 blocked (the Flink
# add-on or CMF is missing / too old).
# ==============================================================================

while (( $# > 0 )); do
    case "$1" in
        -h|--help) fai_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done

fai_require_helpers
flink_ai_configured || { echo "[ERROR] Flink AI is not configured (no Flink AI block in confluent_vars.sh) - run 0_flink_ai_prepare_template_config.sh." >&2; exit 1; }
fai_defaults
eval "${OC_LOGIN:-true}"

NS="${PROJECT_CONFLUENT_FLINK:-}"
_rc=0 _blocked=0
_fail()  { echo "[ERROR] $*" >&2; _rc=1; }
_block() { echo "[BLOCKED] $*" >&2; _blocked=1; }

echo "=============================================================================="
echo " Flink AI preflight - project '${NS:-?}' ($(cf_resolve_deploy_mode) mode)"
echo "=============================================================================="

echo "[1/8] Settings"
if flink_ai_check_config; then
    echo "[OK] The Flink AI settings pass the rules."
else
    _rc=1
fi

echo "[2/8] Flink add-on"
if [[ -z "${NS}" ]]; then
    _block "PROJECT_CONFLUENT_FLINK is not set - install the Flink add-on first."
elif ! oc get namespace "${NS}" &>/dev/null; then
    _block "Project '${NS}' does not exist - install the Flink add-on first (full_installprocess-confluent_flink.sh)."
elif [[ -z "$(oc get deployment confluent-manager-for-apache-flink -n "${NS}" -o name --ignore-not-found 2>/dev/null || true)" ]]; then
    _block "No CMF Deployment in '${NS}' - install the Flink add-on first."
else
    echo "[OK] CMF runs in '${NS}'."
fi

echo "[3/8] CMF version"
_img="$(oc get deployment confluent-manager-for-apache-flink -n "${NS:-x}" -o jsonpath='{.spec.template.spec.containers[0].image}' 2>/dev/null || true)"
_cmf="${_img##*:}"
[[ -z "${_cmf}" || "${_img}" == *@* || "${_cmf}" != <->.* ]] && _cmf="${FLINK_CMF_CHART_VERSION:-}"
if [[ -z "${_cmf}" ]]; then
    echo "[WARN] CMF version unknown - Flink AI needs CMF 2.5 or later."
elif fai_ver_ge "${_cmf}" 2.5; then
    echo "[OK] CMF ${_cmf} (>= 2.5: environment catalog, artifacts, Flink 2.3 compiler)."
else
    _block "CMF ${_cmf} is older than 2.5 - Flink AI needs CMF 2.5 (and its Flink 2.3 compiler)."
fi

echo "[4/8] Flink operator"
if cf_flink_is_olm; then
    _csv="$(oc get subscriptions.operators.coreos.com -n "${NS:-x}" -o jsonpath='{range .items[?(@.spec.name=="cp-fko")]}{.status.installedCSV}{end}' 2>/dev/null || true)"
    _v="${${_csv#*.v}%%-cp*}"
    _cp="${${_csv##*-cp}%%[^0-9]*}"
    if [[ -z "${_csv}" ]]; then
        echo "[WARN] No cp-fko CSV found in '${NS}' - Flink 2.3 pools need cp-fko 1.16.1-cp1 or later."
    elif fai_ver_ge "${_v}" 1.16.2 || { fai_ver_ge "${_v}" 1.16.1 && [[ "${_cp}" == <1-> ]]; }; then
        echo "[OK] ${_csv} (>= 1.16.1-cp1)."
    else
        _block "${_csv} is older than cp-fko 1.16.1-cp1 - Flink 2.3 pools do not run on it."
    fi
else
    _chart="${FLINK_OPERATOR_CHART_VERSION:-}"
    if [[ -n "${_chart}" ]] && ! fai_ver_ge "${_chart}" 1.161; then
        _block "Flink operator chart ${_chart} is older than 1.161 (cp 1.16.1) - Flink 2.3 pools do not run on it."
    else
        echo "[OK] Flink operator chart ${_chart:-?}."
    fi
fi

echo "[5/8] Nodes for the model servers"
_avx="$(oc get nodes -l 'feature.node.kubernetes.io/cpu-cpuid.AVX2=true' -o name 2>/dev/null | wc -l | tr -d ' ' || true)"
_avx2="$(oc get nodes -l 'cpu-feature.node.kubevirt.io/avx2=true' -o name 2>/dev/null | wc -l | tr -d ' ' || true)"
_arm="$(oc get nodes -l 'kubernetes.io/arch=arm64' -o name 2>/dev/null | wc -l | tr -d ' ' || true)"
_other="$(oc get nodes -l 'kubernetes.io/arch notin (amd64,arm64)' -o name 2>/dev/null | wc -l | tr -d ' ' || true)"
if (( ${_avx:-0} + ${_avx2:-0} > 0 )); then
    echo "[OK] $(( ${_avx:-0} > ${_avx2:-0} ? ${_avx:-0} : ${_avx2:-0} )) node(s) labelled AVX2 (x86-64-v3 needed by cp-flink-models on amd64)."
elif (( ${_arm:-0} > 0 )); then
    echo "[OK] ${_arm} arm64 node(s) (cp-flink-models ships arm64)."
else
    echo "[WARN] No node carries an AVX2 label (Node Feature Discovery absent?) - cannot tell whether the"
    echo "[WARN] CPUs have AVX2; cp-flink-models on amd64 needs it (the server exits otherwise)."
fi
(( ${_other:-0} > 0 )) && echo "[WARN] ${_other} node(s) are neither amd64 nor arm64 - cp-flink-models has no image for them."

echo "[6/8] Artifact storage (${FLINK_AI_ARTIFACTS_BUCKET_SOURCE})"
if [[ "${(L)FLINK_AI_ARTIFACTS_BUCKET_SOURCE}" == existing ]]; then
    [[ -n "${FLINK_AI_ARTIFACTS_S3_BUCKET}" && -n "${FLINK_AI_ARTIFACTS_S3_ENDPOINT}" ]] \
        && echo "[OK] Bucket ${FLINK_AI_ARTIFACTS_S3_BUCKET} at ${FLINK_AI_ARTIFACTS_S3_ENDPOINT}." \
        || _fail "existing bucket source: FLINK_AI_ARTIFACTS_S3_BUCKET and _S3_ENDPOINT must be set."
else
    if fai_obc_helpers 2>/dev/null && obc_storage_class_present "${FLINK_AI_OBC_STORAGE_CLASS}"; then
        echo "[OK] StorageClass ${FLINK_AI_OBC_STORAGE_CLASS} present."
    elif oc get storageclass "${FLINK_AI_OBC_STORAGE_CLASS}" &>/dev/null; then
        echo "[OK] StorageClass ${FLINK_AI_OBC_STORAGE_CLASS} present."
    else
        _fail "StorageClass ${FLINK_AI_OBC_STORAGE_CLASS} not found - ODF Multicloud Object Gateway (NooBaa) is needed for the obc source."
    fi
    if (( ${+functions[obc_noobaa_phase]} )); then
        _nb="$(obc_noobaa_phase 2>/dev/null || true)"
    else
        _nb="$(oc get noobaa -n openshift-storage -o jsonpath='{.items[0].status.phase}' 2>/dev/null || true)"
    fi
    if [[ "${_nb}" == Ready ]]; then
        echo "[OK] NooBaa Ready."
    elif [[ -z "${_nb}" ]]; then
        echo "[WARN] NooBaa status unreadable in openshift-storage - the claim may not bind."
    else
        _fail "NooBaa is ${_nb}, not Ready."
    fi
fi

echo "[7/8] LLM endpoints"
if ! flink_ai_llm_enabled; then
    echo "[INFO] LLM inference off (FLINK_AI_LLM_ENABLED=${FLINK_AI_LLM_ENABLED})."
else
    echo "[OK] Allow list: ${FLINK_AI_LLM_ALLOWED_ENDPOINTS:-(empty - x.1 --create adds an endpoint)}"
    [[ -n "${FLINK_AI_LLM_MODEL_NAME}" ]] && echo "[OK] Seed model ${FLINK_AI_LLM_MODEL_NAME} -> ${FLINK_AI_LLM_ENDPOINT:-?} (checked in [1/8])."
fi

echo "[8/8] Local tools"
if command -v confluent &>/dev/null; then
    _cli="$(confluent version 2>/dev/null | awk '/^Version:/ {print $2; exit}' || true)"
    _cli="${_cli#v}"
    if [[ -n "${_cli}" ]] && fai_ver_ge "${_cli}" 4.79; then
        echo "[OK] confluent CLI ${_cli}."
    else
        echo "[OK] confluent CLI ${_cli:-?} (statements). Artifacts use the CMF REST API (CLI artifact commands need 4.79+)."
    fi
else
    _fail "The confluent CLI is not on PATH - the CMF statements (CREATE FUNCTION / MODEL) need it."
fi
command -v curl &>/dev/null && echo "[OK] curl (artifact upload over CMF REST)." || _fail "curl is not on PATH."

echo ""
if (( _blocked )); then
    echo "[BLOCKED] Flink AI cannot be enabled yet (see above)." >&2
    exit 2
fi
if (( _rc )); then
    echo "[ERROR] Preflight failed (see above)." >&2
    exit 1
fi
echo "[INFO] Preflight passed. Next: 1.1_flink_ai_enable.sh"
