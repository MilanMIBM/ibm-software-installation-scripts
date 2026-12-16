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
[[ -f "${_CP4D_REPO_ROOT}/src/helpers/confluent_tiered_storage_helpers.sh" ]] && source "${_CP4D_REPO_ROOT}/src/helpers/confluent_tiered_storage_helpers.sh"
source "${SCRIPT_DIR}/tier_scripts_lib.sh"

# ==============================================================================
# Confluent Tiered Storage - preflight (read-only)
# ------------------------------------------------------------------------------
# Checks that the installed Confluent Platform can tier to the bucket set in
# confluent_vars.sh. Changes nothing.
#
#   [1/6] settings (tier_check_config: values, bucket source, keys present)
#   [2/6] project + platform present (scripts: statefulset/broker, operator: Kafka CR)
#   [3/6] Confluent Platform version >= 7.6 (Tiered Storage GA)
#   [4/6] bucket: obc - StorageClass present and NooBaa Ready;
#         existing - bucket, endpoint and keys set
#   [5/6] brokers: confluent.tier.metadata.replication.factor <= brokers
#   [6/6] credentials Secret, notes (NooBaa not certified by Confluent, JBOD,
#         compacted topics are not tiered)
#
# Usage:
#   ./1.0_tier_preflight.sh
#
# Options:
#   -h, --help   this text
#
# Exit status: 0 ok (warnings allowed), 1 error, 2 blocked (the requested
# bucket source is impossible here, e.g. no ODF NooBaa on the cluster).
# ==============================================================================

