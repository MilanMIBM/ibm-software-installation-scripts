#!/bin/zsh
# Segment 0 hook: janusgraph (contract: _template.sh)
#   prefill  from configs/janusgraph_config/janusgraph_vars.sh: the JanusGraph
#            version to mirror (JANUSGRAPH_VERSION, else the catalog default)
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done
if [[ -n "${PREG_NO_ENV:-}" ]]; then export _CP4D_REPO_ROOT="${_b}"; else source "${_b}/env_bootstrap.sh"; fi; unset _b
source "${_CP4D_REPO_ROOT}/src/helpers/private_registry_helpers.sh"

case "${1:-}" in
    components)
        cat >&3 <<'EOT'
component	janusgraph	JanusGraph server image (docker.io/janusgraph/janusgraph, pinned by digest in version_catalog.json)
EOT
        ;;
    prefill)
        [[ -n "${PREG_NO_ENV:-}" ]] && exit 0
        ver="${JANUSGRAPH_VERSION:-}"
        [[ -n "${ver}" ]] || ver="$(preg_python -c 'import json,sys; print(json.load(open(sys.argv[1]))["janusgraph"]["default"])' "${_CP4D_REPO_ROOT}/src/helpers/version_catalog.json")"
        print -r -- "MIRROR_JANUSGRAPH_COMPONENTS"$'\t'"janusgraph" >&3
        print -r -- "MIRROR_JANUSGRAPH_CONTENT"$'\t'"images" >&3
        print -r -- "MIRROR_JANUSGRAPH_VERSIONS"$'\t'"${ver}" >&3
        [[ -n "${IBM_ENTITLEMENT_KEY:-}" ]] && print -r -- "MIRROR_IBM_ENTITLEMENT_KEY"$'\t'"${IBM_ENTITLEMENT_KEY}" >&3
        :
        ;;
    *) preg_die "usage: $0 components|prefill" ;;
esac
exit 0
