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
Smoke test: for every graph, run a read query through the first pod (localhost) and
through the Service (as a client in the cluster would), with timings. Leaves no data.
Prints PASS or FAIL per check; exits 1 when any check fails.

  3.1_smoke_test.sh [--backend wxd|mc|external] [--dry-run]
USAGE
}
zmodload zsh/datetime
jg_parse_args "$@"
for _a in "${JG_ARGS[@]}"; do case "${_a}" in -h|--help) usage; exit 0 ;; *) usage >&2; jg_die "Unknown option: ${_a}" ;; esac; done

eval "${OC_LOGIN}"
jg_defaults
if ${JG_DRY_RUN}; then
    jg_info "(dry run) would query g.V().limit(1).count() on each graph via pod and Service"; exit 0
fi
_jg_first_pod; POD="${REPLY}"
WORK="$(h_private_tmpdir "${JG_CONFIG_DIR}")"
trap 'rm -rf "${WORK}"; (( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT
GRAPHS=("${(@f)$(jg_graph_names)}"); GRAPHS=(${GRAPHS:#})
(( ${#GRAPHS} )) || jg_die "FAIL: no graphs exist - run 3.0_init_graphs.sh."
SVC="http://${JANUSGRAPH_NAME}.${JANUSGRAPH_NAMESPACE}.svc:8182"
FAIL=0
for g in "${GRAPHS[@]}"; do
    print -r -- "${g}_traversal.V().limit(1).count().next()" > "${WORK}/q.groovy"
    t0=${EPOCHREALTIME}
    # A rolling restart can leave a terminating pod or a not-yet-ready Service: retry before failing.
    _try=0; _ok=false
    while (( _try < 4 )); do
        _try=$(( _try + 1 ))
        if out="$(jg_gremlin "${POD}" "${WORK}/q.groovy" 2>&1)"; then _ok=true; break; fi
        (( _try < 4 )) && { sleep 10; _jg_first_pod; POD="${REPLY}"; }
    done
    if ${_ok}; then
        printf 'PASS  %-24s pod      %6.2fs  count=%s\n' "${g}" $(( EPOCHREALTIME - t0 )) "$(jq -r '.[0]' <<<"${out}")"
    else
        printf 'FAIL  %-24s pod      %s\n' "${g}" "${out}"; FAIL=1
    fi
    t0=${EPOCHREALTIME}
    for _try in 1 2 3 4; do
    code="$(jq -n --rawfile q "${WORK}/q.groovy" '{gremlin: $q}' | oc exec -i -n "${JANUSGRAPH_NAMESPACE}" "${POD}" -- sh -c \
        'curl -s -m 60 -o /dev/null -w "%{http_code}" -u "$(cat /etc/opt/jg-gremlin/username):$(cat /etc/opt/jg-gremlin/password)" -H "Content-Type: application/json" --data-binary @- "$1"' _ "${SVC}" 2>/dev/null || true)"
    [[ "${code}" == 200 ]] && break
    (( _try < 4 )) && { sleep 10; _jg_first_pod; POD="${REPLY}"; }
    done
    if [[ "${code}" == 200 ]]; then
        printf 'PASS  %-24s service  %6.2fs  (%s)\n' "${g}" $(( EPOCHREALTIME - t0 )) "${SVC}"
    else
        printf 'FAIL  %-24s service  HTTP %s via %s\n' "${g}" "${code:-none}" "${SVC}"; FAIL=1
    fi
done
(( FAIL == 0 )) && jg_info "Smoke test passed on ${#GRAPHS} graph(s)" || jg_die "Smoke test failed"
