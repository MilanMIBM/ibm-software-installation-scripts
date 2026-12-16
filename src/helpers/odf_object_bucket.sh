#!/bin/zsh
# =============================================================================
# odf_object_bucket.sh - OpenShift Data Foundation (NooBaa / MCG) bucket helpers
# -----------------------------------------------------------------------------
# An ObjectBucketClaim (objectbucket.io/v1alpha1) asks NooBaa for a bucket; the
# provisioner answers with a ConfigMap and a Secret named like the claim, in
# the claim's namespace:
#   ConfigMap <name>: BUCKET_HOST, BUCKET_PORT, BUCKET_NAME, BUCKET_REGION, ...
#   Secret    <name>: AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY
# Used by the Tiered Storage add-on (bucket in the Kafka namespace) and Flink
# AI (CMF artifact bucket in the Flink namespace).
#
#     source "${_CP4D_REPO_ROOT}/src/helpers/odf_object_bucket.sh"
#
# Sourcing defines functions only: no output, no cluster call. Every function
# keeps the caller's REPLY, returns 0/1 and never prints a credential.
# Contract: .claude/plans/confluent-addons-wave2/README.md section 1.
#
#   obc_ensure <ns> <name> [--storage-class SC] [--timeout S] [--dry-run]
#       creates the claim when missing (labels app.kubernetes.io/part-of=confluent,
#       confluent.ibm-scripts/addon=${OBC_ADDON_LABEL:-bucket}), waits for phase Bound
#   obc_bucket_name <ns> <name>       stdout: BUCKET_NAME
#   obc_endpoint <ns> <name>          stdout: http://<host>:80 for the in-cluster NooBaa
#                                     service, else https://<host>:<BUCKET_PORT>
#   obc_region <ns> <name>            stdout: BUCKET_REGION, us-east-1 when empty
#   obc_secret_name <ns> <name>       stdout: <name> (AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY)
#   obc_phase <ns> <name>             stdout: .status.phase (empty when absent)
#   obc_present <ns> <name>           status 0 when the claim exists
#   obc_delete <ns> <name> [--dry-run]  deletes the claim (reclaimPolicy Delete: bucket + objects go)
#   obc_storage_class_present [SC]    status 0 when the StorageClass exists
#   obc_noobaa_phase                  stdout: phase of noobaa/noobaa in openshift-storage
# =============================================================================

[[ -n "${_OBC_HELPERS_LOADED:-}" ]] && return 0
_OBC_HELPERS_LOADED=1

OBC_API="objectbucket.io/v1alpha1"
OBC_RES="objectbucketclaims.objectbucket.io"
OBC_DEFAULT_STORAGE_CLASS="openshift-storage.noobaa.io"
OBC_NOOBAA_NS="${OBC_NOOBAA_NS:-openshift-storage}"
# In-cluster S3 hosts of the NooBaa "s3" Service: plain HTTP on port 80 needs no
# truststore (the 443 port carries a service-CA certificate).
OBC_INTERNAL_HOSTS=(
    "s3.${OBC_NOOBAA_NS}.svc"
    "s3.${OBC_NOOBAA_NS}.svc.cluster.local"
)

# _obc_cm <ns> <name> <key> - REPLY = the ConfigMap value (empty when absent).
_obc_cm() {
    REPLY="$(oc get configmap "$2" -n "$1" -o jsonpath="{.data.$3}" 2>/dev/null || true)"
}

obc_present() {
    [[ -n "${1:-}" && -n "${2:-}" ]] || return 1
    [[ -n "$(oc get "${OBC_RES}" "$2" -n "$1" -o name --ignore-not-found 2>/dev/null)" ]]
}

obc_phase() {
    [[ -n "${1:-}" && -n "${2:-}" ]] || return 1
    oc get "${OBC_RES}" "$2" -n "$1" -o jsonpath='{.status.phase}' 2>/dev/null || true
    return 0
}

obc_storage_class_present() {
    local sc="${1:-${OBC_DEFAULT_STORAGE_CLASS}}"
    [[ -n "$(oc get storageclass "${sc}" -o name --ignore-not-found 2>/dev/null)" ]]
}

obc_noobaa_phase() {
    oc get noobaas.noobaa.io noobaa -n "${OBC_NOOBAA_NS}" -o jsonpath='{.status.phase}' 2>/dev/null || true
    return 0
}

# _obc_manifest <ns> <name> <sc> - the claim YAML on stdout (no secret in it).
_obc_manifest() {
    cat <<EOF
apiVersion: ${OBC_API}
kind: ObjectBucketClaim
metadata:
  name: $2
  namespace: $1
  labels:
    app.kubernetes.io/part-of: confluent
    confluent.ibm-scripts/addon: ${OBC_ADDON_LABEL:-bucket}
spec:
  generateBucketName: $2
  storageClassName: $3
EOF
}

