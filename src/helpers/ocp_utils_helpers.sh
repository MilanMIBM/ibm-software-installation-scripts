#!/bin/zsh
# =============================================================================
# ocp_utils_helpers.sh - shared functions for src/utilities/redhat_openshift_utils
# -----------------------------------------------------------------------------
# How scripts use it (after the env_bootstrap line):
#
#     source "${_CP4D_REPO_ROOT}/src/helpers/ocp_utils_helpers.sh"
#
# Sections:
#   - login: --server/--token/--username/--password flags, else OC_LOGIN
#   - pull secrets: source secret checks and a namespace-independent copy
#   - htpasswd identity providers (set_htpasswd_users.sh and
#     set_service_id_user_proxies.sh both write one), working on the caller's
#     globals:
#       in      IDP_NAME, SECRET_NAME, PRUNE
#       state   OAUTH_JSON, IDP_EXISTS, IDP_MAPPING, CURRENT_LINES (user ->
#               htpasswd line in the cluster), SAVED_PASSWORDS (user -> plain
#               password from the credentials file)
#       result  NEW_LINES, ISSUED, REMOVED
#   - time-limited access (src/utilities/time_limited_access_utils): guards that
#     stop a re-run from undoing an expiry, the local credentials-file sync and
#     the expiry flags the user scripts share. They call the engine tla.py only
#     when the records namespace exists on the cluster, so without it every
#     script behaves as before.
#
# Notes:
#   - Must be SOURCED, not executed. Guarded via _OCU_HELPERS_LOADED.
#   - Both htpasswd scripts may share one secret, and each keeps any account it
#     has no saved password for, so they never remove each other's users.
# =============================================================================

[[ -n "${_OCU_HELPERS_LOADED:-}" ]] && return 0
_OCU_HELPERS_LOADED=1

# =============================================================================
# Login
# =============================================================================
# Credentials on the command line (LOGIN_TOKEN or LOGIN_USERNAME, with
# LOGIN_SERVER / LOGIN_PASSWORD) win. Otherwise OC_LOGIN from cpd_vars.sh, which
# skips the login when oc is already logged in to OCP_URL. Without either, the
# current oc session is used as is. Prints the target cluster.
ocu_login() {
    if [[ -n "${LOGIN_TOKEN:-}" && -n "${LOGIN_USERNAME:-}" ]]; then
        echo "[ERROR] Pass either --token or --username, not both." >&2
        exit 1
    elif [[ -z "${LOGIN_TOKEN:-}${LOGIN_USERNAME:-}" && -n "${LOGIN_SERVER:-}${LOGIN_PASSWORD:-}" ]]; then
        echo "[ERROR] --server and --password need --token or --username." >&2
        exit 1
    fi
    if [[ -n "${LOGIN_TOKEN:-}${LOGIN_USERNAME:-}" ]]; then
        local -a login=(oc login)
        local server="${LOGIN_SERVER:-${OCP_URL:-}}"
        [[ -n "${server}" ]] && login+=(--server="${server}")
        if [[ -n "${LOGIN_TOKEN:-}" ]]; then
            login+=(--token="${LOGIN_TOKEN}")
        else
            login+=(--username="${LOGIN_USERNAME}")
            # Without --password, oc asks for it.
            [[ -n "${LOGIN_PASSWORD:-}" ]] && login+=(--password="${LOGIN_PASSWORD}")
        fi
        "${login[@]}"
    elif [[ -n "${OC_LOGIN:-}" ]]; then
        eval "${OC_LOGIN}"
    elif ! oc whoami &>/dev/null; then
        echo "[ERROR] Not logged in. Set OC_LOGIN in cpd_vars.sh, or pass --token or --username." >&2
        exit 1
    fi
    echo "[INFO] Target cluster: $(oc whoami --show-server 2>/dev/null || echo unknown)"
}

ocu_require_cluster_admin() {
    if [[ "$(oc auth can-i '*' '*' --all-namespaces 2>/dev/null)" != "yes" ]]; then
        echo "[ERROR] The current user is not a cluster-admin." >&2
        exit 1
    fi
}

# ROKS (Red Hat OpenShift on IBM Cloud) manages its own OAuth config and may
# undo or reject extra identity providers. TechZone's VMware clusters are fine.
ocu_warn_roks_oauth() {
    if [[ "$(oc get infrastructure cluster -o jsonpath='{.status.platformStatus.type}' 2>/dev/null || true)" == "IBMCloud" ]]; then
        echo "[WARN] Platform is IBMCloud (ROKS). Extra identity providers may not stick here."
    fi
}

# =============================================================================
# Pull secrets
# =============================================================================
# Linking a non-pull secret with --for=pull is accepted by oc but the kubelet
# never uses it, so the failure would only show up as ImagePullBackOff much
# later. Say so now.
ocu_warn_non_pull_secret() {   # <secret> <namespace>
    local type
    type="$(oc get secret "$1" -n "$2" -o jsonpath='{.type}' 2>/dev/null || echo '')"
    if [[ "${type}" != "kubernetes.io/dockerconfigjson" && "${type}" != "kubernetes.io/dockercfg" ]]; then
        echo "[WARN] Secret '$1' has type '${type:-<none>}', not a docker"
        echo "[WARN] config secret. Linking it for pull will not make image pulls work."
    fi
}

# The secret as JSON without its namespace and server-set metadata, ready to
# `oc apply -n <other namespace>`.
ocu_secret_copy_json() {   # <secret> <namespace>
    oc get secret "$1" -n "$2" -o json \
        | jq 'del(.metadata.namespace, .metadata.resourceVersion, .metadata.uid, .metadata.creationTimestamp, .metadata.annotations, .metadata.ownerReferences)'
}

