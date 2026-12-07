#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

SECONDS=0
trap '(( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
# --- Config target: only configs/janusgraph_config/janusgraph_vars.sh is in scope ---
export ENV_TARGET="${ENV_TARGET:-janusgraph}"
# --- Universal env load: walk up to repo root (env_bootstrap.sh), source it once ---
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; source "${_b}/env_bootstrap.sh"; unset _b
source "${_CP4D_REPO_ROOT}/src/helpers/janusgraph_helpers.sh"
jg_require_config


usage() {
    cat <<'USAGE'
Apply the rendered JanusGraph manifests (run 2.1 first): config Secret, PVC (Lucene),
Deployment, Service and PodDisruptionBudget (2+ replicas), after a server-side dry run.
Waits for the rollout with progress. When the config Secret changed on an existing
deployment, the pods are restarted (the server reads its config only at start) and stale
graph instances are closed afterwards.

  2.2_deploy_janusgraph.sh [--timeout SECONDS] [--backend wxd|mc|external] [--dry-run]

  --dry-run   server-side dry run of every manifest, nothing applied
USAGE
}
TIMEOUT="${JANUSGRAPH_DEPLOY_TIMEOUT:-600}"
jg_parse_args "$@"
set -- "${JG_ARGS[@]}"
while (( $# )); do
    case "$1" in
        --timeout) TIMEOUT="${2:?--timeout needs seconds}"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) usage >&2; jg_die "Unknown option: $1" ;;
    esac
done

eval "${OC_LOGIN}"
jg_defaults
jg_rendered_dir; OUT="${REPLY}"
[[ -f "${OUT}/secret-config.yaml" && -f "${OUT}/deployment.yaml" ]] || jg_die "Nothing rendered in ${OUT} - run 2.1_render_manifests.sh first."
jg_effective_replicas; REPLICAS="${REPLY}"

FILES=("${OUT}/secret-config.yaml")
[[ -f "${OUT}/pvc-lucene.yaml" ]] && FILES+=("${OUT}/pvc-lucene.yaml")
FILES+=("${OUT}/deployment.yaml" "${OUT}/service.yaml")
(( REPLICAS >= 2 )) && FILES+=("${OUT}/pdb.yaml")
oc get namespace "${JANUSGRAPH_NAMESPACE}" >/dev/null 2>&1 || ${JG_DRY_RUN} || jg_die "Namespace ${JANUSGRAPH_NAMESPACE} missing - run 2.0_prepare_namespace.sh."

if ${JG_DRY_RUN}; then
    for f in "${FILES[@]}"; do
        if oc get namespace "${JANUSGRAPH_NAMESPACE}" >/dev/null 2>&1; then
            oc apply --dry-run=server -f "${f}" >/dev/null || jg_die "The cluster rejects ${f:t}."
            jg_info "(dry run) ${f:t}: accepted by the API server"
        else
            jg_info "(dry run) ${f:t}: rendered (namespace ${JANUSGRAPH_NAMESPACE} does not exist yet, no server check)"
        fi
    done
    exit 0
fi

for f in "${FILES[@]}"; do oc apply --dry-run=server -f "${f}" >/dev/null || jg_die "The cluster rejects ${f:t} - nothing applied."; done
EXISTED=false; oc get deployment "${JANUSGRAPH_NAME}" -n "${JANUSGRAPH_NAMESPACE}" >/dev/null 2>&1 && EXISTED=true
BEFORE="$(oc get secret "${JANUSGRAPH_NAME}-config" -n "${JANUSGRAPH_NAMESPACE}" -o jsonpath='{.data}' 2>/dev/null | shasum -a 256 || true)"
i=0
for f in "${FILES[@]}"; do
    (( ++i )); oc apply -f "${f}" >/dev/null
    jg_info "Applied ${f:t} (${i}/${#FILES})"
done
AFTER="$(oc get secret "${JANUSGRAPH_NAME}-config" -n "${JANUSGRAPH_NAMESPACE}" -o jsonpath='{.data}' | shasum -a 256)"
RESTARTED=false
if ${EXISTED} && [[ "${BEFORE}" != "${AFTER}" ]]; then
    oc rollout restart "deployment/${JANUSGRAPH_NAME}" -n "${JANUSGRAPH_NAMESPACE}" >/dev/null
    RESTARTED=true
    jg_info "Config changed - rolling restart started"
fi
jg_wait_deployment "${TIMEOUT}"
if ${RESTARTED}; then
    jg_info "Closing stale graph instances"
    jg_close_stale >/dev/null || jg_warn "Could not close stale instances (the graphs may not exist yet)."
fi
