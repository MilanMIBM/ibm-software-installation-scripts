#!/bin/zsh
# Segment 3 hook: janusgraph (contract: _template.sh)
#   tap             configs/janusgraph_config/registry_overrides.sh (guarded like
#                   janusgraph_vars.sh): JANUSGRAPH_IMAGE_SOURCE (private | local),
#                   JANUSGRAPH_PRIVATE_REGISTRY_HOST, JANUSGRAPH_REGISTRY_PATH (the
#                   mirrored repository is <host>/<path>/janusgraph@<digest>, see
#                   jg_image_ref), the pull credentials, and a pull-secret hint
#   verify-cluster  every pod image in JANUSGRAPH_NAMESPACE comes from the registry
set -euo pipefail
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; source "${_b}/env_bootstrap.sh"; unset _b
source "${_CP4D_REPO_ROOT}/src/helpers/private_registry_helpers.sh"

PULL_PREFIX="${MIRROR_INSTALL_PULL_PREFIX:?no registry configured}"

case "${1:-}" in
tap)
    body="$(preg_private_tmpdir)/body"
    : > "${body}"
    emit() { print -r -- "$1" >> "${body}"; }
    host="$(preg_registry_host "$(preg_pull_root)")"
    # Where the engine put the image: <pull root>/<rel_repo>:<tag> (rel_repo =
    # <install path>/<source path>); jg_image_ref wants everything between the host
    # and the final /janusgraph. Fall back to the default layout when 1.0 has no entry.
    regpath=""
    ver="${JANUSGRAPH_VERSION:-}"
    if [[ -z "${ver}" ]]; then
        ver="$(preg_python -c 'import json,sys; print(json.load(open(sys.argv[1]))["janusgraph"]["default"])' "${_CP4D_REPO_ROOT}/src/helpers/version_catalog.json")"
    fi
    digest="$(preg_python -c 'import json,sys; print(((json.load(open(sys.argv[1])).get("janusgraph") or {}).get("images") or {}).get(sys.argv[2], ""))' "${_CP4D_REPO_ROOT}/src/helpers/version_catalog.json" "${ver}")"
    if [[ -n "${digest}" ]] && ref="$(preg_lookup_pull "docker.io/janusgraph/janusgraph@${digest}")"; then
        ref="${ref%%:sha256-*}"; ref="${ref%@*}"
        ref="${ref#${host}/}"
        regpath="${ref%/janusgraph}"
    fi
    if [[ -z "${regpath}" ]]; then
        root_rest="${$(preg_pull_root)#${host}}"; root_rest="${root_rest#/}"
        regpath="${root_rest:+${root_rest}/}$(preg_install_path janusgraph)/janusgraph"
    fi
    emit "export JANUSGRAPH_IMAGE_SOURCE=$(preg_q "${MIRROR_RESOLVED_IMAGE_SOURCE:-private}")"
    emit "export JANUSGRAPH_PRIVATE_REGISTRY_HOST=$(preg_q "${host}")"
    emit "export JANUSGRAPH_REGISTRY_PATH=$(preg_q "${regpath}")"
    emit "export JANUSGRAPH_PRIVATE_REGISTRY_USER=$(preg_q "${MIRROR_REGISTRY_PULL_USER:-}")"
    emit "export JANUSGRAPH_PRIVATE_REGISTRY_PASSWORD=$(preg_q "${MIRROR_REGISTRY_PULL_PASSWORD:-}")"
    emit "# Pull secret: ${host} must be in the cluster's global pull secret (3.1_global_pull_secret.sh),"
    emit "# or create one in \${JANUSGRAPH_NAMESPACE} with the user and password above and link it to the janusgraph service account."
    [[ -n "${MIRROR_REGISTRY_CA_FILE:-}" ]] && emit "# The registry CA is trusted cluster-wide by 3.2_trust_registry_ca.sh."
    preg_write_overrides janusgraph "${body}"
    ;;
verify-cluster)
    preg_redirect_explicit || exit 0
    ns="${JANUSGRAPH_NAMESPACE:-janusgraph}"
    oc get ns "${ns}" >/dev/null 2>&1 || { preg_info "janusgraph: not installed - nothing to check"; exit 0; }
    bad="$(oc get pods -n "${ns}" -o jsonpath='{range .items[*]}{range .spec.containers[*]}{.image}{"\n"}{end}{range .spec.initContainers[*]}{.image}{"\n"}{end}{end}' \
        | sort -u | grep -v -E "^$(preg_pull_root)/" | grep -v '^$' || true)"
    if [[ -n "${bad}" ]]; then
        print -r -- "${bad}" | sed 's/^/  NOT FROM THE REGISTRY  /'
        preg_warn "janusgraph: these images are redirected by the mirror sets only (3.3) - fine with MIRROR_CLUSTER_REDIRECT=both"
    else
        preg_info "janusgraph: every pod image comes from the registry"
    fi
    ;;
*) exit 0 ;;
esac

exit 0