# =============================================================================
# htpasswd identity providers
# =============================================================================
# Reads the OAuth CR into OAUTH_JSON and the provider named IDP_NAME. An existing
# provider is used as it is: IDP_EXISTS=true, its mappingMethod in IDP_MAPPING
# and the secret it points at in SECRET_NAME, so a provider managed elsewhere
# keeps its settings and its users are merged rather than replaced.
htpw_read_idp() {   # <mappingMethod for a new provider>
    local idp secret
    OAUTH_JSON="$(oc get oauth cluster -o json)"
    IDP_EXISTS=false
    IDP_MAPPING="$1"
    idp="$(jq -c --arg n "${IDP_NAME}" \
        '.spec.identityProviders // [] | map(select(.name == $n)) | first // empty' <<< "${OAUTH_JSON}")"
    [[ -n "${idp}" ]] || return 0
    IDP_EXISTS=true
    if [[ "$(jq -r '.type' <<< "${idp}")" != HTPasswd ]]; then
        echo "[ERROR] Identity provider '${IDP_NAME}' exists but is not of type HTPasswd." >&2
        exit 1
    fi
    IDP_MAPPING="$(jq -r '.mappingMethod // "claim"' <<< "${idp}")"
    secret="$(jq -r '.htpasswd.fileData.name' <<< "${idp}")"
    if [[ "${secret}" != "${SECRET_NAME}" ]]; then
        echo "[INFO] '${IDP_NAME}' already uses secret '${secret}', updating that one."
        SECRET_NAME="${secret}"
    fi
}

# CURRENT_LINES: user -> htpasswd line, as stored in the cluster today.
htpw_read_lines() {
    typeset -gA CURRENT_LINES
    CURRENT_LINES=()
    oc get secret "${SECRET_NAME}" -n openshift-config &>/dev/null || return 0
    local line
    for line in ${(f)"$(oc get secret "${SECRET_NAME}" -n openshift-config \
                           -o jsonpath='{.data.htpasswd}' | base64 -d)"}; do
        [[ -z "${line}" ]] && continue
        CURRENT_LINES[${line%%:*}]="${line}"
    done
}

