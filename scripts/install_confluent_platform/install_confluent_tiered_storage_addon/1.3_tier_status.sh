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
# Confluent Tiered Storage - status (and an end-to-end check)
# ------------------------------------------------------------------------------
# Reports what is active:
#
#   [1/4] settings from confluent_vars.sh
#   [2/4] bucket: ObjectBucketClaim phase (obc), credentials Secret present
#   [3/4] brokers: the effective confluent.tier.* broker config
#         (kafka-configs --describe --all for the broker's node.id, else for
#         all brokers, else the broker's properties file; when none answers the
#         Kafka CR / StatefulSet spec, and an inconclusive probe is a warning)
#         and the internal topic _confluent-tier-state
#   [4/4] --verify only: topic tier-verify (segment.bytes 1048576,
#         confluent.tier.local.hotset.ms 0, retention.ms 3600000), ~5 MB
#         produced, wait until the archiver has moved the closed segments to
#         the bucket (the local log size of the partition drops, kafka-log-dirs),
#         consume from the beginning (the old segments now come from the bucket)
#         and compare the count; the topic is deleted unless --keep-topic
#
# Usage:
#   ./1.3_tier_status.sh [--verify] [--keep-topic] [--topic NAME] [--records N] [--verify-timeout S]
#
# Options:
#   --verify            run the end-to-end check [4/4] (creates and deletes a topic)
#   --keep-topic        keep the verify topic afterwards
#   --topic NAME        verify topic name (tier-verify)
#   --records N         1 KiB records to produce (5000, ~5 MB)
#   --verify-timeout S  seconds to wait for the upload (300)
#   -h, --help          this text
#
# Exit status: 0 everything requested is active, 1 something is missing or
# the verify failed.
# ==============================================================================

VERIFY=false KEEP_TOPIC=false TOPIC=tier-verify RECORDS=5000 VTIMEOUT=300
while (( $# > 0 )); do
    case "$1" in
        --verify)         VERIFY=true; shift ;;
        --keep-topic)     KEEP_TOPIC=true; shift ;;
        --topic)          h_need_value "$1" "${2:-}"; TOPIC="$2"; shift 2 ;;
        --records)        h_need_value "$1" "${2:-}"; RECORDS="$2"; shift 2 ;;
        --verify-timeout) h_need_value "$1" "${2:-}"; VTIMEOUT="$2"; shift 2 ;;
        -h|--help)        tierl_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done
[[ "${RECORDS}" == <1-> && "${VTIMEOUT}" == <1-> ]] || { echo "[ERROR] --records and --verify-timeout must be positive integers." >&2; exit 1; }
[[ "${TOPIC}" =~ '^[A-Za-z0-9._-]+$' ]] || { echo "[ERROR] --topic '${TOPIC}' is not a valid topic name." >&2; exit 1; }

tierl_require_helpers
tierl_require_configured
tierl_defaults
eval "${OC_LOGIN:-true}"

NS="${PROJECT_CONFLUENT_SERVER:-}"
MODE="$(tierl_mode)"
SRC="${CONFLUENT_TIER_BUCKET_SOURCE}"
oc get namespace "${NS}" >/dev/null 2>&1 || { echo "[ERROR] Project '${NS}' does not exist." >&2; exit 1; }
_problems=0
_row() { printf '  %-26s %s\n' "$1" "$2"; }
_bad() { _row "$1" "$2"; (( _problems += 1 )); }

echo "=============================================================================="
echo " Confluent Tiered Storage status - project '${NS}' (${MODE} mode)"
echo "=============================================================================="

# ------------------------------------------------------------------------------
echo "[1/4] Settings"
_row "enabled" "${CONFLUENT_TIER_ENABLED:-false}"
_row "bucket source" "${SRC}"
_row "bucket" "${CONFLUENT_TIER_S3_BUCKET:--}"
_row "endpoint" "${CONFLUENT_TIER_S3_ENDPOINT:-AWS S3}"
_row "region / prefix" "${CONFLUENT_TIER_S3_REGION} / ${CONFLUENT_TIER_S3_PREFIX:-(none)}"
_row "new topics tier" "${CONFLUENT_TIER_ENABLE_DEFAULT}"
_row "local hotset (ms)" "${CONFLUENT_TIER_HOTSET_MS}"
if ! tier_enabled; then
    echo ""
    echo "[INFO] CONFLUENT_TIER_ENABLED is not true - nothing is expected on the brokers (1.2_tier_enable.sh switches it on)."
fi

