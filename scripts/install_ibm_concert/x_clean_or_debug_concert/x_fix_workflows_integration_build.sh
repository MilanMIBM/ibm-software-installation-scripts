#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi
# Re-exec under zsh if running under a different shell (e.g. bash)
if [ -z "${ZSH_VERSION:-}" ]; then exec /bin/zsh "$0" "$@"; fi

set -euo pipefail

SECONDS=0
trap '(( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
FIXES_DIR="${SCRIPT_DIR}/cluster_fixes"  # env_bootstrap.sh reassigns SCRIPT_DIR
# --- Config target: only configs/concert_config/concert_vars.sh is in scope ---
export ENV_TARGET="${ENV_TARGET:-concert}"
# --- Universal env load: walk up to repo root (env_bootstrap.sh), source it once ---
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; source "${_b}/env_bootstrap.sh"; unset _b
source "${_CP4D_REPO_ROOT}/src/helpers/concert_helpers.sh"
concert_require_config

# ==============================================================================
# Concert Workflows: integration build guard
# ------------------------------------------------------------------------------
# Fixes flows failing with
#   Cannot load module "<Integration>/...". Integration is currently being
#   processed and has not yet propagated to the worker or has internal problem.
# for any integration, and keeps it fixed for integrations imported later.
#
# Causes (Workflows 1.143.0 / Concert 3.1.0, seen on itz-7gcatt): a worker whose
# build download failed starts with an empty modules/ and never retries; a build
# that failed (object storage errors) is never retried; integrations imported
# while a build runs are left out of it. Details: cluster_fixes/fix_workflows_integration_build.py.
#
# Now:   compares every integration file in object storage with the stored build
#        (MD5), rebuilds when something is missing or outdated (with retries),
#        replaces workers with an empty / partial / outdated modules/ one at a
#        time, and adds a startupProbe to the worker Deployment that restarts a
#        worker whose modules/ stayed empty (rolls the workers once).
# Later: a CronJob (namespace cpd-cluster-fixes) repeats the check every 10
#        minutes and re-adds the startupProbe if an IBM upgrade dropped it.
#
#   ./x_fix_workflows_integration_build.sh                     check, repair, install the guard
#   ./x_fix_workflows_integration_build.sh --preview=true      report only, change nothing
#   ./x_fix_workflows_integration_build.sh --status=true       guard status + report only
#   ./x_fix_workflows_integration_build.sh --uninstall=true    remove CronJob, RBAC and startupProbe
#
#   --install-cronjob=true|false|auto  CronJob (default true; auto = only when something was found)
#   --schedule="<cron>"                CronJob schedule (default "*/10 * * * *")
#   --startup-probe=true|false         add the worker startupProbe (default true)
#   --restart-workers=true|false       replace broken worker pods (default true)
#   --rebuild=true|false               request a rebuild when the build is stale (default true)
#
# Replacing a worker stops the flows running on it; a worker with an empty
# modules/ can't run any flow that calls an integration, so nothing is lost there.
# Workers that only run an older build get 45 minutes to finish their flows and
# restart on their own before they are replaced.
# ==============================================================================

PREVIEW=false
STATUS=false
INSTALL_CRONJOB=true
SCHEDULE="*/10 * * * *"
STARTUP_PROBE=true
RESTART_WORKERS=true
REBUILD=true
UNINSTALL=false

for arg in "$@"; do
    case "${arg}" in
        --preview=*)          PREVIEW="${arg#--preview=}" ;;
        --status=*)           STATUS="${arg#--status=}" ;;
        --install-cronjob=*)  INSTALL_CRONJOB="${arg#--install-cronjob=}" ;;
        --schedule=*)         SCHEDULE="${arg#--schedule=}" ;;
        --startup-probe=*)    STARTUP_PROBE="${arg#--startup-probe=}" ;;
        --restart-workers=*)  RESTART_WORKERS="${arg#--restart-workers=}" ;;
        --rebuild=*)          REBUILD="${arg#--rebuild=}" ;;
        --uninstall=*)        UNINSTALL="${arg#--uninstall=}" ;;
        -h|--help)            sed -n '/^# Concert Workflows: integration build guard/,/^# =====/p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
        *) concert_die "Unknown option: ${arg} (see --help)" ;;
    esac