obc_ensure() {
    local REPLY MATCH MBEGIN MEND
    local -a match mbegin mend
    local ns="${1:-}" name="${2:-}" sc="${OBC_DEFAULT_STORAGE_CLASS}" timeout=300 dry=false
    if [[ -z "${ns}" || -z "${name}" ]]; then
        print -r -- "[ERROR] obc_ensure: <namespace> <name> required." >&2
        return 1
    fi
    shift 2
    while (( $# > 0 )); do
        case "$1" in
            --storage-class) sc="${2:-}"; shift 2 ;;
            --timeout)       timeout="${2:-300}"; shift 2 ;;
            --dry-run)       dry=true; shift ;;
            *) print -r -- "[ERROR] obc_ensure: unknown argument '$1'." >&2; return 1 ;;
        esac
    done
    [[ "${timeout}" == <-> ]] || timeout=300
    [[ -n "${sc}" ]] || sc="${OBC_DEFAULT_STORAGE_CLASS}"
    if [[ ! "${name}" =~ '^[a-z0-9]([-a-z0-9]*[a-z0-9])?$' ]] || (( ${#name} > 63 )); then
        print -r -- "[ERROR] ObjectBucketClaim name '${name}' must be a DNS-1123 label." >&2
        return 1
    fi
    local exists=false
    obc_present "${ns}" "${name}" && exists=true
    if ${dry}; then
        if ${exists}; then
            print -r -- "  [DRY-RUN] ObjectBucketClaim ${name} exists in ${ns} (phase $(obc_phase "${ns}" "${name}")) - kept"
        else
            print -r -- "  [DRY-RUN] oc apply ObjectBucketClaim ${name} (storageClassName ${sc}) -n ${ns}; wait for phase Bound (${timeout}s)"
        fi
        return 0
    fi
    if ${exists}; then
        print -r -- "[INFO] ObjectBucketClaim ${name} already exists in ${ns}."
    else
        print -r -- "[INFO] Creating ObjectBucketClaim ${name} in ${ns} (storage class ${sc})."
        _obc_manifest "${ns}" "${name}" "${sc}" | oc apply -f - >/dev/null || {
            print -r -- "[ERROR] Could not create ObjectBucketClaim ${name} in ${ns}." >&2
            return 1
        }
    fi
    local interval="${OBC_POLL_INTERVAL:-${CFO_POLL_INTERVAL:-5}}" e=0 i=0 n phase
    [[ "${interval}" == <-> ]] && (( interval > 0 )) || interval=5
    n=$(( (timeout + interval - 1) / interval + 1 ))
    while true; do
        (( i += 1 ))
        phase="$(obc_phase "${ns}" "${name}")"
        print -r -- "  [${i}/${n}] ObjectBucketClaim/${name}: phase=${phase:-none} [${e}s/${timeout}s]"
        [[ "${phase}" == Bound ]] && return 0
        if [[ "${phase}" == (Failed|Error) ]]; then
            print -r -- "[ERROR] ObjectBucketClaim ${name} is ${phase}." >&2
            oc describe "${OBC_RES}" "${name}" -n "${ns}" 2>/dev/null | tail -n 15 >&2 || true
            return 1
        fi
        if (( e >= timeout )); then
            print -r -- "[ERROR] ObjectBucketClaim ${name} not Bound after ${timeout}s (is NooBaa Ready? storage class ${sc}?)." >&2
            return 1
        fi
        sleep "${interval}"
        e=$(( e + interval ))
    done
}

obc_bucket_name() {
    local REPLY
    _obc_cm "${1:-}" "${2:-}" BUCKET_NAME
    [[ -n "${REPLY}" ]] || return 1
    print -r -- "${REPLY}"
}

obc_endpoint() {
    local REPLY host port h
    _obc_cm "${1:-}" "${2:-}" BUCKET_HOST; host="${REPLY}"
    _obc_cm "${1:-}" "${2:-}" BUCKET_PORT; port="${REPLY}"
    [[ -n "${host}" ]] || return 1
    for h in "${OBC_INTERNAL_HOSTS[@]}"; do
        if [[ "${host}" == "${h}" ]]; then
            print -r -- "http://${host}:80"
            return 0
        fi
    done
    print -r -- "https://${host}:${port:-443}"
}

obc_region() {
    local REPLY
    _obc_cm "${1:-}" "${2:-}" BUCKET_REGION
    print -r -- "${REPLY:-us-east-1}"
}

obc_secret_name() {
    [[ -n "${2:-}" ]] || return 1
    print -r -- "$2"
}

obc_delete() {
    local ns="${1:-}" name="${2:-}" dry=false
    [[ -n "${ns}" && -n "${name}" ]] || { print -r -- "[ERROR] obc_delete: <namespace> <name> required." >&2; return 1; }
    [[ "${3:-}" == --dry-run ]] && dry=true
    if ${dry}; then
        print -r -- "  [DRY-RUN] oc delete ${OBC_RES} ${name} -n ${ns} (the bucket and every object in it are deleted)"
        return 0
    fi
    oc delete "${OBC_RES}" "${name}" -n "${ns}" --ignore-not-found --wait=true >/dev/null || return 1
    print -r -- "[INFO] ObjectBucketClaim ${name} deleted from ${ns}."
}