# ------------------------------------------------------------------------------
echo "[2/4] Bucket and credentials"
if [[ "${SRC}" == obc ]]; then
    _phase="$(obc_phase "${NS}" "${CONFLUENT_TIER_OBC_NAME}")"
    if [[ "${_phase}" == Bound ]]; then
        _row "ObjectBucketClaim" "Bound (${CONFLUENT_TIER_OBC_NAME})"
    elif tier_enabled; then
        _bad "ObjectBucketClaim" "${_phase:-MISSING} (${CONFLUENT_TIER_OBC_NAME}) - run 1.1_tier_bucket.sh"
    else
        _row "ObjectBucketClaim" "${_phase:-none} (${CONFLUENT_TIER_OBC_NAME})"
    fi
fi
if tier_secret_present "${NS}"; then
    _row "credentials secret" "present ($(tier_secret_name))"
elif tier_enabled; then
    _bad "credentials secret" "MISSING ($(tier_secret_name)) - run 1.1_tier_bucket.sh"
else
    _row "credentials secret" "none"
fi

# ------------------------------------------------------------------------------
echo "[3/4] Brokers"
_client=true
tierl_client_setup "${NS}" || { _client=false; echo "  [WARN] no admin client credentials for the broker pod - falling back to the properties file." >&2; }
_cfg=()
[[ -n "${TIERL_CFG}" ]] && _cfg=(--command-config "${TIERL_CFG}")
# Probe order (which form CP 8.4's kafka-configs takes is UNVERIFIED live):
#   1. kafka-configs --entity-name <node.id> --describe --all  (node.id from the properties file, else the pod ordinal)
#   2. kafka-configs --describe --all without --entity-name
#   3. the broker's properties file
# A probe that does not answer leaves the result inconclusive (a warning, not a problem);
# then the Kafka CR / broker StatefulSet spec is compared instead.
_props=/etc/kafka/kafka.properties
[[ "${MODE}" == operator ]] && _props=/mnt/config/shared/kafka.properties
_tier_keys() { sed -n 's/^[[:space:]]*\(confluent\.tier\.[^ ]*\).*/\1/p' | sort -u; }
_eff="" _eff_src="" _probed=false
if ${_client}; then
    _id="$(tierl_exec "${NS}" sh -c "grep -E '^(node|broker)\\.id=' ${_props} 2>/dev/null | head -1 | cut -d= -f2" 2>/dev/null | tr -d '[:space:]' || true)"
    [[ "${_id}" == <-> ]] || _id="${TIERL_POD##*-}"
    for _form in named all; do
        _args=(--describe --entity-type brokers --all)
        if [[ "${_form}" == named ]]; then
            [[ "${_id}" == <-> ]] || continue
            _args+=(--entity-name "${_id}")
        fi
        _out="" _rc=0
        _out="$(tierl_exec "${NS}" kafka-configs --bootstrap-server "${TIERL_BOOTSTRAP}" "${_cfg[@]}" "${_args[@]}" 2>/dev/null)" || _rc=$?
        if (( _rc == 0 )) && print -r -- "${_out}" | grep -q 'configs for broker'; then
            _probed=true
            _eff="$(print -r -- "${_out}" | _tier_keys)"
            _eff_src="kafka-configs (${_form}${${_form:#all}:+ ${_id}})"
            [[ -n "${_eff}" ]] && break
        fi
    done
fi
if [[ -z "${_eff}" ]]; then
    _out="" _rc=0
    _out="$(tierl_exec "${NS}" sh -c "test -r ${_props} && grep -E '^confluent\\.tier\\.' ${_props}; test -r ${_props}" 2>/dev/null)" || _rc=$?
    if (( _rc == 0 )); then
        _probed=true
        _eff="$(print -r -- "${_out}" | sort -u)"
        _eff_src="${TIERL_POD}:${_props}"
    fi
fi
if [[ -n "${_eff}" ]]; then
    echo "  effective (${_eff_src}):"
    print -r -- "${_eff}" | sed 's/^/    /'
elif ${_probed}; then
    echo "  effective (${_eff_src}): no confluent.tier.* settings found"
else
    echo "  [WARN] effective broker config could not be read (kafka-configs and ${_props} did not answer)." >&2
fi
if tier_enabled; then
    if print -r -- "${_eff}" | grep -qx 'confluent.tier.feature=true'; then
        _row "confluent.tier.feature" "true"
    elif ${_probed}; then
        _bad "confluent.tier.feature" "NOT true on ${TIERL_POD} - run 1.2_tier_enable.sh"
    elif tierl_platform_in_sync "${NS}"; then
        _row "confluent.tier.feature" "true in the $([[ "${MODE}" == operator ]] && print -r -- 'Kafka CR' || print -r -- 'broker StatefulSet') (effective config inconclusive)"
    else
        _bad "confluent.tier.feature" "not in the $([[ "${MODE}" == operator ]] && print -r -- 'Kafka CR' || print -r -- 'broker StatefulSet') and the effective config could not be read - run 1.2_tier_enable.sh"
    fi