done

if ! concert_product_enabled workflows; then
    concert_info "Workflows is not selected in concert_vars.sh (CONCERT_INSTALL_WORKFLOWS) - nothing to do."
    exit 0
fi
NS="$(concert_product_namespace workflows)"
[[ -n "${NS}" ]] || concert_die "PROJECT_CONCERT_WORKFLOWS is not set."

FIX_NAME="concert-workflows-build-guard"
FIX_PY="${FIXES_DIR}/fix_workflows_integration_build.py"
STATE_CM="${FIX_NAME}-state"
source "${_CP4D_REPO_ROOT}/scripts/install_cloud_pak_for_data/x_clean_or_debug_cp4d/cluster_fixes/in_cluster_fix_helpers.zsh"

eval "${OC_LOGIN}"
concert_info "Target cluster: $(oc whoami --show-server 2>/dev/null || echo unknown)"
oc get namespace "${NS}" -o name >/dev/null 2>&1 || concert_die "Namespace ${NS} does not exist - is Workflows installed?"

py_args=(-n "${NS}")

if concert_is_true "${UNINSTALL}"; then
    oc -n "${CLUSTER_FIXES_NS}" delete cronjob,job,configmap,serviceaccount -l "${CLUSTER_FIXES_LABEL}=${FIX_NAME}" --ignore-not-found
    oc delete role,rolebinding -A -l "${CLUSTER_FIXES_LABEL}=${FIX_NAME}" --ignore-not-found
    python3 -I "${FIX_PY}" "${py_args[@]}" --startup-probe=remove
    concert_info "Guard removed. ${CLUSTER_FIXES_NS} is left in place (other fixes may use it)."
    exit 0
fi

if concert_is_true "${STATUS}"; then
    if oc -n "${CLUSTER_FIXES_NS}" get cronjob "${FIX_NAME}" -o name >/dev/null 2>&1; then
        concert_info "CronJob ${CLUSTER_FIXES_NS}/${FIX_NAME}: schedule '$(oc -n "${CLUSTER_FIXES_NS}" get cronjob "${FIX_NAME}" -o jsonpath='{.spec.schedule}')', last run $(oc -n "${CLUSTER_FIXES_NS}" get cronjob "${FIX_NAME}" -o jsonpath='{.status.lastScheduleTime}' 2>/dev/null || echo never), last success $(oc -n "${CLUSTER_FIXES_NS}" get cronjob "${FIX_NAME}" -o jsonpath='{.status.lastSuccessfulTime}' 2>/dev/null || echo never)"
        oc -n "${CLUSTER_FIXES_NS}" get jobs -l "${CLUSTER_FIXES_LABEL}=${FIX_NAME}" --sort-by=.metadata.creationTimestamp 2>/dev/null | tail -4 || true
    else
        concert_warn "CronJob ${CLUSTER_FIXES_NS}/${FIX_NAME} is not installed."
    fi
    PREVIEW=true
fi

# --- Check and repair now
concert_is_true "${PREVIEW}" && py_args+=(--preview)
concert_is_true "${STARTUP_PROBE}" && py_args+=(--startup-probe=ensure)
concert_is_true "${RESTART_WORKERS}" || py_args+=(--no-restart-workers)
concert_is_true "${REBUILD}" || py_args+=(--no-rebuild)
fix_rc=0
output=$(python3 -I "${FIX_PY}" "${py_args[@]}" 2>&1 | tee /dev/stderr) || fix_rc=$?
issue_found=false
grep -qE '^\[(FOUND|ERROR)\]' <<< "${output}" && issue_found=true

# --- Keep it fixed
if concert_is_true "${STATUS}"; then
    exit ${fix_rc}
fi
if [[ "${INSTALL_CRONJOB}" == "false" ]] || [[ "${INSTALL_CRONJOB}" == "auto" && "${issue_found}" == "false" ]]; then
    concert_info "CronJob not installed (--install-cronjob=${INSTALL_CRONJOB}, issue found: ${issue_found})"
    exit ${fix_rc}
fi

