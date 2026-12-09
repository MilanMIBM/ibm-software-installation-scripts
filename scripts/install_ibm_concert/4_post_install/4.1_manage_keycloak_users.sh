#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

SECONDS=0
trap '(( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
# --- Config target: only configs/concert_config/concert_vars.sh is in scope ---
export ENV_TARGET="${ENV_TARGET:-concert}"
# --- Universal env load: walk up to repo root (env_bootstrap.sh), source it once ---
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; source "${_b}/env_bootstrap.sh"; unset _b
source "${_CP4D_REPO_ROOT}/src/helpers/concert_helpers.sh"
# Time-limited access hooks (tla_guard_users, tla_preflight_set, tla_cli, ...)
source "${_CP4D_REPO_ROOT}/src/helpers/ocp_utils_helpers.sh"
concert_require_config

# ==============================================================================
# 4.1 Concert users in Keycloak (idempotent)
# ------------------------------------------------------------------------------
# Users come from configs/concert_config/concert_users.txt, one per line:
#     username:password:role[:email]        role = Admin | User
# --from-htpasswd adds every user from configs/openshift_config/htpasswd_credentials.txt
# (written by src/utilities/redhat_openshift_utils/set_htpasswd_users.sh) with
# role User, so the same people get OpenShift and Concert logins.
#
# Each user is created with IBM's kc-usermgmt; an existing user gets the
# password and role from the file instead. Runs in the runner against the
# Hub's in-cluster Keycloak URL. The users file reaches the runner as a Secret.
#
# Time limits (src/utilities/time_limited_access_utils, Concert adapter
# tla_concert.py): users this run CREATES get an end date with
#   --expires-in=<d>      14d, 12h, 2w
#   --expires-on=<date>   2026-12-31 (through that day, local time),
#                         "2026-12-21 14:00", 2026-12-21T14:00+01:00
#   --on-expiry=deactivate|delete      [deactivate: Keycloak enabled=false,
#                                       password, roles and groups kept]
#   --delete-after=<d>|none            after deactivation, delete <d> later
# Users that already exist keep their time limit (change it with
# set_access_expiry.sh). Users a time limit deactivated or deleted are skipped,
# so a re-run never gives their access back, and deleted users' lines move to
# <users file>.expired.
#
#   4.1_manage_keycloak_users.sh --users-file=/path/guests.txt \
#       --expires-on="2026-12-21 14:00+01:00"
# ==============================================================================

concert_product_enabled hub || concert_die "The Hub is remote - manage users on the Hub cluster."

USERS_FILE="${CONCERT_CONFIG_DIR}/concert_users.txt"
HTPASSWD_FILE="${CONFIGS_ROOT:-${_CP4D_REPO_ROOT}/configs}/openshift_config/htpasswd_credentials.txt"
FROM_HTPASSWD=false
EXPIRES_IN="" EXPIRES_ON="" ON_EXPIRY="" DELETE_AFTER=""
for _arg in "$@"; do
    case "${_arg}" in
        --from-htpasswd)  FROM_HTPASSWD=true ;;
        --users-file=*)   USERS_FILE="${_arg#*=}" ;;
        --expires-in=*)   EXPIRES_IN="${_arg#*=}" ;;
        --expires-on=*)   EXPIRES_ON="${_arg#*=}" ;;
        --on-expiry=*)    ON_EXPIRY="${_arg#*=}" ;;
        --delete-after=*) DELETE_AFTER="${_arg#*=}" ;;
        *) concert_die "Unknown argument: ${_arg} (--from-htpasswd, --users-file=<path>, --expires-in=<d>, --expires-on=<date>, --on-expiry=deactivate|delete, --delete-after=<d>|none)" ;;
    esac
done
tla_check_expiry "--expires-in/--expires-on" "${EXPIRES_IN}" "${EXPIRES_ON}" "${ON_EXPIRY}" "${DELETE_AFTER}" false

STAGE="$(concert_private_tmpdir)"
trap 'rm -rf "${STAGE}"; (( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT
LIST="${STAGE}/concert-users.txt"
: > "${LIST}"
[[ -f "${USERS_FILE}" ]] && grep -vE '^[[:space:]]*(#|$)' "${USERS_FILE}" >> "${LIST}"
if ${FROM_HTPASSWD}; then
    [[ -f "${HTPASSWD_FILE}" ]] || concert_die "${HTPASSWD_FILE} not found - run set_htpasswd_users.sh first."
    grep -vE '^[[:space:]]*(#|$)' "${HTPASSWD_FILE}" | awk -F: 'NF >= 2 {print $1 ":" $2 ":User"}' >> "${LIST}"
fi
[[ -s "${LIST}" ]] || concert_die "No users: create ${USERS_FILE} (username:password:role[:email]) or use --from-htpasswd."
concert_info "$(wc -l < "${LIST}" | tr -d ' ') user(s) to reconcile."

eval "${OC_LOGIN}"

