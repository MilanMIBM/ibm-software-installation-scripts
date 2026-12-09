# =============================================================================
# install_watcher.zsh - the in-cluster watcher for time-limited access
# -----------------------------------------------------------------------------
# Sourced by manage_time_limited_access.sh (install-watcher, uninstall-watcher,
# watcher-status) after it has logged in as a cluster-admin.
#
# What install-watcher creates, all labelled
# time-limited-access.ibm-install-scripts/component=sweeper:
#   - namespace time-limited-access (kept on uninstall: it holds the records)
#   - ServiceAccount tla-sweeper with removal-only permissions (plan section 6):
#     a ClusterRole + ClusterRoleBinding, a Role on the htpasswd secret in
#     openshift-config, a Role on platform-auth-idp-credentials in each
#     Software Hub namespace, and a Role on ConfigMaps / Secrets in its own
#     namespace (the records and held logins)
#   - Secret tla-concert-keycloak (when a Concert Hub exists): only the Hub
#     Keycloak admin sign-in, for the Concert adapter
#   - ConfigMap tla-sweeper-script with every engine/*.py file, mounted at /fix
#   - CronJob tla-sweeper running 'python3 -I /fix/tla.py sweep --mode pod' on
#     the cluster's openshift/cli image
# It never grants bind, escalate or impersonate, so the sweeper can take access
# away but cannot give any.
#
# The pod spec and image come from the cluster_fixes helpers
# (in_cluster_fix_helpers.zsh: cluster_fix_image, cluster_fix_pod_spec). Its
# resources suit a small fix; the sweeper runs many oc processes, so its
# container's requests / limits are replaced (see _tla_pod_spec):
#   requests cpu 50m, memory 128Mi; limits cpu 1, memory 512Mi
#   TLA_SWEEPER_CPU_LIMIT / TLA_SWEEPER_MEMORY_LIMIT override the limits (at least
#   the requests). Each job stops after TLA_WATCHER_DEADLINE seconds (1500), so a
#   hung sweep can't hold the next runs off for ever (concurrencyPolicy Forbid).
#
# The engine's idea of how often it runs (TLA_SWEEP_INTERVAL, default 15m) drives
# its 'at the next sweep (within ...)' messages and its 'ends before the next
# sweep' checks. install-watcher works the longest gap between runs out of
# --schedule, gives it to the pod (env TLA_SWEEP_INTERVAL) and stamps it on the
# CronJob (annotation .../sweep-interval). manage_time_limited_access.sh reads
# that stamp when TLA_SWEEP_INTERVAL is not set. A schedule it can't read (a day
# of the month or week) gets a [WARN] to set TLA_SWEEP_INTERVAL in the config.
#
# The engine ConfigMap carries a stamp of the code it was built from (annotation
# .../engine-sha256: engine/*.py, this file and the cluster_fixes helpers).
# watcher-status compares it with this checkout and warns when the cluster runs
# other code (re-run install-watcher after a git pull).
#
# Functions:
#   tla_watcher_install [--schedule CRON] [--print] [--dry-run] [--no-workspace-delete]
#   tla_watcher_uninstall [--purge-records] [--yes] [--dry-run]
#   tla_watcher_status [--dry-sweep]
#   tla_watcher_render CRON [workspace-delete true|false]   prints every object (YAML,
#                                   the ConfigMap as JSON), applies nothing
#
# Notes:
#   - Must be SOURCED, not executed.
#   - Reads the cluster (oc) to find the htpasswd secret and the Software Hub
#     namespaces; --print does that too but changes nothing.
# =============================================================================

TLA_WATCHER_ENGINE_DIR="${${(%):-%x}:A:h}"
TLA_WATCHER_REPO_ROOT="${_CP4D_REPO_ROOT:-${TLA_WATCHER_ENGINE_DIR:h:h:h:h}}"
TLA_WATCHER_NS="${TLA_NAMESPACE:-time-limited-access}"
TLA_WATCHER_NAME="tla-sweeper"
TLA_WATCHER_LABEL="time-limited-access.ibm-install-scripts/component"
TLA_WATCHER_RECORD_LABEL="time-limited-access.ibm-install-scripts/record"
TLA_WATCHER_STAMP_KEY="time-limited-access.ibm-install-scripts/engine-sha256"
TLA_WATCHER_INTERVAL_KEY="time-limited-access.ibm-install-scripts/sweep-interval"
TLA_WATCHER_FIX_HELPERS="scripts/install_cloud_pak_for_data/x_clean_or_debug_cp4d/cluster_fixes/in_cluster_fix_helpers.zsh"
TLA_WATCHER_DEFAULT_SCHEDULE='*/15 * * * *'
TLA_SWH_SECRET="platform-auth-idp-credentials"
TLA_WATCHER_DEADLINE=1500
TLA_SWEEPER_CPU_REQUEST=50m
TLA_SWEEPER_MEMORY_REQUEST=128Mi

# The cluster_fixes helpers put everything in CLUSTER_FIXES_NS and name the
# ConfigMap <fix>-script; a CronJob's pod must not restart in place.
CLUSTER_FIXES_NS="${TLA_WATCHER_NS}"
CLUSTER_FIX_RESTART_POLICY=Never
source "${TLA_WATCHER_REPO_ROOT}/${TLA_WATCHER_FIX_HELPERS}"

# A YAML single-quoted scalar.
_tla_yq() { local q="'"; print -r -- "${q}${1//${q}/${q}${q}}${q}"; }