# One CronJob run stays inside activeDeadlineSeconds: 2 rebuild attempts; the next run carries on.
cron_args=(-n "${NS}" --state-configmap "${CLUSTER_FIXES_NS}/${STATE_CM}" --no-wait-quiet --rebuild-attempts=2)
concert_is_true "${STARTUP_PROBE}" && cron_args+=(--startup-probe=ensure)
concert_is_true "${RESTART_WORKERS}" || cron_args+=(--no-restart-workers)
concert_is_true "${REBUILD}" || cron_args+=(--no-rebuild)

if concert_is_true "${PREVIEW}"; then
    concert_info "[PREVIEW] would install CronJob ${CLUSTER_FIXES_NS}/${FIX_NAME} ('${SCHEDULE}') with pod exec/delete and Deployment patch rights in ${NS}"
    exit ${fix_rc}
fi

concert_info "Installing CronJob ${CLUSTER_FIXES_NS}/${FIX_NAME} ('${SCHEDULE}') for ${NS}"
cluster_fix_base "${FIX_NAME}" "${FIX_PY}"
# State: fingerprints of builds already verified, so unchanged builds skip the archive scan.
# Created here so the CronJob only needs get/patch on this one ConfigMap.
oc -n "${CLUSTER_FIXES_NS}" get configmap "${STATE_CM}" -o name >/dev/null 2>&1 \
    || oc -n "${CLUSTER_FIXES_NS}" create configmap "${STATE_CM}" --from-literal=verified='{}' >/dev/null
oc -n "${CLUSTER_FIXES_NS}" label configmap "${STATE_CM}" "${CLUSTER_FIXES_LABEL}=${FIX_NAME}" --overwrite >/dev/null

# Pod names change on every rollout, so exec can't be limited to named pods; it is
# limited to the Workflows namespace. The checks run inside the builder pod with
# its own storage settings; no object-storage credential is copied out.
cluster_fix_role "${FIX_NAME}" "${NS}" '- apiGroups: [""]
  resources: ["pods"]
  verbs: ["get", "list", "delete"]
- apiGroups: [""]
  resources: ["pods/log"]
  verbs: ["get"]
- apiGroups: [""]
  resources: ["pods/exec"]
  verbs: ["create", "get"]
- apiGroups: ["apps"]
  resources: ["deployments"]
  verbs: ["get", "list", "patch"]
- apiGroups: ["apps"]
  resources: ["replicasets"]
  verbs: ["get", "list"]' >/dev/null
cluster_fix_role "${FIX_NAME}" "${CLUSTER_FIXES_NS}" "- apiGroups: [\"\"]
  resources: [\"configmaps\"]
  resourceNames: [\"${STATE_CM}\"]
  verbs: [\"get\", \"patch\"]" >/dev/null

CLUSTER_FIX_RESTART_POLICY=Never
# cluster_fix_pod_spec's padding expansion trips 'set -u' (same workaround as the
# time-limited-access watcher); render it first so a failure stops the script.
_pod_spec() { setopt localoptions unset pipefail; cluster_fix_pod_spec "$@"; }
POD_SPEC="$(_pod_spec 10 "${FIX_NAME}" "${FIX_PY}" "${cron_args[@]}")"
[[ "${POD_SPEC}" == *"containers:"* ]] || concert_die "Could not render the CronJob pod spec."
oc apply -f - <<EOF
apiVersion: batch/v1
kind: CronJob
metadata:
  name: ${FIX_NAME}
  namespace: ${CLUSTER_FIXES_NS}
  labels: {${CLUSTER_FIXES_LABEL}: ${FIX_NAME}}
spec:
  schedule: "${SCHEDULE}"
  concurrencyPolicy: Forbid
  successfulJobsHistoryLimit: 1
  failedJobsHistoryLimit: 3
  jobTemplate:
    metadata:
      labels: {${CLUSTER_FIXES_LABEL}: ${FIX_NAME}}
    spec:
      backoffLimit: 0
      activeDeadlineSeconds: 3000
      template:
        metadata:
          labels: {${CLUSTER_FIXES_LABEL}: ${FIX_NAME}}
        spec:
${POD_SPEC}
EOF
concert_info "Guard installed. Run it now: oc -n ${CLUSTER_FIXES_NS} create job --from=cronjob/${FIX_NAME} ${FIX_NAME}-manual"
concert_info "Status: $0 --status=true    Remove: $0 --uninstall=true"
exit ${fix_rc}