while (( $# > 0 )); do
    case "$1" in
        -h|--help) tierl_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done

tierl_require_helpers
tierl_require_configured
tierl_defaults
eval "${OC_LOGIN:-true}"

NS="${PROJECT_CONFLUENT_SERVER:-}"
MODE="$(tierl_mode)"
SRC="${CONFLUENT_TIER_BUCKET_SOURCE}"
_errors=0 _blocked=0 _warns=0
_ok()      { print -r -- "  [OK]      $*"; }
_info()    { print -r -- "  [INFO]    $*"; }
_warn()    { print -r -- "  [WARN]    $*"; (( _warns += 1 )); }
_fail()    { print -r -- "  [ERROR]   $*"; (( _errors += 1 )); }
_block()   { print -r -- "  [BLOCKED] $*"; (( _blocked += 1 )); }

echo "=============================================================================="
echo " Confluent Tiered Storage preflight - project '${NS:-?}' (${MODE} mode)"
echo "=============================================================================="
echo "  bucket source: ${SRC}  enabled: ${CONFLUENT_TIER_ENABLED:-false}  new topics tier: ${CONFLUENT_TIER_ENABLE_DEFAULT}"
echo ""

# ------------------------------------------------------------------------------
echo "[1/6] Settings"
tier_enabled && _ok "CONFLUENT_TIER_ENABLED=true" \
    || _info "CONFLUENT_TIER_ENABLED=${CONFLUENT_TIER_ENABLED:-} - 1.2_tier_enable.sh sets it to true."
# The rules check the enabled state; the NooBaa certification note is reported in [6/6].
_cc_out="$(CONFLUENT_TIER_ENABLED=true tier_check_config 2>&1)"; _cc_rc=$?
_cc_out="$(print -r -- "${_cc_out}" | grep -v 'not on Confluent.s list of certified object stores' || true)"
[[ -n "${_cc_out}" ]] && print -r -- "${_cc_out}" | sed 's/^/        /'
if (( _cc_rc != 0 )); then
    _fail "tier_check_config reported errors (above)."
else
    _ok "settings valid"
fi
[[ -n "${NS}" ]] || _fail "PROJECT_CONFLUENT_SERVER is not set."

# ------------------------------------------------------------------------------
echo "[2/6] Project and platform"
if [[ -z "${NS}" ]] || ! oc get namespace "${NS}" >/dev/null 2>&1; then
    _fail "project '${NS}' not found - install the platform first (../full_installprocess-confluent_platform.sh)."
elif ! tierl_platform_present "${NS}"; then
    [[ "${MODE}" == operator ]] && _fail "no Kafka CR 'kafka' in ${NS} - install the platform first." \
        || _fail "no statefulset/broker in ${NS} - install the platform first."
else
    [[ "${MODE}" == operator ]] && _ok "Kafka CR kafka in ${NS}" || _ok "statefulset/broker in ${NS}"
fi

# ------------------------------------------------------------------------------
echo "[3/6] Confluent Platform version"
_cp="$(tierl_cp_version "${NS}")"
if [[ -z "${_cp}" || "${_cp}" != [0-9]* ]]; then
    _warn "could not read the running CP version (image tag '${_cp:-none}'); Tiered Storage needs >= 7.6."
elif tierl_ver_ge "${_cp}" 7.6; then
    _ok "CP ${_cp} (>= 7.6)"
else
    _fail "CP ${_cp} is older than 7.6 (Tiered Storage GA)."
fi

# ------------------------------------------------------------------------------
echo "[4/6] Bucket (${SRC})"
if [[ "${SRC}" == obc ]]; then
    _sc="${CONFLUENT_TIER_OBC_STORAGE_CLASS}"
    if obc_storage_class_present "${_sc}"; then
        _ok "StorageClass ${_sc} present"
    else
        _block "StorageClass ${_sc} not found - no ODF Multicloud Object Gateway (NooBaa) here; use --existing-bucket in 0_tier_prepare_template_config.sh."
    fi
    _phase="$(obc_noobaa_phase)"
    if [[ "${_phase}" == Ready ]]; then
        _ok "NooBaa (${OBC_NOOBAA_NS}/noobaa) Ready"
    elif [[ -z "${_phase}" ]]; then
        _block "no NooBaa (noobaas.noobaa.io/noobaa in ${OBC_NOOBAA_NS}) - ODF's object service is not installed."
    else
        _fail "NooBaa phase is ${_phase} (needs Ready)."
    fi
    # Read-only: the NooBaa pv-pool backing store pod is the one that absorbs the uploads. Never fails the preflight.
    # Live itz-bqahlr: the ODF default limit (400Mi) was OOM-killed by the upload burst, after which NooBaa
    # answered every write with 409 InvalidBucketState.
    _bs_json="$(oc get backingstore -n "${OBC_NOOBAA_NS}" -o json 2>/dev/null || true)"
    if [[ -n "${_bs_json}" ]]; then
        _bs_rows="$(print -r -- "${_bs_json}" | tierl_python -c '
import json, sys
def mem(v):
    v = str(v).strip()
    units = {"Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40, "K": 10**3, "M": 10**6, "G": 10**9, "T": 10**12}
    for u in sorted(units, key=len, reverse=True):
        if v.endswith(u):
            try:
                return int(float(v[:-len(u)]) * units[u])
            except ValueError:
                return None
    try:
        return int(float(v))
    except ValueError:
        return None
try:
    doc = json.load(sys.stdin)
except ValueError:
    sys.exit(0)
for it in doc.get("items", []) or []:
    spec = it.get("spec") or {}
    if "pvPool" not in spec and spec.get("type") != "pv-pool":
        continue
    lim = (((spec.get("pvPool") or {}).get("resources") or {}).get("limits") or {}).get("memory")
    b = mem(lim) if lim else 400 * 2**20
    print("%s %s %s" % (it.get("metadata", {}).get("name", ""), lim or "400Mi(default)", "low" if b is None or b < 2**30 else "ok"))
' 2>/dev/null || true)"
        _bs_patch='{"spec":{"pvPool":{"resources":{"requests":{"memory":"2Gi"},"limits":{"memory":"2Gi"}}}}}'
        while read -r _bs_name _bs_mem _bs_state; do
            [[ -n "${_bs_name}" ]] || continue
            if [[ "${_bs_state}" == low ]]; then
                _warn "NooBaa backing store ${_bs_name} (pv-pool) has a ${_bs_mem} memory limit (< 1Gi): tier uploads can OOM-kill its pod and NooBaa then answers every write with 409 InvalidBucketState. Remedy: oc patch backingstore ${_bs_name} -n ${OBC_NOOBAA_NS} --type merge -p '${_bs_patch}'"
            else
                _ok "NooBaa backing store ${_bs_name} (pv-pool) memory limit ${_bs_mem}"
            fi
            _bs_pods="$(oc get pods -n "${OBC_NOOBAA_NS}" -o json 2>/dev/null | NAME="${_bs_name}" tierl_python -c '
import json, os, sys
name = os.environ["NAME"]
try:
    doc = json.load(sys.stdin)
except ValueError:
    sys.exit(0)
for p in doc.get("items", []) or []:
    meta = p.get("metadata", {})
    if meta.get("labels", {}).get("pool") != name and not meta.get("name", "").startswith(name + "-noobaa-pod"):
        continue
    for cs in (p.get("status") or {}).get("containerStatuses", []) or []:
        last = ((cs.get("lastState") or {}).get("terminated") or {})
        if last.get("reason") == "OOMKilled":
            print(meta.get("name", ""), cs.get("restartCount", 0))
' 2>/dev/null || true)"
            if [[ -n "${_bs_pods}" ]]; then
                _warn "NooBaa backing store pod ${_bs_pods%% *} was restarted with reason OOMKilled (${_bs_pods##* } restart(s)): raise the pv-pool memory limit (see above); until then writes can fail with 409 InvalidBucketState."
            fi
        done <<< "${_bs_rows}"
    fi
    if obc_present "${NS}" "${CONFLUENT_TIER_OBC_NAME}"; then
        _info "ObjectBucketClaim ${CONFLUENT_TIER_OBC_NAME} exists (phase $(obc_phase "${NS}" "${CONFLUENT_TIER_OBC_NAME}")) - 1.1_tier_bucket.sh reuses it."
    else
        _info "ObjectBucketClaim ${CONFLUENT_TIER_OBC_NAME} will be created by 1.1_tier_bucket.sh."
    fi
else
    [[ -n "${CONFLUENT_TIER_S3_BUCKET}" ]] && _ok "bucket ${CONFLUENT_TIER_S3_BUCKET}" || _fail "CONFLUENT_TIER_S3_BUCKET is empty."
    [[ -n "${CONFLUENT_TIER_S3_ENDPOINT}" ]] && _ok "endpoint ${CONFLUENT_TIER_S3_ENDPOINT}" \
        || _info "no CONFLUENT_TIER_S3_ENDPOINT - AWS S3 (region ${CONFLUENT_TIER_S3_REGION})."
    if [[ -n "${CONFLUENT_TIER_S3_ACCESS_KEY:-}" && -n "${CONFLUENT_TIER_S3_SECRET_KEY:-}" ]]; then
        _ok "CONFLUENT_TIER_S3_ACCESS_KEY / _SECRET_KEY set (values not shown)"
    else
        _fail "CONFLUENT_TIER_S3_ACCESS_KEY and CONFLUENT_TIER_S3_SECRET_KEY are needed for an existing bucket."
    fi
fi

# ------------------------------------------------------------------------------
echo "[5/6] Brokers"
_brokers="$(tierl_broker_replicas "${NS}")"
_rf="${CONFLUENT_TIER_METADATA_RF:-}"
[[ -n "${_rf}" ]] || _rf=$(( _brokers < 3 ? _brokers : 3 ))
if [[ "${_rf}" != <1-> ]]; then
    _fail "CONFLUENT_TIER_METADATA_RF='${_rf}' is not a positive integer."
elif (( _rf > _brokers )); then
    _fail "confluent.tier.metadata.replication.factor ${_rf} > ${_brokers} broker(s)."
else
    _ok "${_brokers} broker(s), tier metadata replication factor ${_rf}"
fi

# ------------------------------------------------------------------------------
echo "[6/6] Credentials and notes"
if [[ -n "${NS}" ]] && tier_secret_present "${NS}"; then
    _ok "credentials secret $(tier_secret_name) present"
else
    _info "credentials secret $(tier_secret_name) will be created by 1.1_tier_bucket.sh."
fi
[[ "${SRC}" == obc ]] && _warn "ODF / NooBaa (MCG) is not on Confluent's certified object-store list: tiering works best-effort, unsupported by Confluent."
_info "JBOD (several log dirs per broker) is not supported with Tiered Storage - this repo uses one data volume per broker."
_info "compacted topics are not tiered (the tier cleaner feature stays off)."
[[ "${CONFLUENT_TIER_ENABLE_DEFAULT}" == true ]] || _info "CONFLUENT_TIER_ENABLE_DEFAULT=false: new topics are not tiered (enable per topic with x.1_tier_topic.sh)."

echo ""
if (( _blocked > 0 )); then
    echo "[BLOCKED] Preflight: ${_blocked} blocked, ${_errors} error(s), ${_warns} warning(s)." >&2
    exit 2
fi
if (( _errors > 0 )); then
    echo "[ERROR] Preflight: ${_errors} error(s), ${_warns} warning(s)." >&2
    exit 1
fi
echo "[INFO] Preflight passed (${_warns} warning(s)). Next: 1.1_tier_bucket.sh"
exit 0
