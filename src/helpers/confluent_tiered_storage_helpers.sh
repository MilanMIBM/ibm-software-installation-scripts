#!/bin/zsh
# =============================================================================
# confluent_tiered_storage_helpers.sh - Confluent Tiered Storage add-on helpers
# -----------------------------------------------------------------------------
# Used by scripts/install_confluent_platform/1.1_confluent_install.sh (scripts
# mode broker env), confluent_operator_helpers.sh (operator mode checksum and
# live flag), the platform full installer (chain steps), the uninstall scripts
# and install_confluent_tiered_storage_addon/.
#
#     [[ -f "${_CP4D_REPO_ROOT}/src/helpers/confluent_tiered_storage_helpers.sh" ]] \
#         && source "${_CP4D_REPO_ROOT}/src/helpers/confluent_tiered_storage_helpers.sh"
#
# Sourcing defines functions only: no output, no cluster call (odf_object_bucket.sh
# next to it is sourced, guarded). Public functions keep the caller's REPLY. The
# rules and the broker property list live in confluent_tiered_storage.py.
# Contract: .claude/plans/confluent-addons-wave2/README.md section 2.
#
#   tier_configured                 status 0 when any CONFLUENT_TIER_* var is set (report *_DEPLOYED/*_PRESENT ignored)
#   tier_enabled                    status 0 when CONFLUENT_TIER_ENABLED is true
#   tier_flag <VAR> <default>       status 0 when the bool var (else the default) is true
#   tier_value <VAR> <default>      stdout: the trimmed value, the default when unset/empty
#   tier_secret_name                stdout: CONFLUENT_TIER_CREDENTIALS_SECRET (default)
#   tier_check_config               [ERROR]/[WARN] lines of the settings; status 1 on any error
#   tier_render_check [--secret-present B]  the platform rules; status 1 on any error
#   tier_overrides                  stdout: key=value lines (Kafka configOverrides.server)
#   tier_scripts_broker_env         stdout: scripts-mode broker env YAML lines (12-space "- name:")
#   tier_scripts_broker_mounts      stdout: volumeMounts item (12-space), leading newline
#   tier_scripts_broker_volumes     stdout: volumes item (8-space), leading newline
#   tier_secret_present <ns>        status 0 when the derived credentials Secret exists
#   tier_creds_checksum <ns>        stdout: sha256 of the Secret's data (never the data)
#   tier_ensure_credentials_secret <ns>   derived Secret from the OBC secret / the existing keys (DRY_RUN aware)
#   tier_uninstall_cleanup <ns>     deletes the derived Secret and the OBC (DRY_RUN aware; silent when unconfigured)
#   tier_python <args...>           the repo venv's python, isolated (-I)
#   TIER_PY                         path of confluent_tiered_storage.py
# =============================================================================

[[ -n "${_TIER_HELPERS_LOADED:-}" ]] && return 0
_TIER_HELPERS_LOADED=1

_TIER_HELPERS_DIR="${${(%):-%x}:A:h}"
TIER_PY="${_TIER_HELPERS_DIR}/confluent_tiered_storage.py"
TIER_CRED_KEY="s3-credentials.properties"
TIER_VOLUME_NAME="tier-s3-credentials"
TIER_ADDON_LABEL="confluent.ibm-scripts/addon=tiered-storage"
[[ -f "${_TIER_HELPERS_DIR}/odf_object_bucket.sh" ]] && source "${_TIER_HELPERS_DIR}/odf_object_bucket.sh"

# _tier_trim <value> - REPLY = the value without leading/trailing whitespace.
_tier_trim() {
    setopt localoptions extendedglob
    REPLY="${1##[[:space:]]##}"
    REPLY="${REPLY%%[[:space:]]##}"
}

