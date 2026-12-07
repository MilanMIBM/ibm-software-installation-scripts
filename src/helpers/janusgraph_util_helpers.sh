#!/bin/zsh
# =============================================================================
# janusgraph_util_helpers.sh - small helpers shared by the x_ utilities in
# scripts/install_janusgraph/x_clean_or_debug_janusgraph/ (ju_*). Source after
# janusgraph_helpers.sh. The install steps own janusgraph_helpers.sh; anything
# only the utilities need lives here.
# =============================================================================
[[ -n "${_JU_HELPERS_LOADED:-}" ]] && return 0
_JU_HELPERS_LOADED=1

# ju_confirm_typed <what> <expected> [yes]: the user types <expected>; a true "yes" skips the question.
ju_confirm_typed() {
    local what="$1" expected="$2" yes="${3:-false}" reply=""
    [[ "${yes}" == true ]] && return 0
    printf '%s\nType "%s" to continue: ' "${what}" "${expected}" >&2
    read -r reply || true
    [[ "${reply}" == "${expected}" ]] || jg_die "Not confirmed - nothing changed."
}

# ju_run <description>: runs the command when DRY is not true, otherwise only prints it.
ju_run() {
    local desc="$1"; shift
    if [[ "${DRY:-false}" == true ]]; then jg_info "[dry-run] ${desc}"; return 0; fi
    "$@"
}

# ju_line_hash <prefix> <value>: sha256 of the line "prefix+value" with its newline (what the pod computes with grep + sha256sum).
ju_line_hash() { print -r -- "$1$2" | shasum -a 256 | awk '{print $1}'; }

# ju_wait_pods_ready <timeout-s>: rollout status with progress every 10 s.
ju_wait_rollout() {
    local timeout="${1:-600}" t=0 ready desired
    while (( t < timeout )); do
        read -r desired ready <<<"$(oc get deployment "${JANUSGRAPH_NAME}" -n "${JANUSGRAPH_NAMESPACE}" \
            -o jsonpath='{.spec.replicas} {.status.updatedReplicas}/{.status.readyReplicas}/{.status.replicas}' 2>/dev/null || true)"
        local u="${ready%%/*}" rest="${ready#*/}"; local r="${rest%%/*}" tot="${rest#*/}"
        if [[ "${u:-0}" == "${desired:-0}" && "${r:-0}" == "${desired:-0}" && "${tot:-0}" == "${desired:-0}" ]]; then
            jg_info "Rollout done: ${r:-0}/${desired:-0} ready (100%)"; return 0
        fi
        jg_info "Rollout: ${r:-0}/${desired:-0} ready, ${u:-0} updated ($(( ${desired:-0} > 0 ? 100 * ${r:-0} / ${desired:-0} : 0 ))%)"
        sleep 10; t=$(( t + 10 ))
    done
    jg_die "Rollout of ${JANUSGRAPH_NAME} not finished after ${timeout}s: oc get pods -n ${JANUSGRAPH_NAMESPACE}"
}

# ju_secret_apply <ns> <name> <key=file>...: create/replace a labelled Secret from files.
ju_secret_apply() {
    local ns="$1" name="$2"; shift 2
    local -a args=()
    local kv
    for kv in "$@"; do args+=(--from-file="${kv}"); done
    oc create secret generic "${name}" -n "${ns}" "${args[@]}" --dry-run=client -o yaml \
        | oc label --local -f - -o yaml \
            app.kubernetes.io/managed-by=janusgraph-scripts "app.kubernetes.io/instance=${JANUSGRAPH_NAME}" app.kubernetes.io/part-of=janusgraph \
        | oc apply -f - >/dev/null
}

# ju_pod_hash_matches <pod> <file> <prefix> <wanted-sha>: does the pod's mounted file line match?
ju_pod_hash_matches() {
    local got
    got="$(oc exec -n "${JANUSGRAPH_NAMESPACE}" "$1" -- sh -c 'grep "^$1" "$2" | sha256sum' _ "$3" "$2" 2>/dev/null | awk '{print $1}')"
    [[ -n "${got}" && "${got}" == "$4" ]]
}