# The htpasswd secret(s) the sweeper may change (lock-login, delete): the ones the
# OAuth HTPasswd identity providers use, else HTPASSWD_SECRET_NAME
# (local-users-htpasswd). With no such secret the Role is still scoped to that
# name, and the engine skips htpasswd steps until it exists. -> reply
_tla_htpasswd_secrets() {
    local out
    out="$(oc get oauth cluster -o jsonpath='{range .spec.identityProviders[?(@.type=="HTPasswd")]}{.htpasswd.fileData.name}{"\n"}{end}' 2>/dev/null || true)"
    reply=(${(u)${(f)out}})
    (( ${#reply} )) || reply=("${HTPASSWD_SECRET_NAME:-local-users-htpasswd}")
}

# Namespaces with a Software Hub (ZenService), PROJECT_CPD_INST_OPERANDS first.
# Only namespaces that exist. -> reply
_tla_swh_namespaces() {
    local out ns
    local -a found
    out="$(oc get zenservices.zen.cpd.ibm.com -A -o jsonpath='{range .items[*]}{.metadata.namespace}{"\n"}{end}' 2>/dev/null || true)"
    found=(${PROJECT_CPD_INST_OPERANDS:-} ${(f)out})
    reply=()
    for ns in ${(u)found}; do
        oc get namespace "${ns}" -o name >/dev/null 2>&1 && reply+=("${ns}")
    done
    return 0
}

# Role + RoleBinding for the sweeper's ServiceAccount. <rules> is the indented
# body of the Role's rules list.
_tla_role_yaml() {   # <namespace> <rules>
    cat <<EOF
---
apiVersion: rbac.authorization.k8s.io/v1
kind: Role
metadata:
  name: ${TLA_WATCHER_NAME}
  namespace: $1
  labels: {${TLA_WATCHER_LABEL}: sweeper}
rules:
$2
---
apiVersion: rbac.authorization.k8s.io/v1
kind: RoleBinding
metadata:
  name: ${TLA_WATCHER_NAME}
  namespace: $1
  labels: {${TLA_WATCHER_LABEL}: sweeper}
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: Role
  name: ${TLA_WATCHER_NAME}
subjects:
  - kind: ServiceAccount
    name: ${TLA_WATCHER_NAME}
    namespace: ${TLA_WATCHER_NS}
EOF
}

# The sweeper's pod spec at <indent>, running tla.py with <args>, plus the
# environment the engine reads in the pod and its own resources (replacing
# cluster_fix_pod_spec's, which other fixes keep). Uses _TLA_SWH_NS and _TLA_HTPW
# from the caller.
_tla_pod_spec() {   # <indent> <args...>
    # cluster_fix_pod_spec's padding expansion trips 'set -u'; pipefail makes a
    # failure in it fail this function.
    setopt localoptions unset pipefail
    local indent="$1"; shift
    local cpu_limit="${TLA_SWEEPER_CPU_LIMIT:-1}" mem_limit="${TLA_SWEEPER_MEMORY_LIMIT:-512Mi}"
    # Kubernetes quantities only: they go into the YAML as they are.
    if [[ ! "${cpu_limit}" =~ '^([0-9]+(\.[0-9]+)?|[0-9]+m)$' ]]; then
        echo "[ERROR] TLA_SWEEPER_CPU_LIMIT must be a CPU quantity such as 1, 1.5 or 500m (at least ${TLA_SWEEPER_CPU_REQUEST}), got: ${cpu_limit}" >&2
        return 2
    fi
    if [[ ! "${mem_limit}" =~ '^[0-9]+(Ki|Mi|Gi|Ti|K|M|G|T)?$' ]]; then
        echo "[ERROR] TLA_SWEEPER_MEMORY_LIMIT must be a memory quantity such as 512Mi or 1Gi (at least ${TLA_SWEEPER_MEMORY_REQUEST}), got: ${mem_limit}" >&2
        return 2
    fi
    local requests="requests: {cpu: ${TLA_SWEEPER_CPU_REQUEST}, memory: ${TLA_SWEEPER_MEMORY_REQUEST}}"
    local limits="limits: {cpu: $(_tla_yq "${cpu_limit}"), memory: ${mem_limit}}"
    local env_lines=""
    env_lines+="- {name: TLA_NAMESPACE, value: $(_tla_yq "${TLA_WATCHER_NS}")}"$'\n'
    env_lines+="- {name: TLA_SWH_NAMESPACE, value: $(_tla_yq "${_TLA_SWH_NS:-}")}"$'\n'
    env_lines+="- {name: HTPASSWD_SECRET_NAME, value: $(_tla_yq "${_TLA_HTPW}")}"$'\n'
    # Protected admin names (usernames, not secrets): the sweeper refuses them too.
    [[ -n "${OCP_USERNAME:-}" ]] && env_lines+="- {name: OCP_USERNAME, value: $(_tla_yq "${OCP_USERNAME}")}"$'\n'
    [[ -n "${CPD_USERNAME:-}" ]] && env_lines+="- {name: CPD_USERNAME, value: $(_tla_yq "${CPD_USERNAME}")}"$'\n'
    [[ -n "${CONCERT_ADMIN_USERNAME:-}" ]] && env_lines+="- {name: CONCERT_ADMIN_USERNAME, value: $(_tla_yq "${CONCERT_ADMIN_USERNAME}")}"$'\n'
    [[ -n "${TLA_CONCERT_PROTECTED:-}" ]] && env_lines+="- {name: TLA_CONCERT_PROTECTED, value: $(_tla_yq "${TLA_CONCERT_PROTECTED}")}"$'\n'
    [[ -n "${TLA_TOMBSTONE_DAYS:-}" ]] && env_lines+="- {name: TLA_TOMBSTONE_DAYS, value: $(_tla_yq "${TLA_TOMBSTONE_DAYS}")}"$'\n'
    # How often the CronJob runs (_tla_sweep_interval), for the engine's timing.
    [[ -n "${_TLA_SWEEP_IV:-}" ]] && env_lines+="- {name: TLA_SWEEP_INTERVAL, value: $(_tla_yq "${_TLA_SWEEP_IV}")}"$'\n'
    # The awk fails when the helper's layout changed (no env HOME line, no
    # resources block), instead of rendering a sweeper without them.
    cluster_fix_pod_spec "${indent}" "${TLA_WATCHER_NAME}" "${TLA_WATCHER_ENGINE_DIR}/tla.py" "$@" \
        | TLA_ENV_LINES="${env_lines}" TLA_REQUESTS="${requests}" TLA_LIMITS="${limits}" awk '
            function ind() { match($0, /^ */); return substr($0, 1, RLENGTH) }
            in_res && /^ *requests: / { print ind() ENVIRON["TLA_REQUESTS"]; req++; next }
            in_res && /^ *limits: /   { print ind() ENVIRON["TLA_LIMITS"]; lim++; next }
            { in_res = 0 }
            /^ *resources: *$/ { in_res = 1 }
            { print }
            /\{name: HOME, value: \/tmp\}/ {
                envs++; i0 = ind()
                n = split(ENVIRON["TLA_ENV_LINES"], l, "\n")
                for (i = 1; i <= n; i++) if (l[i] != "") print i0 l[i]
            }
            END {
                if (envs != 1 || req != 1 || lim != 1) {
                    print "[ERROR] cluster_fix_pod_spec changed: no env HOME line or resources requests/limits to replace" > "/dev/stderr"
                    exit 1
                }
            }'
}

# The stamp of the code the watcher is built from: sha256 over engine/*.py, this
# file (RBAC, pod) and the cluster_fixes helpers (pod spec), by file name and
# content. Prints nothing when python can't run.
_tla_engine_stamp() {
    "${TLA_PYTHON:-python3}" -I -c '
import hashlib, os, sys
h = hashlib.sha256()
for path in sorted(sys.argv[1:], key=os.path.basename):
    with open(path, "rb") as fh:
        h.update(os.path.basename(path).encode() + b"\0" + fh.read() + b"\0")
print(h.hexdigest())
' "${TLA_WATCHER_ENGINE_DIR}"/*.py(N) "${TLA_WATCHER_ENGINE_DIR}/install_watcher.zsh" \
        "${TLA_WATCHER_REPO_ROOT}/${TLA_WATCHER_FIX_HELPERS}" 2>/dev/null
}

# The engine ConfigMap as JSON (valid YAML too): every engine/*.py file, stamped
# with _tla_engine_stamp. Applied server-side, because client-side apply would
# copy ~200 KB into an annotation whose limit is 256 KB.
_tla_configmap_json() {
    local stamp
    stamp="$(_tla_engine_stamp)"
    [[ -n "${stamp}" ]] || { echo "[ERROR] Could not compute the engine stamp (${TLA_PYTHON:-python3})." >&2; return 1; }
    "${TLA_PYTHON:-python3}" -I -c '
import json, os, sys
ns, name, key, stamp_key, stamp = sys.argv[1:6]
data = {}
for path in sorted(sys.argv[6:]):
    with open(path) as fh:
        data[os.path.basename(path)] = fh.read()
print(json.dumps({"apiVersion": "v1", "kind": "ConfigMap",
                  "metadata": {"name": name, "namespace": ns, "labels": {key: "sweeper"},
                               "annotations": {stamp_key: stamp}},
                  "data": data}, indent=1, sort_keys=True))
' "${TLA_WATCHER_NS}" "${TLA_WATCHER_NAME}-script" "${TLA_WATCHER_LABEL}" "${TLA_WATCHER_STAMP_KEY}" "${stamp}" \
        "${TLA_WATCHER_ENGINE_DIR}"/*.py(N)
}

# The longest gap between two runs of a cron <schedule>, as a duration the engine
# reads (15m, 6h, 1d), or nothing when it can't tell: a day-of-month, month or
# day-of-week field other than '*'. Minute and hour fields take *, N, N-M, lists
# and /step.
_tla_schedule_gap() {   # <schedule>
    "${TLA_PYTHON:-python3}" -I -c '
import sys
s = sys.argv[1].strip()
macros = {"@hourly": 60, "@daily": 1440, "@midnight": 1440, "@weekly": 10080,
          "@monthly": 44640, "@yearly": 527040, "@annually": 527040}
def field(text, lo, hi):
    out = set()
    for item in text.split(","):
        rng, _, step = item.partition("/")
        step = int(step) if step else 1
        if rng == "*":
            a, b = lo, hi
        elif "-" in rng:
            a, b = (int(x) for x in rng.split("-", 1))
        else:
            a = int(rng); b = hi if _ else a
        if not (lo <= a <= b <= hi) or step < 1:
            raise ValueError(item)
        out.update(range(a, b + 1, step))
    return sorted(out)
def fmt(m):
    for unit, size in (("d", 1440), ("h", 60)):
        if m % size == 0:
            return "%d%s" % (m // size, unit)
    return "%dm" % m
try:
    if s in macros:
        print(fmt(macros[s])); sys.exit(0)
    f = s.split()
    if len(f) != 5 or any(x not in ("*", "?") for x in f[2:]):
        sys.exit(0)
    runs = sorted(h * 60 + m for h in field(f[1], 0, 23) for m in field(f[0], 0, 59))
    gaps = [b - a for a, b in zip(runs, runs[1:])] + [runs[0] + 1440 - runs[-1]]
    print(fmt(max(gaps)))
except (ValueError, IndexError):
    pass
' "$1" 2>/dev/null || true
}

# Sets _TLA_SWEEP_IV (the sweep interval for the pod and the CronJob stamp) for
# <schedule>, and warns on stderr when the engine's timing would be wrong.
_tla_sweep_interval() {   # <schedule>
    local gap conf="${TLA_SWEEP_INTERVAL:-}"
    gap="$(_tla_schedule_gap "$1")"
    typeset -g _TLA_SWEEP_IV="${gap:-${conf}}"
    if [[ -z "${gap}" ]]; then
        echo "[WARN] Can't tell how often '$1' runs: the engine's 'at the next sweep' messages and checks assume ${conf:-15m} (TLA_SWEEP_INTERVAL). Set TLA_SWEEP_INTERVAL in the config to the longest gap between runs." >&2
    elif [[ -n "${conf}" && "${conf}" != "${gap}" ]]; then
        echo "[WARN] TLA_SWEEP_INTERVAL is ${conf}, but '$1' runs every ${gap} at most: the local commands keep using ${conf}. Set it to ${gap} in the config, or drop it (the commands then read ${gap} from the CronJob)." >&2
    fi
    return 0
}

# Looks up what the objects depend on, in this shell (not a command
# substitution, so the caller sees it): _TLA_HTPW_SECRETS / _TLA_HTPW (the
# htpasswd secret names, the first one) and _TLA_SWH_NAMESPACES / _TLA_SWH_NS.
_tla_resolve() {
    local -a reply
    _tla_htpasswd_secrets; typeset -ga _TLA_HTPW_SECRETS=("${reply[@]}")
    _tla_swh_namespaces;   typeset -ga _TLA_SWH_NAMESPACES=("${reply[@]}")
    typeset -g _TLA_HTPW="${_TLA_HTPW_SECRETS[1]}"
    typeset -g _TLA_SWH_NS="${_TLA_SWH_NAMESPACES[1]:-}"
}

# Everything but the ConfigMap, as YAML. Needs _tla_resolve first.
_tla_watcher_objects_yaml() {   # <schedule> <workspace delete: true|false>
    local schedule="$1" ws_delete="${2:-true}" ns ns_verbs htpw_names="" name
    for name in "${_TLA_HTPW_SECRETS[@]}"; do
        htpw_names+="${htpw_names:+, }$(_tla_yq "${name}")"
    done
    ns_verbs="get, list, delete"
    [[ "${ws_delete}" == true ]] || ns_verbs="get, list"
    # Built first, so a failure stops here instead of leaving an empty pod spec.
    local pod annotations=""
    _tla_sweep_interval "${schedule}"
    [[ -n "${_TLA_SWEEP_IV}" ]] && annotations="
  annotations: {${TLA_WATCHER_INTERVAL_KEY}: $(_tla_yq "${_TLA_SWEEP_IV}")}"
    pod="$(_tla_pod_spec 10 sweep --mode pod --namespace "${TLA_WATCHER_NS}")" || return 1

    cat <<EOF
apiVersion: v1
kind: Namespace
metadata:
  name: ${TLA_WATCHER_NS}
  labels: {time-limited-access.ibm-install-scripts/namespace: "true"}
---
apiVersion: v1
kind: ServiceAccount
metadata:
  name: ${TLA_WATCHER_NAME}
  namespace: ${TLA_WATCHER_NS}
  labels: {${TLA_WATCHER_LABEL}: sweeper}
---
# Removal only: no bind, escalate or impersonate, no create anywhere outside its
# own namespace. 'get' sits next to 'list' only where list already shows the
# same objects.
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRole
metadata:
  name: ${TLA_WATCHER_NAME}
  labels: {${TLA_WATCHER_LABEL}: sweeper}
rules:
  # Take users out of groups (update), and delete an expired group record's group
  # (delete; the group's admission policy, workspace and members follow it).
  # update can also add members: see the blast-radius note.
  - apiGroups: [user.openshift.io]
    resources: [groups]
    verbs: [get, list, update, delete]
  # Delete expired users and their identities.
  - apiGroups: [user.openshift.io]
    resources: [users, identities]
    verbs: [get, list, delete]
  # End console and oc sessions now instead of when the token expires.
  - apiGroups: [oauth.openshift.io]
    resources: [oauthaccesstokens]
    verbs: [list, delete]
  # Remove a subject's role bindings (all namespaces) and cluster role bindings.
  # No update: taking a user out of a binding shared with other subjects would
  # need it (and RBAC's escalation check), so such bindings stay pending until
  # 'manage_time_limited_access.sh sweep' runs locally as a cluster-admin.
  - apiGroups: [rbac.authorization.k8s.io]
    resources: [rolebindings, clusterrolebindings]
    verbs: [get, list, delete]
  # A deleted guest group's ValidatingAdmissionPolicy and its binding.
  - apiGroups: [admissionregistration.k8s.io]
    resources: [validatingadmissionpolicies, validatingadmissionpolicybindings]
    verbs: [get, list, delete]
  # delete is here only for a group record with --delete-workspace: deleting the
  # group then deletes its workspace namespace. install-watcher
  # --no-workspace-delete leaves it out (such records then stay pending until
  # 'manage_time_limited_access.sh delete <group> --now' runs locally).
  - apiGroups: [""]
    resources: [namespaces]
    verbs: [${ns_verbs}]
  # Which htpasswd identity provider is in use (read only).
  - apiGroups: [config.openshift.io]
    resources: [oauths]
    resourceNames: [cluster]
    verbs: [get]
  # Is Software Hub installed, and in which namespace (read only; the adapter
  # runs 'oc get zenservice -A').
  - apiGroups: [zen.cpd.ibm.com]
    resources: [zenservices]
    verbs: [get, list]
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: ${TLA_WATCHER_NAME}
  labels: {${TLA_WATCHER_LABEL}: sweeper}
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: ${TLA_WATCHER_NAME}
subjects:
  - kind: ServiceAccount
    name: ${TLA_WATCHER_NAME}
    namespace: ${TLA_WATCHER_NS}
EOF
    # Its own namespace: the records (ConfigMaps) and held logins (Secret).
    _tla_role_yaml "${TLA_WATCHER_NS}" "  - apiGroups: [\"\"]
    resources: [configmaps, secrets]
    verbs: [get, list, watch, create, update, patch, delete]"
    # The htpasswd secret only, for lock-login and delete.
    _tla_role_yaml openshift-config "  - apiGroups: [\"\"]
    resources: [secrets]
    resourceNames: [${htpw_names}]
    verbs: [get, update, patch]"
    # The Software Hub admin sign-in, read only.
    for ns in "${_TLA_SWH_NAMESPACES[@]}"; do
        _tla_role_yaml "${ns}" "  - apiGroups: [\"\"]
    resources: [secrets]
    resourceNames: [${TLA_SWH_SECRET}]
    verbs: [get]"
    done

    cat <<EOF
---
apiVersion: batch/v1
kind: CronJob
metadata:
  name: ${TLA_WATCHER_NAME}
  namespace: ${TLA_WATCHER_NS}
  labels: {${TLA_WATCHER_LABEL}: sweeper}${annotations}
spec:
  schedule: $(_tla_yq "${schedule}")
  concurrencyPolicy: Forbid
  startingDeadlineSeconds: 3600
  successfulJobsHistoryLimit: 3
  failedJobsHistoryLimit: 3
  jobTemplate:
    metadata:
      labels: {${TLA_WATCHER_LABEL}: sweeper}
    spec:
      ttlSecondsAfterFinished: 86400
      backoffLimit: 0
      # A hung sweep is stopped (job Failed, reason DeadlineExceeded) instead of
      # holding off every later run (concurrencyPolicy Forbid).
      activeDeadlineSeconds: ${TLA_WATCHER_DEADLINE}
      template:
        metadata:
          labels: {${TLA_WATCHER_LABEL}: sweeper}
        spec:
${pod}
EOF
}

tla_watcher_render() {   # <schedule> [workspace delete: true|false]
    _tla_resolve
    _tla_watcher_objects_yaml "${1:-${TLA_WATCHER_DEFAULT_SCHEDULE}}" "${2:-true}" || return 1
    print -r -- "---"
    _tla_configmap_json
}

_tla_blast_radius_note() {
    cat <<EOF
[INFO] What the watcher's ServiceAccount (${TLA_WATCHER_NS}/${TLA_WATCHER_NAME}) can do:
[INFO]   It only takes access away: no bind, escalate or impersonate. But 'update' on
[INFO]   groups also lets it ADD members, for example to a group bound to cluster-admin,
[INFO]   and 'delete' on every group, role binding, cluster role binding, user and
[INFO]   identity (and namespace, unless --no-workspace-delete) is powerful. The engine only
[INFO]   touches subjects named in records.
[INFO]   Keep ${TLA_WATCHER_NS} reachable by cluster-admins only: whoever can edit the
[INFO]   CronJob or the ${TLA_WATCHER_NAME}-script ConfigMap holds that power.
EOF
}

# The Concert adapter's sign-in for the pod (tla_concert.py): when this cluster
# has a Concert Hub, the Secret tla-concert-keycloak in the watcher namespace
# gets only the Hub Keycloak admin sign-in, namespace, URL and realm, so the
# sweeper never reads the Hub's app-cfg-oob-secret (it also holds database
# passwords). Written by the same code the engine runs on each local 'set'.
_tla_concert_secret() {
    "${TLA_PYTHON:-python3}" -I - "${TLA_WATCHER_ENGINE_DIR}" <<'PY'
import sys
sys.path.insert(0, sys.argv[1])
import tla_adapters, tla_concert, tla_kube
ctx = tla_adapters.Context(tla_kube.Kube(), mode="local")
info = tla_concert.where(ctx)
if info is None:
    print("[INFO] No Concert Hub found (no secret %s in TLA_CONCERT_NAMESPACE / PROJECT_CONCERT_HUB / %s): "
          "the sweeper leaves Concert out." % (tla_concert.HUB_SECRET, tla_concert.DEFAULT_NAMESPACE))
    sys.exit(0)
tla_concert.sync_pod_secret(ctx, info)
print("[INFO] Concert Hub in %s: Keycloak sign-in for the sweeper in secret %s/%s (realm %s)"
      % (info["namespace"], ctx.namespace, tla_concert.POD_SECRET, info["realm"]))
PY
}

# Usage: tla_watcher_install [--schedule CRON] [--print] [--dry-run] [--no-workspace-delete]
tla_watcher_install() {
    local schedule="${TLA_WATCHER_DEFAULT_SCHEDULE}" print_only=false dry_run=false ws_delete=true
    local objects cm_json
    local -a dry
    while (( $# )); do
        case "$1" in
            --schedule)            schedule="${2:?--schedule needs a cron expression}"; shift 2 ;;
            --schedule=*)          schedule="${1#--schedule=}"; shift ;;
            --print)               print_only=true; shift ;;
            --dry-run)             dry_run=true; shift ;;
            --no-workspace-delete) ws_delete=false; shift ;;
            *) echo "[ERROR] install-watcher: unknown option $1" >&2; return 2 ;;
        esac
    done
    # Five fields, or a macro such as @hourly.
    if [[ "${schedule}" != @* && ${#${=schedule}} -ne 5 ]]; then
        echo "[ERROR] --schedule needs five cron fields (e.g. '*/15 * * * *'), got: ${schedule}" >&2
        return 2
    fi

    if [[ "${print_only}" == true ]]; then
        tla_watcher_render "${schedule}" "${ws_delete}"
        return 0
    fi

    _tla_resolve
    objects="$(_tla_watcher_objects_yaml "${schedule}" "${ws_delete}")" || return 1
    cm_json="$(_tla_configmap_json)" || return 1
    # Again in this shell (the objects were built in a subshell), warnings already shown.
    _tla_sweep_interval "${schedule}" 2>/dev/null
    echo "[INFO] Watcher namespace: ${TLA_WATCHER_NS}, schedule '${schedule}', image $(cluster_fix_image)"
    echo "[INFO] htpasswd secret(s) in openshift-config it may change: ${(j:, :)_TLA_HTPW_SECRETS}"
    if ! oc -n openshift-config get secret "${_TLA_HTPW}" -o name >/dev/null 2>&1; then
        echo "[INFO] No secret ${_TLA_HTPW} in openshift-config: lock-login and htpasswd removal are skipped until it exists (the Role is scoped to that name anyway)."
    fi
    if (( ${#_TLA_SWH_NAMESPACES} )); then
        echo "[INFO] Software Hub namespace(s): ${(j:, :)_TLA_SWH_NAMESPACES} (sign-in secret ${TLA_SWH_SECRET}, read only)"
    else
        echo "[WARN] No Software Hub found (no ZenService, PROJECT_CPD_INST_OPERANDS unset or missing): the sweeper handles OpenShift only. Re-run install-watcher after installing Software Hub." >&2
    fi

    if [[ "${dry_run}" == true ]]; then
        if ! oc get namespace "${TLA_WATCHER_NS}" -o name >/dev/null 2>&1; then
            echo "[INFO] Dry run: namespace ${TLA_WATCHER_NS} does not exist yet, so the server can't check the objects in it. Use --print to see them."
            print -r -- "${objects}" | oc apply --dry-run=client -f -
            return 0
        fi
        dry=(--dry-run=server)
        echo "[INFO] Dry run: validated on the server, nothing changes."
    fi
    print -r -- "${objects}" | oc apply "${dry[@]}" -f -
    print -r -- "${cm_json}" | oc apply --server-side --force-conflicts --field-manager=tla-install-watcher "${dry[@]}" -f -
    if [[ "${dry_run}" != true ]]; then
        _tla_concert_secret || echo "[WARN] Could not write the Concert sign-in for the sweeper; Concert users stay pending until a local run writes it." >&2
    fi
    _tla_blast_radius_note
    if [[ "${dry_run}" != true ]]; then
        echo "[INFO] Watcher installed. It runs '${schedule}'; an expiry can be late by up to one interval${_TLA_SWEEP_IV:+ (${_TLA_SWEEP_IV})}."
        echo "[INFO] Check it with: manage_time_limited_access.sh watcher-status [--dry-sweep]"
        echo "[INFO] A new htpasswd identity provider or Software Hub later needs install-watcher again."
    fi
}

# The local copy of the records (manage_time_limited_access.sh exports
# TLA_LOCAL_MIRROR_DIR; the same default as ocp_utils_helpers.sh tla_mirror_dir).
_tla_mirror_dir() {
    print -r -- "${TLA_LOCAL_MIRROR_DIR:-${CONFIGS_ROOT:-${TLA_WATCHER_REPO_ROOT}/configs}/openshift_config/time_limited_access}"
}

# Usage: tla_watcher_uninstall [--purge-records] [--yes] [--dry-run]
# --purge-records also removes the local copy of the records (tla-*.json in
# _tla_mirror_dir): once a later 'set' makes the namespace again, the shell hooks
# would read those copies as records the watcher acted on, and treat users whose
# old end date has passed as deleted.
tla_watcher_uninstall() {
    local purge=false yes=false answer mirror
    local -a dry copies
    while (( $# )); do
        case "$1" in
            --purge-records) purge=true; shift ;;
            --yes)           yes=true; shift ;;
            --dry-run)       dry=(--dry-run=server); shift ;;
            *) echo "[ERROR] uninstall-watcher: unknown option $1" >&2; return 2 ;;
        esac
    done
    if [[ "${purge}" == true && "${yes}" != true ]]; then
        if [[ ! -t 0 || ! -t 1 ]]; then
            echo "[ERROR] --purge-records deletes namespace ${TLA_WATCHER_NS} with every record and held login, and the local copy of the records; add --yes to confirm." >&2
            return 1
        fi
        echo "[WARN] --purge-records deletes namespace ${TLA_WATCHER_NS} with every record and the local copy in $(_tla_mirror_dir)."
        echo "[WARN] A record holds the only snapshot of what a deactivated user or group had, and the held htpasswd"
        echo "[WARN] line of a lock-login user: no deactivated subject can be reactivated afterwards. Reactivate the"
        echo "[WARN] ones to keep first. Time limits stop: nothing is deactivated or deleted any more."
        printf '%s' "Type purge to continue (anything else cancels): "
        read -r answer || answer=""
        [[ "${answer}" == purge ]] || { echo "[INFO] Cancelled: nothing was removed."; return 1; }
    fi
    echo "[INFO] Removing the watcher (CronJob, jobs, ServiceAccount, roles, engine ConfigMap, Concert sign-in copy)"
    # Records carry another label, so they stay.
    oc -n "${TLA_WATCHER_NS}" delete cronjob,job,configmap,serviceaccount,secret \
        -l "${TLA_WATCHER_LABEL}=sweeper" --ignore-not-found "${dry[@]}"
    oc delete role,rolebinding -A -l "${TLA_WATCHER_LABEL}=sweeper" --ignore-not-found "${dry[@]}"
    oc delete clusterrole,clusterrolebinding -l "${TLA_WATCHER_LABEL}=sweeper" --ignore-not-found "${dry[@]}"
    if [[ "${purge}" == true ]]; then
        echo "[INFO] Deleting namespace ${TLA_WATCHER_NS} with every record (--purge-records)"
        oc delete namespace "${TLA_WATCHER_NS}" --ignore-not-found --wait=false "${dry[@]}"
        mirror="$(_tla_mirror_dir)"
        copies=("${mirror}"/tla-*.json(N) "${mirror}"/tla-*.json.tmp(N))
        if (( ! ${#copies} )); then
            echo "[INFO] No local copy of the records in ${mirror}"
        elif (( ${#dry} )); then
            echo "[INFO] Dry run: would remove ${#copies} local record copies from ${mirror}"
        else
            rm -f -- "${copies[@]}"
            echo "[INFO] Removed ${#copies} local record copies from ${mirror}, so no later run takes them for records the watcher acted on"
        fi
    else
        echo "[INFO] Kept namespace ${TLA_WATCHER_NS} and its records: nothing expires until install-watcher runs again"
        echo "[INFO] (or 'manage_time_limited_access.sh sweep' runs here). --purge-records removes them too."
    fi
}

# The newest job of the watcher (CronJob runs and dry sweeps), or nothing.
_tla_last_job() {
    oc -n "${TLA_WATCHER_NS}" get jobs -l "${TLA_WATCHER_LABEL}=sweeper" \
        --sort-by=.metadata.creationTimestamp -o name 2>/dev/null | tail -n 1
}

# A one-off dry sweep in the cluster, as the watcher's ServiceAccount: shows that
# its permissions are enough without changing anything.
_tla_dry_sweep() {
    local job="${TLA_WATCHER_NAME}-dry-$(date +%s)" waited=0 st=""
    local pod
    _tla_resolve
    pod="$(_tla_pod_spec 6 sweep --mode pod --namespace "${TLA_WATCHER_NS}" --dry-run)" || return 1
    echo "[INFO] Running a dry sweep in the cluster: job ${job}"
    oc apply -f - <<EOF
apiVersion: batch/v1
kind: Job
metadata:
  name: ${job}
  namespace: ${TLA_WATCHER_NS}
  labels: {${TLA_WATCHER_LABEL}: sweeper}
spec:
  ttlSecondsAfterFinished: 3600
  backoffLimit: 0
  activeDeadlineSeconds: ${TLA_WATCHER_DEADLINE}
  template:
    metadata:
      labels: {${TLA_WATCHER_LABEL}: sweeper}
    spec:
${pod}
EOF
    while (( waited < 300 )); do
        st="$(oc -n "${TLA_WATCHER_NS}" get job "${job}" -o jsonpath='{.status.succeeded}/{.status.failed}' 2>/dev/null || true)"
        [[ "${st}" == 1/* || "${st}" == */1 ]] && break
        (( waited % 30 == 0 )) && echo "[INFO] waiting for ${job} (${waited}s of 300s)"
        sleep 5; waited=$(( waited + 5 ))
    done
    oc -n "${TLA_WATCHER_NS}" logs "job/${job}" --tail=200 2>&1 || true
    case "${st}" in
        1/*) echo "[INFO] Dry sweep finished: nothing was changed." ;;
        */1) echo "[WARN] Dry sweep failed (exit 3 means some step is pending; see the log above)." >&2; return 1 ;;
        *)   echo "[WARN] Dry sweep still running after 300s: oc -n ${TLA_WATCHER_NS} logs -f job/${job}" >&2; return 1 ;;
    esac
}

# Compares the engine ConfigMap's stamp with this checkout's (_tla_engine_stamp):
# after a git pull the CronJob keeps running the old engine and permissions until
# install-watcher runs again.
_tla_status_stamp() {
    local deployed here
    deployed="$(oc -n "${TLA_WATCHER_NS}" get configmap "${TLA_WATCHER_NAME}-script" --ignore-not-found \
        -o jsonpath='{.metadata.name}|{.metadata.annotations.time-limited-access\.ibm-install-scripts/engine-sha256}' 2>/dev/null || true)"
    here="$(_tla_engine_stamp || true)"
    if [[ -z "${deployed}" ]]; then
        echo "[WARN] The engine ConfigMap ${TLA_WATCHER_NAME}-script is missing: every run fails. Re-run install-watcher." >&2
    elif [[ -z "${deployed#*|}" ]]; then
        echo "       engine:        not stamped"
        echo "[WARN] The watcher was installed by an older version (no engine stamp), so it may run an older engine" >&2
        echo "[WARN] and permissions than this checkout. Re-run install-watcher to update it." >&2
    elif [[ -z "${here}" ]]; then
        echo "       engine:        ${${deployed#*|}[1,12]} (could not compute this checkout's stamp to compare)"
    elif [[ "${deployed#*|}" != "${here}" ]]; then
        echo "       engine:        ${${deployed#*|}[1,12]}, this checkout ${here[1,12]}"
        echo "[WARN] The watcher runs other code than this checkout (engine, permissions or pod differ): records written" >&2
        echo "[WARN] here may be handled the old way. Re-run install-watcher to update it." >&2
    else
        echo "       engine:        ${here[1,12]} (same as this checkout)"
    fi
}

# Usage: tla_watcher_status [--dry-sweep]
tla_watcher_status() {
    local dry_sweep=false info last states
    while (( $# )); do
        case "$1" in
            --dry-sweep) dry_sweep=true; shift ;;
            *) echo "[ERROR] watcher-status: unknown option $1" >&2; return 2 ;;
        esac
    done
    info="$(oc -n "${TLA_WATCHER_NS}" get cronjob "${TLA_WATCHER_NAME}" --ignore-not-found \
        -o jsonpath='{.spec.schedule}|{.spec.suspend}|{.status.lastScheduleTime}|{.status.lastSuccessfulTime}|{.metadata.annotations.time-limited-access\.ibm-install-scripts/sweep-interval}' 2>/dev/null || true)"
    if [[ -z "${info}" ]]; then
        echo "[INFO] The watcher is not installed (no CronJob ${TLA_WATCHER_NS}/${TLA_WATCHER_NAME}). Install it with: manage_time_limited_access.sh install-watcher"
    else
        local -a f=("${(@s:|:)info}")
        echo "[INFO] Watcher ${TLA_WATCHER_NS}/${TLA_WATCHER_NAME}"
        local suspended=""
        [[ "${f[2]:-}" == true ]] && suspended=" (suspended)"
        echo "       schedule:      ${f[1]}${suspended}"
        echo "       last run:      ${f[3]:-never}"
        echo "       last success:  ${f[4]:-never}"
        echo "       interval:      ${f[5]:-not stamped (the engine assumes ${TLA_SWEEP_INTERVAL:-15m}; re-run install-watcher)}"
        _tla_status_stamp
    fi
    # -L adds the state label as the last column.
    states="$(oc -n "${TLA_WATCHER_NS}" get configmaps -l "${TLA_WATCHER_RECORD_LABEL}=true" \
        -L time-limited-access.ibm-install-scripts/state --no-headers 2>/dev/null | awk '{print $NF}' || true)"
    if [[ -n "${states}" ]]; then
        echo "       records:       $(print -r -- "${states}" | sort | uniq -c | awk '{printf "%s%s %s", (NR > 1 ? ", " : ""), $1, $2}')"
    else
        echo "       records:       none"
    fi
    last="$(_tla_last_job)"
    if [[ -n "${last}" ]]; then
        local log job_st
        local -a js
        log="$(oc -n "${TLA_WATCHER_NS}" logs "${last}" --tail=400 2>&1 || true)"
        echo "[INFO] Last job ${last#*/}, log tail:"
        print -r -- "${log}" | tail -n 30 | sed 's/^/       /' || true
        job_st="$(oc -n "${TLA_WATCHER_NS}" get "${last}" \
            -o jsonpath='{.status.failed}|{.status.conditions[?(@.type=="Failed")].reason}' 2>/dev/null || true)"
        js=("${(@s:|:)job_st}")
        if [[ "${js[1]:-0}" == <1-> || -n "${js[2]:-}" ]]; then
            echo "[WARN] The last job ended Failed${js[2]:+ (${js[2]})}." >&2
            if [[ "${js[2]:-}" == DeadlineExceeded ]]; then
                echo "[WARN] It was stopped after ${TLA_WATCHER_DEADLINE}s; the next run starts over where it left off." >&2
            fi
            if [[ "${log}" == *"kept pending"* ]]; then
                echo "[WARN] Exit 3: some steps were kept pending. Shared role bindings (bindings with other" >&2
                echo "[WARN] subjects too) can't be changed by the sweeper on purpose: run" >&2
                echo "[WARN]   manage_time_limited_access.sh sweep" >&2
                echo "[WARN] here as a cluster-admin to finish them. Other pending steps (for example Software" >&2
                echo "[WARN] Hub not answering) are retried at the next run. 'show <name>' lists a record's pending steps." >&2
            fi
        fi
    elif [[ -n "${info}" ]]; then
        echo "[INFO] No job yet (or the last ones were cleaned up)."
    fi
    if [[ "${dry_sweep}" == true ]]; then
        [[ -n "${info}" ]] || { echo "[ERROR] --dry-sweep needs the watcher installed." >&2; return 1; }
        _tla_dry_sweep
    fi
}