tier_configured() {
    local -a names
    names=(${(M)${(k)parameters}:#CONFLUENT_TIER_*})
    # 1.4_tier_get_instance_details.sh's report names (*_DEPLOYED, *_PRESENT) are not settings.
    names=(${names:#*_DEPLOYED})
    names=(${names:#*_PRESENT})
    (( ${#names} ))
}

tier_flag() {   # <VAR> <default>
    local REPLY
    _tier_trim "${(P)1:-}"
    [[ -n "${REPLY}" ]] || REPLY="${2:-false}"
    [[ "${(L)REPLY}" == true ]]
}

tier_enabled() {
    tier_flag CONFLUENT_TIER_ENABLED false
}

tier_value() {   # <VAR> <default>
    local REPLY
    _tier_trim "${(P)1:-}"
    [[ -n "${REPLY}" ]] || REPLY="${2:-}"
    print -r -- "${REPLY}"
}

tier_secret_name() {
    tier_value CONFLUENT_TIER_CREDENTIALS_SECRET confluent-tier-s3-credentials
}

tier_python() {
    local venv="${_TIER_HELPERS_DIR:h:h}/.venv/bin/python"
    if [[ -x "${venv}" ]]; then
        "${venv}" -I "$@"
    else
        python3 -I "$@"
    fi
}

# _tier_with_inputs <confluent_tiered_storage.py args...> - runs the module in a subshell that exports only
# its allowed (non-secret) vars that are set; the S3 keys' presence goes as flags, never the keys.
_tier_with_inputs() {
    local REPLY names ak=false sk=false
    names="$(tier_python "${TIER_PY}" list-inputs)" || return 1
    _tier_trim "${CONFLUENT_TIER_S3_ACCESS_KEY:-}"; [[ -n "${REPLY}" ]] && ak=true
    _tier_trim "${CONFLUENT_TIER_S3_SECRET_KEY:-}"; [[ -n "${REPLY}" ]] && sk=true
    (
        local n
        unset CONFLUENT_TIER_S3_ACCESS_KEY CONFLUENT_TIER_S3_SECRET_KEY
        for n in ${(f)names}; do
            (( ${(P)+n} )) && export "${n}"
        done
        tier_python "${TIER_PY}" "$@" --access-key-present "${ak}" --secret-key-present "${sk}"
    )
}

tier_check_config() {
    _tier_with_inputs check --from-env
}

tier_render_check() {   # [--secret-present B]
    _tier_with_inputs render-check --from-env "$@"
}

tier_overrides() {
    tier_enabled || return 0
    _tier_with_inputs overrides --from-env
}

tier_scripts_broker_env() {
    tier_enabled || return 0
    _tier_with_inputs scripts-env --from-env
}

tier_scripts_broker_mounts() {
    tier_enabled || return 0
    print -r -- "
            - name: ${TIER_VOLUME_NAME}
              mountPath: /mnt/secrets/$(tier_secret_name)
              readOnly: true"
}

tier_scripts_broker_volumes() {
    tier_enabled || return 0
    print -r -- "
        - name: ${TIER_VOLUME_NAME}
          secret:
            secretName: $(tier_secret_name)
            defaultMode: 0400"
}

tier_secret_present() {   # <ns>
    [[ -n "${1:-}" ]] || return 1
    [[ -n "$(oc get secret "$(tier_secret_name)" -n "$1" -o name --ignore-not-found 2>/dev/null)" ]]
}

# The Secret's .data (base64 JSON) goes to a 0600 temp file and through sha256 - never to the terminal.
tier_creds_checksum() {   # <ns>
    local ns="${1:-}" tmp data rc=0
    [[ -n "${ns}" ]] || return 0
    data="$(oc get secret "$(tier_secret_name)" -n "${ns}" -o jsonpath='{.data}' 2>/dev/null || true)"
    [[ -n "${data}" ]] || return 0
    tmp="$(mktemp "${TMPDIR:-/tmp}/tier-sum.XXXXXX")" || return 0
    {
        ( umask 077; print -rn -- "${data}" > "${tmp}" ) || rc=1
        if (( rc == 0 )); then
            if command -v sha256sum >/dev/null 2>&1; then sha256sum "${tmp}" | awk '{print $1}'
            else shasum -a 256 "${tmp}" | awk '{print $1}'; fi
        fi
    } always {
        rm -f "${tmp}"
    }
    return 0
}

# tier_ensure_credentials_secret <ns> - the derived Secret CONFLUENT_TIER_CREDENTIALS_SECRET, key
# s3-credentials.properties = "accessKey=..\nsecretKey=..", from the OBC's Secret (source obc) or
# CONFLUENT_TIER_S3_ACCESS_KEY / _SECRET_KEY (source existing). The keys pass through a umask-077 temp
# file and oc's --from-file only (never argv, never the terminal); the apply is idempotent.
tier_ensure_credentials_secret() {
    local REPLY
    local ns="${1:-}" secret src obc ak="" sk="" tmp rc=0
    [[ -n "${ns}" ]] || { print -r -- "[ERROR] tier_ensure_credentials_secret: <namespace> required." >&2; return 1; }
    secret="$(tier_secret_name)"
    src="$(tier_value CONFLUENT_TIER_BUCKET_SOURCE obc)"; src="${(L)src}"
    obc="$(tier_value CONFLUENT_TIER_OBC_NAME confluent-tiered-storage)"
    if [[ "${DRY_RUN:-false}" == true ]]; then
        if [[ "${src}" == obc ]]; then
            print -r -- "  [DRY-RUN] secret/${secret} key ${TIER_CRED_KEY} from the keys of secret/${obc} (OBC) -n ${ns}"
        else
            print -r -- "  [DRY-RUN] secret/${secret} key ${TIER_CRED_KEY} from CONFLUENT_TIER_S3_ACCESS_KEY / _SECRET_KEY -n ${ns}"
        fi
        return 0
    fi
    if [[ "${src}" == obc ]]; then
        ak="$(oc get secret "${obc}" -n "${ns}" -o jsonpath='{.data.AWS_ACCESS_KEY_ID}' 2>/dev/null | base64 --decode 2>/dev/null || true)"
        sk="$(oc get secret "${obc}" -n "${ns}" -o jsonpath='{.data.AWS_SECRET_ACCESS_KEY}' 2>/dev/null | base64 --decode 2>/dev/null || true)"
        if [[ -z "${ak}" || -z "${sk}" ]]; then
            print -r -- "[ERROR] secret/${obc} in ${ns} has no AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY (is the ObjectBucketClaim Bound?)." >&2
            return 1
        fi
    else
        _tier_trim "${CONFLUENT_TIER_S3_ACCESS_KEY:-}"; ak="${REPLY}"
        _tier_trim "${CONFLUENT_TIER_S3_SECRET_KEY:-}"; sk="${REPLY}"
        if [[ -z "${ak}" || -z "${sk}" ]]; then
            print -r -- "[ERROR] CONFLUENT_TIER_BUCKET_SOURCE=existing needs CONFLUENT_TIER_S3_ACCESS_KEY and CONFLUENT_TIER_S3_SECRET_KEY in confluent_vars.sh." >&2
            return 1
        fi
    fi
    tmp="$(mktemp -d "${TMPDIR:-/tmp}/tier-cred.XXXXXX")" || return 1
    chmod 700 "${tmp}"
    {
        ( umask 077; print -r -- "accessKey=${ak}" > "${tmp}/${TIER_CRED_KEY}"
                     print -r -- "secretKey=${sk}" >> "${tmp}/${TIER_CRED_KEY}" ) || rc=1
        if (( rc == 0 )); then
            oc create secret generic "${secret}" -n "${ns}" --from-file="${TIER_CRED_KEY}=${tmp}/${TIER_CRED_KEY}" \
                    --dry-run=client -o yaml \
                | oc label --local -f - app.kubernetes.io/part-of=confluent "${TIER_ADDON_LABEL}" -o yaml \
                | oc apply -f - >/dev/null || rc=1
        fi
    } always {
        rm -rf "${tmp}"
    }
    ak="" sk=""
    if (( rc == 0 )); then
        print -r -- "[INFO] Credentials secret ${secret} (key ${TIER_CRED_KEY}) applied in ${ns}."
    else
        print -r -- "[ERROR] Could not apply the credentials secret ${secret} in ${ns}." >&2
    fi
    return "${rc}"
}

# tier_uninstall_cleanup <ns> - the derived credentials Secret and (source obc) the ObjectBucketClaim, whose
# deletion also deletes the bucket and its objects. DRY_RUN=true reports only. Nothing (and no output) when the
# add-on is not configured.
tier_uninstall_cleanup() {
    local ns="${1:-}" secret src obc
    [[ -n "${ns}" ]] || return 0
    tier_configured || return 0
    secret="$(tier_secret_name)"
    src="$(tier_value CONFLUENT_TIER_BUCKET_SOURCE obc)"
    obc="$(tier_value CONFLUENT_TIER_OBC_NAME confluent-tiered-storage)"
    if [[ "${DRY_RUN:-false}" == true ]]; then
        print -r -- "  [DRY-RUN] oc delete secret ${secret} -n ${ns} (tiered storage credentials)"
        [[ "${(L)src}" == obc ]] && print -r -- "  [DRY-RUN] oc delete objectbucketclaims.objectbucket.io ${obc} -n ${ns} (bucket + tiered data)"
        return 0
    fi
    oc delete secret "${secret}" -n "${ns}" --ignore-not-found >/dev/null 2>&1 || true
    print -r -- "[INFO] Tiered storage credentials secret ${secret} removed."
    if [[ "${(L)src}" == obc ]]; then
        oc delete objectbucketclaims.objectbucket.io "${obc}" -n "${ns}" --ignore-not-found --wait=true >/dev/null 2>&1 || true
        print -r -- "[INFO] Tiered storage ObjectBucketClaim ${obc} removed (bucket and tiered data deleted)."
    fi
    return 0
}