fi
_topics=""
${_client} && _topics="$(tierl_exec "${NS}" kafka-topics --bootstrap-server "${TIERL_BOOTSTRAP}" "${_cfg[@]}" --list 2>/dev/null || true)"
if print -r -- "${_topics}" | grep -qx "${TIERL_STATE_TOPIC}"; then
    _row "${TIERL_STATE_TOPIC}" "present"
elif tier_enabled && ${_client} && [[ -z "${_topics}" ]]; then
    echo "  [WARN] could not list topics - ${TIERL_STATE_TOPIC} not checked." >&2
    _row "${TIERL_STATE_TOPIC}" "not checked (topic list unavailable)"
elif tier_enabled && ${_client}; then
    _bad "${TIERL_STATE_TOPIC}" "MISSING (the brokers have not started tiering)"
else
    _row "${TIERL_STATE_TOPIC}" "$(${_client} && print -r -- absent || print -r -- 'not checked')"
fi

# ------------------------------------------------------------------------------
echo "[4/4] End-to-end check"
_verify() {
    local brokers rf bytes e=0 i=0 n size count interval="${TIERL_POLL_INTERVAL}"
    local -a pcfg=() ccfg=()
    [[ -n "${TIERL_CFG}" ]] && pcfg=(--producer.config "${TIERL_CFG}") ccfg=(--consumer.config "${TIERL_CFG}")
    brokers="$(tierl_broker_replicas "${NS}")"
    rf=$(( brokers < 3 ? brokers : 3 ))
    bytes=$(( RECORDS * 1024 ))
    echo "  [a] topic ${TOPIC} (rf ${rf}, segment.bytes 1048576, hotset 0)"
    tierl_exec "${NS}" kafka-topics --bootstrap-server "${TIERL_BOOTSTRAP}" "${_cfg[@]}" --create --if-not-exists \
        --topic "${TOPIC}" --partitions 1 --replication-factor "${rf}" \
        --config segment.bytes=1048576 --config confluent.tier.enable=true \
        --config confluent.tier.local.hotset.ms=0 --config retention.ms=3600000 >/dev/null \
        || { echo "  [ERROR] could not create topic ${TOPIC}." >&2; return 1; }
    echo "  [b] producing ${RECORDS} x 1 KiB records"
    tierl_exec "${NS}" kafka-producer-perf-test --topic "${TOPIC}" --num-records "${RECORDS}" --record-size 1024 \
        --throughput -1 --producer-props "bootstrap.servers=${TIERL_BOOTSTRAP}" acks=all "${pcfg[@]}" 2>/dev/null | tail -1 \
        | sed 's/^/      /' || { echo "  [ERROR] producing failed." >&2; return 1; }
    echo "  [c] waiting for the archiver (an uploaded segment of ${TOPIC} in a broker log, or the local log size below $(( bytes / 2 )) bytes; timeout ${VTIMEOUT}s)"
    # Live itz-bqahlr: the local segments are only deleted by the retention thread
    # (log.retention.check.interval.ms, 5 min), so the size drop lags the upload. The
    # leader logs "Finalized TierSegmentUploadComplete(... topicIdPartition=<id>:<topic>-0 ...)"
    # once a segment is in the bucket: that is the primary signal.
    local -a bpods=()
    local bp ups cnt since tid
    # The topic id makes the match exact (a deleted earlier tier-verify has another id).
    tid="$(tierl_exec "${NS}" kafka-topics --bootstrap-server "${TIERL_BOOTSTRAP}" "${_cfg[@]}" --describe \
        --topic "${TOPIC}" 2>/dev/null | sed -n 's/.*TopicId:[[:space:]]*\([^[:space:]]*\).*/\1/p' | head -1 || true)"
    # Without the topic id a stale line of an earlier, deleted tier-verify could match: use the size signal only.
    [[ -n "${tid}" ]] || echo "  [WARN] could not read the topic id of ${TOPIC}; waiting on the local size drop only." >&2
    since="$(( VTIMEOUT + 600 ))s"
    for (( bp = 0; bp < brokers; bp++ )); do
        if cf_is_operator_mode; then bpods+=("kafka-${bp}"); else bpods+=("broker-${bp}"); fi
    done
    n=$(( (VTIMEOUT + interval - 1) / interval + 1 ))
    while true; do
        (( i += 1 ))
        ups=0
        if [[ -n "${tid}" ]]; then
            for bp in "${bpods[@]}"; do
                # grep -c prints 0 and exits 1 on no match (|| true keeps pipefail quiet); default 0 if nothing came back
                cnt="$(oc logs "${bp}" -c "${TIERL_CONTAINER}" -n "${NS}" --since="${since}" 2>/dev/null \
                    | grep -c "Finalized TierSegmentUploadComplete.*${tid}:${TOPIC}-0," || true)"
                [[ "${cnt}" == <-> ]] || cnt=0
                (( ups += cnt ))
            done
        fi
        if (( ups > 0 )); then
            print -r -- "  [${i}/${n}] ${ups} segment upload(s) of ${TOPIC} finalized in the bucket [${e}s/${VTIMEOUT}s]"
            break
        fi
        size="$(tierl_exec "${NS}" kafka-log-dirs --bootstrap-server "${TIERL_BOOTSTRAP}" "${_cfg[@]}" --describe \
            --topic-list "${TOPIC}" 2>/dev/null | TIER_TOPIC="${TOPIC}" tierl_python -c '
import json, os, sys
topic, best = os.environ["TIER_TOPIC"], None
for line in sys.stdin:
    line = line.strip()
    if not line.startswith("{"):
        continue
    try:
        doc = json.loads(line)
    except ValueError:
        continue
    for broker in doc.get("brokers", []):
        total = sum(p.get("size", 0) for d in broker.get("logDirs", []) for p in d.get("partitions", [])
                    if p.get("partition", "").rsplit("-", 1)[0] == topic)
        best = total if best is None else max(best, total)
print("" if best is None else best)
' 2>/dev/null || true)"
        print -r -- "  [${i}/${n}] local size of ${TOPIC}: ${size:-unknown} bytes (produced ~${bytes}) [${e}s/${VTIMEOUT}s]"
        if [[ "${size}" == <-> ]] && (( size < bytes / 2 )); then
            break
        fi
        if (( e >= VTIMEOUT )); then
            echo "  [ERROR] the closed segments were not moved to the bucket within ${VTIMEOUT}s (check the broker logs for TierArchiver / S3 errors)." >&2
            return 1
        fi
        sleep "${interval}"
        e=$(( e + interval ))
    done
    echo "  [d] consuming from the beginning (tiered segments are read back from the bucket)"
    # Count only the perf-test payload lines (1024 random A-Z); the Kafka 4 tools print a
    # "--consumer.config is deprecated" warning on stdout that wc -l counted as a record.
    local ccmd="kafka-console-consumer --bootstrap-server ${TIERL_BOOTSTRAP} --topic ${TOPIC} --from-beginning --max-messages ${RECORDS} --timeout-ms 120000 ${ccfg[*]} 2>/dev/null | grep -cE '^[A-Z]{1024}\$'"
    count="$(tierl_exec "${NS}" sh -c "${ccmd}" 2>/dev/null | tr -d '[:space:]' || true)"
    if [[ "${count}" == "${RECORDS}" ]]; then
        echo "  [OK] read back ${count}/${RECORDS} records"
    else
        echo "  [ERROR] read back ${count:-0}/${RECORDS} records." >&2
        return 1
    fi
    return 0
}
if ! ${VERIFY}; then
    echo "  [INFO] not requested (--verify)."
elif ! tier_enabled; then
    _bad "verify" "skipped - CONFLUENT_TIER_ENABLED is not true"
elif ! ${_client}; then
    _bad "verify" "skipped - no admin client credentials for the broker pod"
else
    _vrc=0
    _verify || _vrc=1
    if ${KEEP_TOPIC}; then
        echo "  [INFO] --keep-topic: ${TOPIC} kept."
    else
        tierl_exec "${NS}" kafka-topics --bootstrap-server "${TIERL_BOOTSTRAP}" "${_cfg[@]}" --delete --topic "${TOPIC}" \
            >/dev/null 2>&1 && echo "  [INFO] topic ${TOPIC} deleted (its tiered objects go after confluent.tier.topic.delete.check.interval.ms)." \
            || echo "  [WARN] could not delete topic ${TOPIC}." >&2
    fi
    (( _vrc == 0 )) && _row "verify" "PASSED" || _bad "verify" "FAILED (above)"
fi
tierl_client_cleanup "${NS}"

echo ""
if (( _problems > 0 )); then
    echo "[ERROR] Tiered storage: ${_problems} problem(s) above." >&2
    exit 1
fi
echo "[INFO] Tiered storage status OK."
exit 0
