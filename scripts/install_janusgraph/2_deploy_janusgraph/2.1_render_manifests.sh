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
Render the JanusGraph configuration and manifests into
configs/<cluster>/janusgraph_config/rendered/<name>/ (private, mode 0600): the three
config files, the config Secret, Deployment, Service, PodDisruptionBudget (2+ replicas),
Lucene PVC, Route and the template-only graph properties. Passwords are read from the
Secrets (placeholders in a dry run). Nothing is applied to the cluster.

  2.1_render_manifests.sh [--backend wxd|mc|external] [--dry-run]
USAGE
}
jg_parse_args "$@"
for _a in "${JG_ARGS[@]}"; do case "${_a}" in -h|--help) usage; exit 0 ;; *) usage >&2; jg_die "Unknown option: ${_a}" ;; esac; done

eval "${OC_LOGIN}"
jg_load_target
jg_export_passwords
jg_rendered_dir; OUT="${REPLY}"
T="${JG_TEMPLATES}"

jg_render "${T}/configmgmt.properties.j2"     "${OUT}/configmgmt.properties"
jg_render "${T}/credentials.properties.j2"    "${OUT}/credentials.properties"
jg_render "${T}/janusgraph-server.yaml.j2"    "${OUT}/janusgraph-server.yaml"
jg_render "${T}/template-extra.properties.j2" "${OUT}/template-extra.properties"
export JG_CONFIGMGMT_PROPERTIES="$(<"${OUT}/configmgmt.properties")"
export JG_CREDENTIALS_PROPERTIES="$(<"${OUT}/credentials.properties")"
export JG_SERVER_YAML="$(<"${OUT}/janusgraph-server.yaml")"
jg_render "${T}/k8s/secret-config.yaml.j2"    "${OUT}/secret-config.yaml"
unset JG_CONFIGMGMT_PROPERTIES JG_CREDENTIALS_PROPERTIES JG_SERVER_YAML
for f in deployment service pdb route; do jg_render "${T}/k8s/${f}.yaml.j2" "${OUT}/${f}.yaml"; done
if [[ "${JANUSGRAPH_INDEX_BACKEND}" == lucene ]]; then
    jg_render "${T}/k8s/pvc-lucene.yaml.j2" "${OUT}/pvc-lucene.yaml"
else
    rm -f "${OUT}/pvc-lucene.yaml"
fi
unset JG_CQL_PASSWORD JG_GREMLIN_PASSWORD JG_HMAC_SECRET
jg_info "Rendered into ${OUT#${_CP4D_REPO_ROOT}/}:"
ls -1 "${OUT}" | sed 's/^/    /'
