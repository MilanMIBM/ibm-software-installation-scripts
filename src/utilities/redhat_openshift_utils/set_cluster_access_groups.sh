#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

# Creates two OpenShift groups and gives them access to the cluster:
#   TEAM_GROUP     read-only on the whole cluster, plus 'edit' in EDIT_NAMESPACES
#   STUDENT_GROUP  read-only on the whole cluster
#
# Logs in with OC_LOGIN from cpd_vars.sh (needs a cluster-admin), or uses the
# current oc session when there is no OC_LOGIN. Safe to re-run: existing
# groups, members and bindings are left as they are.
#
# Time limits (src/utilities/time_limited_access_utils): TEAM_EXPIRES_ON /
# STUDENT_EXPIRES_ON below give a group an end date when it has no time-limit
# record yet; a re-run never moves a date set since (change it with
# set_access_expiry.sh --group). A re-run respects what expiries did: users
# they deactivated or deleted are not added back, and a group they deactivated
# or deleted is skipped (reactivate it, or forget its record, first). The run
# stops when the records exist but can't be read.

# --- Edit these ---------------------------------------------------------------
TEAM_GROUP="dca-team"
STUDENT_GROUP="dca-students"

# Must match the OpenShift User name exactly (see 'oc get users'), normally the
# IBMid email. Users can be added before their first login.
TEAM_USERS=(
    # "user1@ibm.com"
    # "user2@ibm.com"
)
STUDENT_USERS=(
    # "student@example.com"
)

# Namespaces where TEAM_GROUP may create, change and delete things. Leave empty
# for read-only everywhere. 'edit' also lets them read the secrets in that
# namespace, so adding the CP4D instance namespace exposes its admin credentials.
EDIT_NAMESPACES=(
    # "my-sandbox"
)
# To add others to newly created projects run the command below, or add the project to EDIT_NAMESPACES above and re-run the script.
# oc adm policy add-role-to-group edit dca-team -n <project>

# By default anyone who can log in may create their own projects. Set to true to
# take that away, so a login without group membership can do nothing.
DISABLE_SELF_PROVISIONER=true

# Optional end date per group (time-limited access): empty for none, else a date
# such as 2026-12-31 (access through that day, local time). The matching
# _ON_EXPIRY is deactivate (the default: the group's access is taken away, the
# group and its members stay) or delete. A watcher on the cluster acts on it;
# see src/utilities/time_limited_access_utils/. Used only while the group has
# no time-limit record: to change the date later, use
# src/utilities/time_limited_access_utils/set_access_expiry.sh --group <group> --on <date>
TEAM_EXPIRES_ON=""
TEAM_ON_EXPIRY=""
STUDENT_EXPIRES_ON=""
STUDENT_ON_EXPIRY=""
# ------------------------------------------------------------------------------

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
# --- Universal env load: walk up to repo root (env_bootstrap.sh), source it once ---
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; source "${_b}/env_bootstrap.sh"; unset _b
source "${_CP4D_REPO_ROOT}/src/helpers/ocp_utils_helpers.sh"

tla_check_expiry "TEAM_EXPIRES_ON/TEAM_ON_EXPIRY" "" "${TEAM_EXPIRES_ON}" "${TEAM_ON_EXPIRY}" "" false
tla_check_expiry "STUDENT_EXPIRES_ON/STUDENT_ON_EXPIRY" "" "${STUDENT_EXPIRES_ON}" "${STUDENT_ON_EXPIRY}" "" false

# OC_LOGIN from cpd_vars.sh when set (skipped if oc is already on OCP_URL), else the current session.
ocu_login
echo "[INFO] Logged in as:   $(oc whoami)"

if [[ "$(oc auth can-i '*' '*' --all-namespaces 2>/dev/null)" != "yes" ]]; then
    echo "[ERROR] The current user is not a cluster-admin." >&2
    exit 1
fi

# Time limits: users they deactivated or deleted are left out, and a group they
# deactivated or deleted is skipped, so a re-run never gives the access back or
# recreates the group without its time limit. No-op without time-limit records.
tla_guard_users TEAM_USERS
tla_guard_users STUDENT_USERS
tla_states group "${TEAM_GROUP}" "${STUDENT_GROUP}"
typeset -A GROUP_TLA_STATE=("${(@kv)TLA_STATES}")
group_on() {   # <group>: false when a time limit has deactivated or deleted it
    case "${GROUP_TLA_STATE[$1]:-}" in
        deactivated|deactivated_locked)
            echo "[WARN] Group '$1' was deactivated by its time limit; skipped. To give the access back:"
            echo "       src/utilities/time_limited_access_utils/manage_time_limited_access.sh reactivate $1"
            return 1 ;;
        deleted)
            echo "[WARN] Group '$1' was deleted by its time limit; skipped. To create it again, first run:"
            echo "       src/utilities/time_limited_access_utils/manage_time_limited_access.sh forget $1"
            return 1 ;;
    esac
    return 0
}
TEAM_ON=true
STUDENT_ON=true
group_on "${TEAM_GROUP}" || TEAM_ON=false
group_on "${STUDENT_GROUP}" || STUDENT_ON=false