# --- Time limits: skip users a time limit took away, find the new ones ---------
# Lines of users the time limit deleted move to <file>.expired first.
[[ -f "${USERS_FILE}" ]] && { tla_sync_local "${USERS_FILE}" || concert_die "Could not sync ${USERS_FILE} with the time-limit records."; }
LISTED=(${(f)"$(awk -F: 'NF >= 2 && $1 != "" {print $1}' "${LIST}")"})
KEEP=("${LISTED[@]}")
tla_guard_users KEEP
if (( ${#KEEP} < ${#LISTED} )); then
    _tmp="${STAGE}/kept.txt"
    : > "${_tmp}"
    while IFS= read -r _line; do
        (( ${KEEP[(Ie)${_line%%:*}]} )) && print -r -- "${_line}" >> "${_tmp}"
    done < "${LIST}"
    mv -f "${_tmp}" "${LIST}"
    [[ -s "${LIST}" ]] || { concert_info "Every listed user is held by its time limit; nothing to do."; exit 0; }
fi

# Users not in Keycloak yet (read locally with the engine's Concert adapter
# code); only they get the --expires-* time limit.
NEW_USERS=()
if [[ -n "${EXPIRES_IN}${EXPIRES_ON}" ]]; then
    _new="$(_tla_env python3 -I - "${${$(tla_engine_py)}:h}" "${KEEP[@]}" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
import tla_adapters, tla_concert, tla_kube
ctx = tla_adapters.Context(tla_kube.Kube(), mode="local", dry_run=True)
a = tla_concert.ConcertAdapter()
if not a.applies(ctx):
    sys.exit("no Concert Hub Keycloak found on this cluster")
for name in sys.argv[2:]:
    if a.discover(ctx, {"kind": "user", "name": name}) is None:
        print(name)
PY
)" || concert_die "Could not read the Concert users from Keycloak to decide which ones are new: ${_new}"
    NEW_USERS=(${(f)_new})
    if (( ${#NEW_USERS} )); then
        tla_preflight_set user "${EXPIRES_IN}" "${EXPIRES_ON}" "${ON_EXPIRY}" "${DELETE_AFTER}" false "${NEW_USERS[@]}"
        concert_info "New user(s) that get the time limit: ${(j:, :)NEW_USERS}"
    else
        concert_warn "No new users in this run, so no time limit is set. For existing users use"
        concert_warn "  src/utilities/time_limited_access_utils/set_access_expiry.sh <user> --on <date> | --in <duration>"
    fi
fi

export KC_URL="https://ibm-solis-hub-gw-svc.${PROJECT_CONCERT_HUB}.svc.cluster.local:11443/sys/internal/kc"
export KC_NS="${PROJECT_CONCERT_HUB}"

# set +e: the users' time limits below are recorded even when one user failed
set +e
concert_run --name kc-users --timeout 1800 --env KC_URL --env KC_NS --file "${LIST}" -- __shell__ '
set -u
K=concert-hub/bin/kc-usermgmt
rc=0
# fd 3: kc-usermgmt reads stdin and would swallow the rest of the list
while IFS=: read -r u p r e <&3; do
    [ -n "${u}" ] || continue
    r="${r:-User}"
    if "${K}" add-user --kc-url="${KC_URL}" --namespace="${KC_NS}" --username="${u}" --password="${p}" --role="${r}" ${e:+--email="${e}"} >/tmp/kc.out 2>&1; then
        echo "created  ${u} (${r})"
    elif "${K}" update-password --kc-url="${KC_URL}" --namespace="${KC_NS}" --username="${u}" --password="${p}" >/tmp/kc.out 2>&1 \
         && "${K}" update-role --kc-url="${KC_URL}" --namespace="${KC_NS}" --username="${u}" --role="${r}" >/tmp/kc.out 2>&1; then
        echo "updated  ${u} (${r})"
    else
        echo "FAILED   ${u}:"; sed "s/^/    /" /tmp/kc.out; rc=1
    fi
done 3< /config/files/concert-users.txt
exit ${rc}' | tee "${STAGE}/kc-users.log"
KC_RC=${pipestatus[1]}
set -e

# --- Record the time limit for the users this run created -----------------------
TLA_FAILED=()
if (( ${#NEW_USERS} )); then
    tla_expiry_args "${EXPIRES_IN}" "${EXPIRES_ON}" "${ON_EXPIRY}" "${DELETE_AFTER}" false
    for u in "${NEW_USERS[@]}"; do
        if ! grep -qE "(^|[^[:alnum:]_.-])created +${u}( |$)" "${STAGE}/kc-users.log"; then
            concert_warn "${u} was not created in this run; no time limit recorded for it."
            continue
        fi
        if ! tla_cli set user "${u}" "${TLA_SET_ARGS[@]}" --source-script 4.1_manage_keycloak_users.sh; then
            concert_warn "Time limit for '${u}' (${TLA_SET_TEXT}) not recorded. Set it with:"
            concert_warn "  src/utilities/time_limited_access_utils/set_access_expiry.sh ${u} --on <date>"
            TLA_FAILED+=("${u}")
        fi
    done
fi
(( ${#TLA_FAILED} == 0 )) || KC_RC=1
exit ${KC_RC}