# Alphanumeric password of <length> characters (default HTPW_PASSWORD_LENGTH,
# else 16). Draws more random bytes until there are enough after filtering.
htpw_new_password() {   # [length]
    local n="${1:-${HTPW_PASSWORD_LENGTH:-16}}" pw=""
    while (( ${#pw} < n )); do
        pw+="$(openssl rand -base64 48 | tr -dc 'A-Za-z0-9')"
    done
    print -r -- "${pw[1,n]}"
}

# A new password for <user>: bcrypt line in NEW_LINES, plain text in
# SAVED_PASSWORDS, name added to ISSUED. bcrypt cost: HTPW_BCRYPT_COST, else 10.
htpw_issue() {   # <user>
    local pw
    pw="$(htpw_new_password)"
    NEW_LINES[$1]="$(htpasswd -nbB -C "${HTPW_BCRYPT_COST:-10}" "$1" "${pw}" | head -n 1)"
    SAVED_PASSWORDS[$1]="${pw}"
    ISSUED+=("$1")
}

# Accounts in the secret that are not among this run's users (the array named
# <users var>). Those without a saved password weren't made by this script and
# may belong to another one sharing the secret, so they are always kept. The
# others are removed with PRUNE=true (into REMOVED, saved password and any
# SAVED_EXTRAS dropped), else kept with a warning.
# Users that tla_guard_users took out of the run because a time limit
# deactivated them are never pruned and keep their saved password, so a
# reactivation finds it. Those in TLA_DEACTIVATED_USERS keep their line. Those
# in TLA_LOCKED_USERS (login locked) stay out of the secret: the engine takes
# the line out and holds it when it locks the login. A locked user whose line
# is still here was never held (the lock is still pending, or the engine saw a
# different secret), so the line is kept with a [WARN]: dropping it would lose
# the password hash, and reactivate could not give the login back.
htpw_keep_others() {   # <users var> <how the warning names that list>
    local u others=0 held=0
    local -a run_users=("${(@P)1}")
    local -a locked=(${=TLA_LOCKED_USERS:-}) deactivated=(${=TLA_DEACTIVATED_USERS:-})
    for u in "${(@k)CURRENT_LINES}"; do
        (( ${run_users[(Ie)${u}]} )) && continue
        if (( ${locked[(Ie)${u}]} )); then
            NEW_LINES[${u}]="${CURRENT_LINES[${u}]}"
            echo "[WARN] '${u}' is deactivated with a locked login, but its time limit has not taken the login out of"
            echo "       ${SECRET_NAME} yet; the line is kept. Check it with:"
            echo "       src/utilities/time_limited_access_utils/manage_time_limited_access.sh show ${u}"
            continue
        elif (( ${deactivated[(Ie)${u}]} )); then
            NEW_LINES[${u}]="${CURRENT_LINES[${u}]}"
            continue
        fi
        if [[ -z "${SAVED_PASSWORDS[${u}]+x}" ]]; then
            NEW_LINES[${u}]="${CURRENT_LINES[${u}]}"
            (( ++others ))
        elif [[ "${PRUNE}" == true ]]; then
            REMOVED+=("${u}")
            unset "SAVED_PASSWORDS[${u}]"
            (( ${+SAVED_EXTRAS} )) && unset "SAVED_EXTRAS[${u}]"
        else
            echo "[WARN] '${u}' is in the cluster but not $2; kept. Use --prune to remove."
            NEW_LINES[${u}]="${CURRENT_LINES[${u}]}"
        fi
    done
    for u in "${locked[@]}"; do
        [[ -n "${CURRENT_LINES[${u}]+x}" ]] || (( ++held ))
    done
    (( others > 0 )) && echo "[INFO] ${others} other account(s) in the secret, not made by this script, left as is."
    (( held > 0 )) && echo "[INFO] ${held} account(s) with a login locked by a time limit stay out of the secret; saved passwords kept."
    return 0
}

# Writes <htpasswd file> into openshift-config/SECRET_NAME.
# With time-limit records on the cluster (tla_present), the watcher may take a
# line out of the secret (a locked login) or delete a user while this run is
# between htpw_read_lines and here, and writing the whole file back would undo
# that. So the secret is read again and merged (_htpw_merge_fresh), then
# written with its resourceVersion (oc replace), which fails when it changed in
# between; that is retried with a fresh read. NEW_LINES and <file> get the
# merged lines. Without the records, or for a secret that doesn't exist yet,
# it is applied as before.
htpw_apply_secret() {   # <htpasswd file>
    if tla_present; then
        _htpw_apply_checked "$1"
    else
        oc create secret generic "${SECRET_NAME}" -n openshift-config \
            --from-file=htpasswd="$1" --dry-run=client -o yaml | oc apply -f - >/dev/null
    fi
    echo "[INFO] Secret openshift-config/${SECRET_NAME} holds ${#NEW_LINES} user(s)."
}

# Three-way merge into NEW_LINES: base = what this run read (the assoc named
# <base var>), theirs = FRESH_LINES (the secret now), ours = NEW_LINES.
#   - A line that left the secret since it was read is not put back (the
#     watcher locked or deleted that user, or another run removed it). [WARN]
#   - A line that came into the secret since (another run, or a reactivate that
#     gave a locked login back) is kept, unless this run wrote its own line.
#   - A line changed since, that this run kept as it was, takes the new value.
# Everything else is this run's own change (new, reset or pruned) and wins.
_htpw_merge_fresh() {   # <base var>
    local u
    local -A base=("${(@kvP)1}")
    for u in "${(@k)base}"; do
        [[ -z "${FRESH_LINES[${u}]+x}" ]] || continue
        [[ -n "${NEW_LINES[${u}]+x}" ]] || continue
        unset "NEW_LINES[${u}]"
        echo "[WARN] '${u}' left ${SECRET_NAME} while this run was working (its time limit locked its login or deleted"
        echo "       it, or another run removed it), so it is not put back."
        if (( ${+ISSUED} )) && (( ${ISSUED[(Ie)${u}]} )); then
            echo "       The new password this run made for '${u}' was not applied; its saved password may not match."
        fi
    done
    for u in "${(@k)FRESH_LINES}"; do
        if [[ -z "${base[${u}]+x}" ]]; then
            [[ -n "${NEW_LINES[${u}]+x}" ]] || NEW_LINES[${u}]="${FRESH_LINES[${u}]}"
        elif [[ "${FRESH_LINES[${u}]}" != "${base[${u}]}" && "${NEW_LINES[${u}]:-}" == "${base[${u}]}" ]]; then
            NEW_LINES[${u}]="${FRESH_LINES[${u}]}"
        fi
    done
}

_htpw_apply_checked() {   # <htpasswd file>
    local attempt live err rv u line
    local -A base=("${(@kv)CURRENT_LINES}")
    typeset -gA FRESH_LINES
    for attempt in 1 2 3 4 5; do
        if ! live="$(oc get secret "${SECRET_NAME}" -n openshift-config -o json 2>/dev/null)"; then
            err="$(oc get secret "${SECRET_NAME}" -n openshift-config -o name 2>&1 >/dev/null || true)"
            if [[ "${err}" == *NotFound* ]] && (( ${#base} == 0 )); then
                # Nothing to take lines out of yet: created as before.
                oc create secret generic "${SECRET_NAME}" -n openshift-config \
                    --from-file=htpasswd="$1" --dry-run=client -o yaml | oc apply -f - >/dev/null
                return 0
            fi
            echo "[ERROR] Could not read secret openshift-config/${SECRET_NAME} again before writing it: ${${err%%$'\n'*}:-no message}" >&2
            exit 1
        fi
        if ! jq -e '.kind == "Secret"' <<< "${live}" >/dev/null 2>&1; then
            echo "[ERROR] Reading secret openshift-config/${SECRET_NAME} again gave no Secret; nothing written." >&2
            exit 1
        fi
        rv="$(jq -r '.metadata.resourceVersion // empty' <<< "${live}")"
        FRESH_LINES=()
        for line in ${(f)"$(jq -r '.data.htpasswd // empty' <<< "${live}" | base64 -d)"}; do
            [[ -n "${line}" ]] && FRESH_LINES[${line%%:*}]="${line}"
        done
        _htpw_merge_fresh base
        base=("${(@kv)FRESH_LINES}")
        : > "$1"
        for u in "${(@ko)NEW_LINES}"; do
            print -r -- "${NEW_LINES[${u}]}" >> "$1"
        done
        if err="$(jq --arg d "$(base64 < "$1" | tr -d '\n')" --arg rv "${rv}" \
                    '.data.htpasswd = $d | .metadata.resourceVersion = $rv | del(.metadata.managedFields)' \
                    <<< "${live}" | oc replace -f - 2>&1 >/dev/null)"; then
            return 0
        fi
        if [[ "${err}" != *Conflict* && "${err}" != *"has been modified"* ]]; then
            echo "[ERROR] Writing secret openshift-config/${SECRET_NAME} failed: ${err%%$'\n'*}" >&2
            exit 1
        fi
        echo "[INFO] Secret openshift-config/${SECRET_NAME} changed while it was written; reading it again (${attempt}/5)."
    done
    echo "[ERROR] Secret openshift-config/${SECRET_NAME} kept changing; nothing written. Run the script again." >&2
    exit 1
}

# Appends the IDP_NAME provider (mappingMethod IDP_MAPPING) unless it exists.
# A JSON patch adds it, so the existing providers are never re-sent or touched.
htpw_add_idp() {
    if [[ "${IDP_EXISTS}" == true ]]; then
        echo "[INFO] Identity provider '${IDP_NAME}' already exists, left as is."
        return 0
    fi
    if [[ -n "$(jq -r '.metadata.annotations["argocd.argoproj.io/tracking-id"] // empty' <<< "${OAUTH_JSON}")" ]]; then
        echo "[WARN] ArgoCD manages the OAuth config and may remove '${IDP_NAME}' again. If it does, enable an"
        echo "       HTPasswd provider where ArgoCD's config comes from and use its name here."
    fi
    local new_idp
    new_idp="$(jq -cn --arg n "${IDP_NAME}" --arg m "${IDP_MAPPING}" --arg s "${SECRET_NAME}" \
        '{name: $n, mappingMethod: $m, type: "HTPasswd", htpasswd: {fileData: {name: $s}}}')"
    if [[ "$(jq -r '.spec.identityProviders | type' <<< "${OAUTH_JSON}")" == array ]]; then
        oc patch oauth cluster --type=json \
            -p "[{\"op\":\"add\",\"path\":\"/spec/identityProviders/-\",\"value\":${new_idp}}]" >/dev/null
        echo "[INFO] Added identity provider '${IDP_NAME}'. Existing providers kept:"
        jq -r '.spec.identityProviders[].name | "         - " + .' <<< "${OAUTH_JSON}"
    else
        oc patch oauth cluster --type=merge -p "{\"spec\":{\"identityProviders\":[${new_idp}]}}" >/dev/null
        echo "[INFO] No identity providers yet, created the list with '${IDP_NAME}'."
    fi
}

# Deletes the REMOVED users' identities in IDP_NAME, and the user itself when
# that was their only login (an IBMid user stays). The User's .identities list
# can still name the identity just deleted, so that entry doesn't count: the
# User goes when it lists no OTHER identity.
htpw_remove_users() {
    local u id ids
    local -a others
    for u in "${REMOVED[@]}"; do
        oc delete identity "${IDP_NAME}:${u}" --ignore-not-found
        ids="$(oc get user "${u}" -o jsonpath='{.identities[*]}' 2>/dev/null || true)"
        others=()
        for id in ${=ids}; do
            [[ "${id}" == "${IDP_NAME}:${u}" ]] || others+=("${id}")
        done
        if (( ${#others} == 0 )); then
            oc delete user "${u}" --ignore-not-found
        fi
        echo "[INFO] Removed '${u}'."
    done
}

# Waits for the authentication operator to roll the OAuth change out to the
# login pods. Timeout in seconds: HTPW_ROLLOUT_TIMEOUT, else 300.
htpw_wait_auth_rollout() {
    local i timeout="${HTPW_ROLLOUT_TIMEOUT:-300}"
    echo "[INFO] Waiting for the authentication operator to roll out (up to ~$(( (timeout + 59) / 60 )) min)..."
    for i in {1..15}; do
        [[ "$(oc get co authentication -o jsonpath='{.status.conditions[?(@.type=="Progressing")].status}')" == True ]] && break
        sleep 2
    done
    oc wait co/authentication --for=condition=Progressing=False --timeout="${timeout}s" >/dev/null \
        || echo "[WARN] Still rolling out. Check with: oc get co authentication"
}

# =============================================================================
# Time-limited access (src/utilities/time_limited_access_utils)
# =============================================================================
# Each time-limited user or group has a record in namespace TLA_NAMESPACE
# (default time-limited-access), read and written by the engine tla.py. TLA_PY
# overrides the engine's path (the hook tests point it at a fake). Without that
# namespace no record exists, so nothing here calls the engine and the scripts
# behave as they did before time limits.
#
# Record states as the guards see them (tla.py guard): active, deactivated,
# deactivated_locked (deactivated with --lock-login), deleted, none (no
# record). When the namespace exists but the records can't be read (the
# engine fails, python3 is missing, or it answers 'unknown'), the guards stop
# the script: going on would treat every account as unlimited and could give
# back access a time limit took away.

# Where tla.py keeps its local copy of the records (one JSON file per record).
tla_mirror_dir() {
    print -r -- "${TLA_LOCAL_MIRROR_DIR:-${CONFIGS_ROOT:-${_CP4D_REPO_ROOT}/configs}/openshift_config/time_limited_access}"
}

# The engine's path, and the directory with its modules.
tla_engine_py() {
    print -r -- "${TLA_PY:-${_CP4D_REPO_ROOT}/src/utilities/time_limited_access_utils/engine/tla.py}"
}

# Settings the engine reads from its environment only. A config (cpd_vars.sh,
# .env) may set them without export; the shell then sees one value (e.g.
# tla_present checks TLA_NAMESPACE) and the engine another (its default), so
# _tla_env exports the ones that are set, as manage_time_limited_access.sh does.
TLA_ENGINE_ENV=(TLA_NAMESPACE TLA_MAX_DURATION TLA_TZ TLA_SWEEP_INTERVAL TLA_TOMBSTONE_DAYS TLA_NOW TLA_OC
                TLA_SWH_URL TLA_SWH_NAMESPACE CPD_URL CPD_USERNAME CPD_PASSWORD OCP_USERNAME
                PROJECT_CPD_INST_OPERANDS HTPASSWD_SECRET_NAME
                PROJECT_CONCERT_HUB CONCERT_ADMIN_USERNAME TLA_CONCERT_NAMESPACE TLA_CONCERT_REALM
                TLA_CONCERT_ADMIN_REALM TLA_CONCERT_KC_URL TLA_CONCERT_KC_ADMIN_USERNAME
                TLA_CONCERT_KC_ADMIN_PASSWORD TLA_CONCERT_VERIFY_TLS TLA_CONCERT_PROTECTED)

# Runs <command...> in a subshell with TLA_ENGINE_ENV exported and the local
# copy in TLA_LOCAL_MIRROR_DIR (tla_mirror_dir). Values go through the
# environment, never the command line, so passwords don't show up in ps.
_tla_env() {   # <command...>
    (
        local v
        for v in "${TLA_ENGINE_ENV[@]}"; do
            if [[ -n "${(P)v:-}" ]]; then export "${v}"; fi
        done
        export TLA_LOCAL_MIRROR_DIR="$(tla_mirror_dir)"
        "$@"
    )
}

# Runs tla.py with these arguments, with its local copy in tla_mirror_dir.
# Recording an end date ('set' without --no-expiry) first makes sure the watcher
# that acts on it is installed (tla_ensure_watcher).
tla_cli() {   # <tla.py arguments...>
    if [[ "${1:-}" == set ]] && ! (( ${@[(Ie)--no-expiry]} || ${@[(Ie)--dry-run]} )); then
        tla_ensure_watcher
    fi
    _tla_env python3 -I "$(tla_engine_py)" "$@"
}

# End dates only take effect when the watcher (CronJob tla-sweeper in
# TLA_NAMESPACE) runs, so a run that records one installs it when it's missing,
# once per run, with the default schedule (install_watcher.zsh, the same as
# 'manage_time_limited_access.sh install-watcher'). One that exists is left as
# it is, suspended or not (the engine warns about a suspended one); re-running
# install-watcher updates it. TLA_AUTO_WATCHER=false turns this off, leaving
# only the engine's warning. Never stops the caller: a failed install is a
# [WARN] with the command to run.
tla_ensure_watcher() {
    [[ -z "${_TLA_WATCHER_ENSURED:-}" ]] || return 0
    _TLA_WATCHER_ENSURED=1
    [[ "${TLA_AUTO_WATCHER:-true}" == true ]] || return 0
    local ns="${TLA_NAMESPACE:-time-limited-access}" found
    if ! found="$(oc get cronjob tla-sweeper -n "${ns}" --ignore-not-found -o name 2>&1)"; then
        echo "[WARN] Could not check for the time-limit watcher (CronJob ${ns}/tla-sweeper): ${found%%$'\n'*}" >&2
        return 0
    fi
    [[ -z "${found}" ]] || return 0
    echo "[INFO] No time-limit watcher on this cluster; installing it so end dates are acted on (TLA_AUTO_WATCHER=false skips this)." >&2
    if ! ( _tla_env zsh -c 'set -euo pipefail; source "$1"; tla_watcher_install' tla-ensure-watcher \
            "${TLA_WATCHER_INSTALLER:-${_CP4D_REPO_ROOT}/src/utilities/time_limited_access_utils/engine/install_watcher.zsh}" ) >&2; then
        echo "[WARN] Installing the watcher failed, so nothing acts on end dates yet. Install it with:" >&2
        echo "       src/utilities/time_limited_access_utils/manage_time_limited_access.sh install-watcher" >&2
    fi
    return 0
}

# Says the records can't be read. Stops the script (exit 1) unless --soft is
# given, in which case it returns 1.
_tla_unreadable() {   # [--soft] <what failed>
    local soft=false
    if [[ "${1:-}" == --soft ]]; then soft=true; shift; fi
    echo "[ERROR] Could not read the time-limited access records: $1" >&2
    echo "        Without them this run can't tell which accounts a time limit took away." >&2
    echo "        Check with src/utilities/time_limited_access_utils/list_access_expiry.sh (needs python3 3.9+)." >&2
    [[ "${soft}" == true ]] && return 1
    echo "        Stopped, so nothing a time limit took away is given back." >&2
    exit 1
}

# Whether the records namespace exists: 0 yes, 1 no (NotFound), 2 when the
# check itself failed (the reason in _TLA_PRESENT_ERR; not cached, so the next
# call tries again). One cheap 'oc get' per run.
tla_present() {
    if [[ -z "${_TLA_PRESENT:-}" ]]; then
        local err
        if err="$(oc get namespace "${TLA_NAMESPACE:-time-limited-access}" 2>&1 >/dev/null)"; then
            _TLA_PRESENT=yes
        elif [[ "${err}" == *NotFound* ]]; then
            _TLA_PRESENT=no
        else
            _TLA_PRESENT_ERR="checking namespace ${TLA_NAMESPACE:-time-limited-access} failed: ${${err%%$'\n'*}:-no message}"
            return 2
        fi
    fi
    [[ "${_TLA_PRESENT}" == yes ]]
}

# TLA_STATES: name -> record state (see above) for the given names. Empty when
# the namespace doesn't exist. When the records can't be read, or the engine
# has no clear state for a name, it stops the script; with --soft it says so
# and returns 1 instead.
tla_states() {   # [--soft] <user|group> <names...>
    typeset -gA TLA_STATES
    TLA_STATES=()
    local -a soft=() bad=()
    local kind out line n rc=0
    if [[ "${1:-}" == --soft ]]; then soft=(--soft); shift; fi
    kind="$1"
    shift
    (( $# > 0 )) || return 0
    tla_present || rc=$?
    (( rc != 1 )) || return 0
    if (( rc != 0 )); then
        _tla_unreadable "${soft[@]}" "${_TLA_PRESENT_ERR}" || return 1
    fi
    if ! out="$(tla_cli guard --kind "${kind}" --names "${(j:,:)@}")"; then
        _tla_unreadable "${soft[@]}" "the engine (tla.py guard) failed for ${kind}s ${(j:, :)@}" || return 1
    fi
    for line in ${(f)out}; do
        [[ "${line}" == *' '* ]] && TLA_STATES[${line%% *}]="${line#* }"
    done
    for n in "$@"; do
        case "${TLA_STATES[${n}]:-}" in
            active|deactivated|deactivated_locked|deleted|none) ;;
            *) bad+=("${n}") ;;
        esac
    done
    if (( ${#bad} > 0 )); then
        TLA_STATES=()
        _tla_unreadable "${soft[@]}" "no clear state for ${kind}s ${(j:, :)bad} (the engine answered 'unknown' or nothing)" \
            || return 1
    fi
    return 0
}

# Takes from the array named <array var> every name whose time limit has
# deactivated or deleted it, with a [WARN] each, so a re-run never gives their
# access back or creates them again. For users it also exports
# TLA_LOCKED_USERS (deactivated with a locked login) and TLA_DEACTIVATED_USERS
# (the other deactivated ones), space-separated, for htpw_keep_others. Stops
# the script when the records can't be read (see tla_states).
# A user with no record whose local copy shows the time limit deleted them
# (tla_mirror_deleted: the watcher removed the old record) counts as deleted
# too, the same way tla_sync_local sees them, so the name isn't created again
# while the next sync would move its new password out of the credentials file.
tla_guard_users() {   # <array var> [user|group, default user]
    local var="$1" kind="${2:-user}" n state found line
    local -a kept=() locked=() deactivated=() unrecorded=()
    local -A mirror_gone=()
    tla_states "${kind}" "${(@P)var}"
    if (( ${#TLA_STATES} > 0 )); then
        if [[ "${kind}" == user ]]; then
            for n in "${(@P)var}"; do
                [[ "${TLA_STATES[${n}]}" != none ]] || unrecorded+=("${n}")
            done
            if (( ${#unrecorded} > 0 )); then
                if ! found="$(tla_mirror_deleted "${unrecorded[@]}")"; then
                    echo "[WARN] Could not read the local copy of the records in $(tla_mirror_dir)."
                    found=""
                fi
                for line in ${(f)found}; do
                    mirror_gone[${line%%$'\t'*}]="${line#*$'\t'}"
                done
            fi
        fi
        for n in "${(@P)var}"; do
            state="${TLA_STATES[${n}]}"
            if [[ "${state}" == none && -n "${mirror_gone[${n}]+x}" ]]; then
                echo "[WARN] user '${n}' has no record on the cluster any more, but the local copy shows its time limit"
                echo "       deleted it; skipped. To use the name again, delete ${mirror_gone[${n}]}"
                continue
            fi
            case "${state}" in
                deactivated|deactivated_locked)
                    echo "[WARN] ${kind} '${n}' was deactivated by its time limit; skipped. To give the access back:"
                    echo "       src/utilities/time_limited_access_utils/manage_time_limited_access.sh reactivate ${n}"
                    if [[ "${state}" == deactivated_locked ]]; then locked+=("${n}"); else deactivated+=("${n}"); fi ;;
                deleted)
                    echo "[WARN] ${kind} '${n}' was deleted by its time limit; skipped. To create it again, first run:"
                    echo "       src/utilities/time_limited_access_utils/manage_time_limited_access.sh forget ${n}" ;;
                active|none)
                    kept+=("${n}") ;;
            esac
        done
        set -A "${var}" "${kept[@]}"
    fi
    if [[ "${kind}" == user ]]; then
        export TLA_LOCKED_USERS="${locked[*]}"
        export TLA_DEACTIVATED_USERS="${deactivated[*]}"
    fi
    return 0
}

# Of the given users, those the cluster has no record of but whose local copy
# (tla_mirror_dir) shows the time limit deleting them by now, as
# "<name><TAB><copy file>" lines. The watcher removes a deleted user's record
# TLA_TOMBSTONE_DAYS (default 30) after the deletion and never touches this
# machine's copy, so the copy is what's left when no local run saw the
# deletion. Due means: state deleting/deleted; or, for a record no longer
# active, a deletion date set directly (delete_at: delete without --now,
# set-expiry or extend/shorten --stage delete on a deactivated record) that has
# passed; or, for a record no longer active, deactivation plus delete_after has
# passed (whether or not the end date has: deactivated early, or no end date);
# or the end date has passed with on_expiry delete, or with deactivate and
# delete_after, the end date plus delete_after has passed. TLA_NOW overrides
# "now" (tests).
tla_mirror_deleted() {   # <names...>
    (( $# > 0 )) || return 0
    [[ -d "$(tla_mirror_dir)" ]] || return 0
    TLA_MIRROR="$(tla_mirror_dir)" TLA_NOW="${TLA_NOW:-}" python3 -I - "$@" <<'PY'
import json, os, re, sys
from datetime import datetime, timedelta, timezone

UNITS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def when(text):
    text = str(text or "").strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def duration(text):
    text = str(text or "").strip().lower()
    if not re.fullmatch(r"(\d+[smhdw])+", text):
        return None
    return timedelta(seconds=sum(int(n) * UNITS[u] for n, u in re.findall(r"(\d+)([smhdw])", text)))


names = set(sys.argv[1:])
mirror = os.environ.get("TLA_MIRROR") or ""
now = when(os.environ.get("TLA_NOW")) or datetime.now(timezone.utc)
for f in sorted(os.listdir(mirror)) if os.path.isdir(mirror) else []:
    if not (f.startswith("tla-") and f.endswith(".json")):
        continue
    path = os.path.join(mirror, f)
    try:
        with open(path) as fh:
            r = json.load(fh)
    except (OSError, ValueError):
        continue
    subject = r.get("subject") or {}
    if subject.get("kind") != "user" or subject.get("name") not in names:
        continue
    gone = r.get("state") in ("deleting", "deleted")
    # As the engine's delete_due_at: once the record is past active, a deletion date set directly wins, else
    # deactivated_at + delete_after, whatever the end date (deactivated early, or no end date at all).
    past_active = r.get("state") != "active"
    delete_at = when(r.get("delete_at")) if past_active else None
    deactivated = when(r.get("deactivated_at")) if past_active else None
    after = duration(r.get("delete_after"))
    end = when(r.get("expires_at"))
    if not gone and delete_at is not None:
        gone = delete_at <= now
    elif not gone and deactivated is not None and after is not None:
        gone = deactivated + after <= now
    elif not gone and end is not None and end <= now:
        if r.get("on_expiry") == "delete":
            gone = True
        else:
            gone = after is not None and (when(r.get("deactivated_at")) or end) + after <= now
    if gone:
        print("%s\t%s" % (subject["name"], path))
PY
}

# The time limit can delete a user while this machine is off, and the local
# credentials files would then bring them back on the next run (they list
# everyone to keep). So the lines of deleted users move from
# htpasswd_credentials.txt, guest_admin_credentials.txt and any extra files
# given into <file>.expired (appended, mode 600). Deleted means the record says
# so, or (once the watcher has removed an old record) the local copy shows the
# deletion was due (tla_mirror_deleted). With --dry-run it only says what it
# would move. Returns 1 with an [ERROR] when the records can't be read, so a
# caller under set -e stops and the wrapper can go on with a warning.
tla_sync_local() {   # [--dry-run] [extra credentials files...]
    local dry=false rc=0
    if [[ "${1:-}" == --dry-run ]]; then dry=true; shift; fi
    tla_present || rc=$?
    (( rc != 1 )) || return 0
    if (( rc != 0 )); then
        _tla_unreadable --soft "${_TLA_PRESENT_ERR}" || return 1
    fi
    local dir="${CONFIGS_ROOT:-${_CP4D_REPO_ROOT}/configs}/openshift_config"
    local -aU files=("${dir}/htpasswd_credentials.txt" "${dir}/guest_admin_credentials.txt" "$@")
    local -aU names=()
    local -a gone=() unrecorded=() moved=() keep=()
    local f u line tmp found
    for f in "${files[@]}"; do
        [[ -f "${f}" ]] || continue
        names+=(${(f)"$(awk -F: '!/^#/ && NF > 1 {print $1}' "${f}")"})
    done
    (( ${#names} > 0 )) || return 0
    tla_states --soft user "${names[@]}" || return 1
    for u in "${names[@]}"; do
        case "${TLA_STATES[${u}]:-}" in
            deleted) gone+=("${u}") ;;
            none)    unrecorded+=("${u}") ;;
        esac
    done
    if (( ${#unrecorded} > 0 )); then
        if ! found="$(tla_mirror_deleted "${unrecorded[@]}")"; then
            echo "[WARN] Could not read the local copy of the records in $(tla_mirror_dir)."
            found=""
        fi
        for line in ${(f)found}; do
            gone+=("${line%%$'\t'*}")
            echo "[WARN] '${line%%$'\t'*}' has no record on the cluster any more, but the local copy shows its time limit"
            echo "       deleted it, so it is treated as deleted. To use the name again, delete ${line#*$'\t'}"
        done
    fi
    (( ${#gone} > 0 )) || return 0
    for f in "${files[@]}"; do
        [[ -f "${f}" ]] || continue
        moved=()
        keep=()
        while IFS= read -r line || [[ -n "${line}" ]]; do
            if [[ "${line}" != \#* ]] && (( ${gone[(Ie)${line%%:*}]} )); then
                moved+=("${line}")
            else
                keep+=("${line}")
            fi
        done < "${f}"
        (( ${#moved} > 0 )) || continue
        if [[ "${dry}" == true ]]; then
            echo "[INFO] Would move ${#moved} deleted user(s) from ${f:t} to ${f:t}.expired: ${(j: :)${moved[@]%%:*}}"
            continue
        fi
        [[ -f "${f}.expired" ]] || { : > "${f}.expired"; }
        chmod 600 "${f}.expired"
        print -rl -- "${moved[@]}" >> "${f}.expired"
        tmp="$(mktemp "${f}.XXXXXX")"
        if (( ${#keep} > 0 )); then print -rl -- "${keep[@]}" > "${tmp}"; fi
        chmod 600 "${tmp}"
        mv -f "${tmp}" "${f}"
        echo "[INFO] Moved ${#moved} deleted user(s) from ${f:t} to ${f:t}.expired: ${(j: :)${moved[@]%%:*}}"
    done
    return 0
}

# Checks the form of expiry settings before anything changes (tla_preflight_set
# then has the engine check the values, still before any change). Exits 1 with
# a message on a bad combination or value.
#   <what>     how the messages name the settings, e.g. "--expires-in/--expires-on"
#   <in>       duration: 14d, 12h, 2w, 30m (combinable: 1d12h)
#   <on>       date (2026-12-31, through that day) or date and time
#   <action>   deactivate|delete, empty for the engine's default (deactivate)
#   <delete-after> duration or none, only with deactivate
#   <lock>     true|false, only with deactivate
tla_check_expiry() {   # <what> <in> <on> <action> <delete-after> <lock>
    local what="$1" in="$2" on="$3" action="$4" after="$5" lock="${6:-false}"
    local dur='^([0-9]+[smhdwSMHDW])+$'
    local date='^[0-9]{4}-[0-9]{2}-[0-9]{2}([ T][0-9]{2}:[0-9]{2}(:[0-9]{2})?)?(Z|[+-][0-9]{2}:?[0-9]{2})?$'
    if [[ -n "${in}" && -n "${on}" ]]; then
        echo "[ERROR] ${what}: give a duration or a date, not both." >&2; exit 1
    fi
    if [[ -z "${in}${on}" && ( -n "${action}${after}" || "${lock}" == true ) ]]; then
        echo "[ERROR] ${what}: an on-expiry action, delete-after or lock-login needs an end date too." >&2; exit 1
    fi
    if [[ -n "${in}" && ! "${in}" =~ ${dur} ]]; then
        echo "[ERROR] ${what}: '${in}' is not a duration (use for example 14d, 12h or 2w)." >&2; exit 1
    fi
    if [[ -n "${on}" && ! "${on}" =~ ${date} ]]; then
        echo "[ERROR] ${what}: '${on}' is not a date (use for example 2026-12-31)." >&2; exit 1
    fi
    case "${action}" in
        ''|deactivate) ;;
        delete)
            if [[ -n "${after}" || "${lock}" == true ]]; then
                echo "[ERROR] ${what}: delete-after and lock-login go with deactivate, not delete." >&2; exit 1
            fi ;;
        *) echo "[ERROR] ${what}: the on-expiry action is deactivate or delete, not '${action}'." >&2; exit 1 ;;
    esac
    if [[ -n "${after}" && "${after}" != none && ! "${after}" =~ ${dur} ]]; then
        echo "[ERROR] ${what}: delete-after '${after}' is not a duration (use for example 30d)." >&2; exit 1
    fi
    return 0
}

# TLA_SET_ARGS: the tla.py set options for these settings (same order as
# tla_check_expiry), and TLA_SET_TEXT: a short description for messages.
tla_expiry_args() {   # <in> <on> <action> <delete-after> <lock>
    TLA_SET_ARGS=()
    TLA_SET_TEXT=""
    [[ -n "$1" ]] && { TLA_SET_ARGS+=(--expires-in "$1"); TLA_SET_TEXT="ends in $1"; }
    [[ -n "$2" ]] && { TLA_SET_ARGS+=(--expires-on "$2"); TLA_SET_TEXT="ends on $2"; }
    [[ -n "$3" ]] && TLA_SET_ARGS+=(--on-expiry "$3")
    TLA_SET_TEXT+=", then ${3:-deactivate}"
    [[ -n "$4" ]] && { TLA_SET_ARGS+=(--delete-after "$4"); [[ "$4" == none ]] || TLA_SET_TEXT+=" (delete $4 later)"; }
    [[ "${5:-false}" == true ]] && { TLA_SET_ARGS+=(--lock-login); TLA_SET_TEXT+=", login locked"; }
    local soon_key="$1/$2"
    [[ -z "${TLA_SOON_OK[${soon_key}]:-}" ]] || TLA_SET_ARGS+=(--yes)
    return 0
}

# Ends confirmed by tla_preflight_set although they are in the past or before
# the next sweep ("<in>/<on>" -> 1); tla_expiry_args then adds --yes.
typeset -gA TLA_SOON_OK

# The end for <in>/<on> in local time when it is in the past or within one
# sweep interval (TLA_SWEEP_INTERVAL, else 15m) of now, else nothing. Reads
# the engine's own tla_time module, so dates and zones are read the way the
# engine will; prints nothing when that module isn't there or the value can't
# be read (the engine's dry run reports that).
tla_end_soon() {   # <in> <on>
    local dir
    dir="$(tla_engine_py)"
    dir="${dir:h}"
    [[ -f "${dir}/tla_time.py" ]] || return 0
    _tla_env python3 -I - "${dir}" "$1" "$2" <<'PY'
import os
import sys
from datetime import timedelta

sys.path.insert(0, sys.argv[1])
try:
    import tla_time
except Exception:
    sys.exit(0)
dur, on = sys.argv[2], sys.argv[3]
try:
    now = tla_time.now(None, os.environ)
    tz = tla_time.resolve_tz(os.environ.get("TLA_TZ"))
    end = now + tla_time.parse_duration(dur, allow_negative=False) if dur else tla_time.parse_end(on, tz)
except ValueError:
    sys.exit(0)
try:
    sweep = tla_time.parse_duration(os.environ.get("TLA_SWEEP_INTERVAL") or "15m", allow_negative=False)
except ValueError:
    sweep = timedelta(minutes=15)
if end <= now + sweep:
    print(tla_time.format_local(end, tz))
PY
}

# Checks a time limit with the engine before the script changes anything.
# tla_check_expiry only checks the form; the engine refuses more when it
# records the limit (a date that doesn't exist such as 2026-02-30, an end
# beyond TLA_MAX_DURATION, a protected name, an old 'deleted' record), and the
# scripts record it only after making the accounts or groups, which would then
# stay with no end date. So each name goes through 'tla.py --dry-run set'
# (changes nothing) first. An end in the past or before the next sweep, which
# the engine asks about only when it records it (and refuses without a
# terminal), is asked about here: yes makes the later set pass --yes
# (TLA_SOON_OK); no, or no terminal, stops. Exits 1 on any refusal.
tla_preflight_set() {   # <user|group> <in> <on> <action> <delete-after> <lock> <names...>
    local kind="$1" in="$2" on="$3" action="$4" after="$5" lock="$6" n out soon answer=""
    shift 6
    tla_expiry_args "${in}" "${on}" "${action}" "${after}" "${lock}"
    for n in "$@"; do
        if ! out="$(tla_cli --dry-run set "${kind}" "${n}" "${TLA_SET_ARGS[@]}" 2>&1)"; then
            echo "[ERROR] The time-limit engine refuses this for ${kind} '${n}' (${TLA_SET_TEXT}); nothing was changed:" >&2
            print -r -- "${out}" | sed 's/^/        /' >&2
            exit 1
        fi
    done
    soon="$(tla_end_soon "${in}" "${on}")" || soon=""
    [[ -n "${soon}" ]] || return 0
    if [[ -t 0 && -t 1 ]]; then
        read -r "answer?[WARN] The time limit (${TLA_SET_TEXT}) ends ${soon}, in the past or before the next sweep. Continue? [y/N] " \
            || answer=""
        if [[ "${answer:l}" == (y|yes) ]]; then
            local soon_key="${in}/${on}"
            TLA_SOON_OK[${soon_key}]=1
            return 0
        fi
    fi
    echo "[ERROR] The time limit (${TLA_SET_TEXT}) ends ${soon}, in the past or before the next sweep;" >&2
    echo "        nothing was changed. Pick a later end, or run this from a terminal to confirm it." >&2
    exit 1
}