# The engine checks each end date that this run records before anything
# changes, so a value it refuses (such as 2026-02-30) stops the run first.
for _g in TEAM STUDENT; do
    _on="${_g}_EXPIRES_ON"
    _group="${(P)${:-${_g}_GROUP}}"
    [[ -n "${(P)_on}" && "${(P)${:-${_g}_ON}}" == true && "${GROUP_TLA_STATE[${_group}]:-none}" == none ]] || continue
    tla_preflight_set group "" "${(P)_on}" "${(P)${:-${_g}_ON_EXPIRY}}" "" false "${_group}"
done
unset _g _on _group

ensure_group() {
    local group="$1"; shift

    if oc get group "${group}" &>/dev/null; then
        echo "[INFO] Group '${group}' already exists."
    else
        oc adm groups new "${group}"
    fi

    if (( $# > 0 )); then
        oc adm groups add-users "${group}" "$@"
    else
        echo "[WARN] No users listed for '${group}', it is empty."
    fi
}

[[ "${TEAM_ON}" != true ]] || ensure_group "${TEAM_GROUP}" "${TEAM_USERS[@]}"
[[ "${STUDENT_ON}" != true ]] || ensure_group "${STUDENT_GROUP}" "${STUDENT_USERS[@]}"

# Cluster-wide read-only. cluster-reader does not include reading secrets.
[[ "${TEAM_ON}" != true ]] || oc adm policy add-cluster-role-to-group cluster-reader "${TEAM_GROUP}"
[[ "${STUDENT_ON}" != true ]] || oc adm policy add-cluster-role-to-group cluster-reader "${STUDENT_GROUP}"

# Write access, one RoleBinding per namespace.
[[ "${TEAM_ON}" == true ]] || EDIT_NAMESPACES=()
for _ns in "${EDIT_NAMESPACES[@]}"; do
    if ! oc get namespace "${_ns}" &>/dev/null; then
        echo "[ERROR] Namespace '${_ns}' does not exist, skipping." >&2
        continue
    fi
    oc adm policy add-role-to-group edit "${TEAM_GROUP}" -n "${_ns}"
done
unset _ns

# End dates for the groups, when set above, for a group without a time-limit
# record only: once it has one, extend_access.sh or set_access_expiry.sh may have
# moved the date, and a re-run must not put the edit-block date back. Recorded
# right after the groups get their access, so no later step that fails can
# leave them with it and no end date.
for _g in TEAM STUDENT; do
    _on="${_g}_EXPIRES_ON"
    [[ -n "${(P)_on}" && "${(P)${:-${_g}_ON}}" == true ]] || continue
    _group="${(P)${:-${_g}_GROUP}}"
    if [[ "${GROUP_TLA_STATE[${_group}]:-none}" != none ]]; then
        echo "[INFO] Group '${_group}' already has a time limit; ${_on} is not applied again. To change the date:"
        echo "       src/utilities/time_limited_access_utils/set_access_expiry.sh --group ${_group} --on <date>"
        continue
    fi
    _action="${(P)${:-${_g}_ON_EXPIRY}}"
    tla_expiry_args "" "${(P)_on}" "${_action}" "" false
    if ! tla_cli set group "${_group}" "${TLA_SET_ARGS[@]}" --source-script set_cluster_access_groups.sh; then
        echo "[ERROR] Time limit for group '${_group}' (${TLA_SET_TEXT}) not recorded. Set it with:" >&2
        echo "        src/utilities/time_limited_access_utils/manage_time_limited_access.sh set group ${_group} ${TLA_SET_ARGS[*]}" >&2
        TLA_FAILED=true
    fi
done
unset _g _on _group _action

if [[ "${DISABLE_SELF_PROVISIONER}" == true ]]; then
    # Some clusters (TechZone's itz-* among them) have no such binding; patching
    # it there would stop the script.
    if ! oc get clusterrolebinding.rbac self-provisioners &>/dev/null; then
        echo "[INFO] No self-provisioners ClusterRoleBinding on this cluster; nothing to disable."
    else
        # The annotation stops OpenShift restoring the default subjects on restart.
        oc patch clusterrolebinding.rbac self-provisioners -p '{"subjects": null}'
        oc annotate clusterrolebinding.rbac self-provisioners \
            rbac.authorization.kubernetes.io/autoupdate=false --overwrite
        echo "[INFO] Self-provisioning of projects is disabled for everyone by default."
    fi
fi

# TEAM_GROUP may still create new projects; the creator becomes admin of their
# own project. Uses its own binding so the patch above never wipes it on re-run.
if [[ "${TEAM_ON}" == true ]]; then
    oc adm policy add-cluster-role-to-group self-provisioner "${TEAM_GROUP}" \
        --rolebinding-name="${TEAM_GROUP}-self-provisioner"
fi

echo "[INFO] ---"
oc get groups "${TEAM_GROUP}" "${STUDENT_GROUP}"
[[ "${TLA_FAILED:-false}" != true ]] || exit 1
