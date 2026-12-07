#!/bin/zsh
# Segment 1 hook: janusgraph (contract: _template.sh)
#   images  docker.io/janusgraph/janusgraph@<digest> for every version in
#           MIRROR_JANUSGRAPH_VERSIONS (empty = JANUSGRAPH_VERSION, else the catalog
#           default); digests come from src/helpers/version_catalog.json (janusgraph.images)
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; source "${_b}/env_bootstrap.sh"; unset _b
source "${_CP4D_REPO_ROOT}/src/helpers/private_registry_helpers.sh"

case "${1:-}" in map) ;; check) exit 0 ;; *) preg_die "usage: $0 map|check" ;; esac
COMPS="${MIRROR_JANUSGRAPH_COMPONENTS:-}"
CONTENT="${MIRROR_JANUSGRAPH_CONTENT:-}"
[[ -n "${COMPS}" && -n "${CONTENT}" ]] || exit 0
preg_in_list images "${CONTENT}" && preg_in_list janusgraph "${COMPS}" || exit 0

CATALOG="${JG_VERSION_CATALOG:-${_CP4D_REPO_ROOT}/src/helpers/version_catalog.json}"
[[ -f "${CATALOG}" ]] || preg_die "version catalog not found: ${CATALOG}"
cat="$(preg_python -c '
import json, sys
j = json.load(open(sys.argv[1])).get("janusgraph") or {}
print(j.get("default", ""))
for v, d in (j.get("images") or {}).items():
    print(v + "\t" + d)' "${CATALOG}")" || preg_die "Could not read janusgraph from ${CATALOG}"
default="${cat%%$'\n'*}"
versions=("${(@s: :)${${MIRROR_JANUSGRAPH_VERSIONS:-${JANUSGRAPH_VERSION:-${default}}}//,/ }}")
total=${#versions}; n=0
for v in "${versions[@]}"; do
    [[ -n "${v}" ]] || { (( total -= 1 )); continue; }
    digest="$(print -r -- "${cat}" | awk -F'\t' -v v="${v}" 'NF == 2 && $1 == v { print $2; exit }')"
    [[ "${digest}" =~ '^sha256:[0-9a-f]{64}$' ]] || preg_die "JanusGraph ${v}: no image digest in ${CATALOG} (janusgraph.images) - add it first"
    preg_emit_image "docker.io/janusgraph/janusgraph@${digest}" janusgraph
    (( n += 1 ))
    preg_info "janusgraph: mapped ${n}/${total} versions ($(( n * 100 / total ))%): ${v}"
done
exit 0
