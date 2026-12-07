#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

SECONDS=0
trap '(( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
export ENV_TARGET="${ENV_TARGET:-janusgraph}"
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; source "${_b}/env_bootstrap.sh"; unset _b
source "${_CP4D_REPO_ROOT}/src/helpers/janusgraph_helpers.sh"
source "${_CP4D_REPO_ROOT}/src/helpers/janusgraph_util_helpers.sh"

usage() {
    cat <<'USAGE'
Administer a JanusGraph instance (graphs, stale instances, indexes, passwords, scale).

  x_janusgraph_admin.sh <action> [options]

Actions (one per run):
  --list-graphs                  Graphs stored in the ConfigurationManagementGraph
  --create-graph G               Create graph G (becomes keyspace G; one graph per run)
  --drop-graph G [--restart] [--yes]
                                 Drop graph G, its keyspace and configuration; evict it on every
                                 other pod (--restart also restarts the pods so the G_traversal
                                 binding goes away). Deletes ALL its data; asks you to type G.
  --close-stale                  Force-close instances of pods that no longer exist
  --reindex G INDEX              Close stale instances, REGISTER_INDEX, wait, REINDEX
  --rotate-password cql|gremlin  Rotate the CQL role (Secrets, ALTER ROLE, file refresh, stored graph
                                 configs, rolling restart) or the Gremlin user's password
  --scale R                      Set the replica count (refused above 1 with the Lucene index backend)
  --rf-check                     Compare keyspace replication with the expected NTS settings

Options:
  --backend wxd|mc|external      Override JANUSGRAPH_BACKEND
  --dry-run                      Print what would change, change nothing
  -h, --help                     This help

Needs the instance to be running. Safe to re-run.
USAGE
}

ACTION="" ARG1="" ARG2="" RESTART=false YES=false DRY=false
while (( $# )); do
    case "$1" in
        --list-graphs)    ACTION=list ; shift ;;
        --create-graph)   ACTION=create; ARG1="${2:?--create-graph needs a name}"; shift 2 ;;
        --drop-graph)     ACTION=drop;   ARG1="${2:?--drop-graph needs a name}"; shift 2 ;;
        --close-stale)    ACTION=stale ; shift ;;
        --reindex)        ACTION=reindex; ARG1="${2:?--reindex needs GRAPH INDEX}"; ARG2="${3:?--reindex needs GRAPH INDEX}"; shift 3 ;;
        --rotate-password) ACTION=rotate; ARG1="${2:?--rotate-password needs cql or gremlin}"; shift 2 ;;
        --scale)          ACTION=scale;  ARG1="${2:?--scale needs a number}"; shift 2 ;;
        --rf-check)       ACTION=rfcheck; shift ;;
        --restart)        RESTART=true; shift ;;
        --yes)            YES=true; shift ;;
        --dry-run)        DRY=true; shift ;;
        --backend)        export JANUSGRAPH_BACKEND="${2:?--backend needs wxd, mc or external}"; shift 2 ;;
        -h|--help)        usage; exit 0 ;;
        *) jg_die "Unknown option: $1 (see --help)" ;;
    esac
done
[[ -n "${ACTION}" ]] || { usage; jg_die "Give one action."; }

jg_require_config
eval "${OC_LOGIN}"
export JANUSGRAPH_INDEX_BACKEND="${JANUSGRAPH_INDEX_BACKEND:-none}"
oc get deployment "${JANUSGRAPH_NAME}" -n "${JANUSGRAPH_NAMESPACE}" >/dev/null 2>&1 \
    || jg_die "Deployment ${JANUSGRAPH_NAMESPACE}/${JANUSGRAPH_NAME} not found - install first (0_x_full_quick_install_script)."

_need_hcd() { jg_resolve_backend; jg_discover_local_dc; jg_rf; }
_uses_lucene() {
    [[ "${JANUSGRAPH_INDEX_BACKEND}" == lucene ]] \
        || oc get pvc "${JANUSGRAPH_NAME}-index" -n "${JANUSGRAPH_NAMESPACE}" >/dev/null 2>&1
}
_groovy_one() {   # <script> <bindings-json> -> JSON on the first ready pod
    local pod="$(jg_pods | head -1)"
    [[ -n "${pod}" ]] || jg_die "No ready JanusGraph pod in ${JANUSGRAPH_NAMESPACE}."
    local b="${2:-}"; [[ -n "${b}" ]] || b='{}'
    _jg_groovy "$1"
    jg_gremlin "${pod}" "${REPLY}" "${b}"
}

case "${ACTION}" in
list)
    jg_graph_names
    ;;
create)
    if ${DRY}; then _jg_valid_graph_name "${ARG1}"; jg_info "[dry-run] would create graph ${ARG1} (one request, about 30 s)"; exit 0; fi
    _jg_valid_graph_name "${ARG1}"
    _need_hcd
    jg_graph_create "${ARG1}"
    ;;
drop)
    _jg_valid_graph_name "${ARG1}"
    ju_confirm_typed "This DROPS graph ${ARG1}: its keyspace, all its data and its stored configuration." "${ARG1}" "${YES}"
    if ${DRY}; then jg_info "[dry-run] would drop ${ARG1} and evict it on every other pod"; exit 0; fi
    jg_graph_drop "${ARG1}" $( ${RESTART} && print -- --restart )
    if _uses_lucene; then
        pod="$(jg_pods | head -1)"
        [[ -n "${pod}" ]] && oc exec -n "${JANUSGRAPH_NAMESPACE}" "${pod}" -- rm -rf "${JG_INDEX_DIR_ROOT}/${ARG1}" \
            && jg_info "Removed Lucene directory ${JG_INDEX_DIR_ROOT}/${ARG1}"
    fi
    ;;
stale)
    if ${DRY}; then jg_info "[dry-run] would close instances of pods that are not running"; exit 0; fi
    jg_info "Closed instances: $(jg_close_stale)"
    ;;
reindex)
    G="${ARG1}" IDX="${ARG2}"
    _jg_valid_graph_name "${G}"
    [[ "${IDX}" =~ '^[A-Za-z][A-Za-z0-9_]{0,63}$' ]] || jg_die "Index name '${IDX}' is not valid."
    if ${DRY}; then jg_info "[dry-run] would close stale instances, REGISTER_INDEX, await REGISTERED, REINDEX on ${G}/${IDX}"; exit 0; fi
    jg_info "[1/4] Closing stale instances..."; jg_info "  $(jg_close_stale)"
    B="$(jq -cn --arg g "${G}" --arg i "${IDX}" '{graphName: $g, indexName: $i, action: "status"}')"
    st="$(_groovy_one index_action "${B}")"
    [[ "$(jq -r '.[0].missing // false' <<<"${st}")" == true ]] && jg_die "Index ${IDX} does not exist on graph ${G}."
    jg_info "[2/4] Index status: $(jq -c '.[0].status' <<<"${st}")"
    jg_info "[3/4] REGISTER_INDEX (waits up to 60 s for REGISTERED)..."
    reg="$(_groovy_one index_action "$(jq -c '.action = "register"' <<<"${B}")")"
    [[ "$(jq -r '.[0].registered // false' <<<"${reg}")" == true ]] \
        || jg_die "Index ${IDX} did not reach REGISTERED: $(jq -c '.[0].status' <<<"${reg}"). Another instance is still open - run --close-stale, check x_janusgraph_status.sh."
    jg_info "[4/4] REINDEX..."
    fin="$(_groovy_one index_action "$(jq -c '.action = "reindex"' <<<"${B}")")"
    jg_info "Done: $(jq -c '.[0].status' <<<"${fin}")"
    ;;
scale)
    [[ "${ARG1}" == <-> ]] || jg_die "--scale needs a number."
    if (( ARG1 > 1 )) && _uses_lucene; then
        jg_die "Refusing replicas=${ARG1}: the Lucene index backend lives on a ReadWriteOnce volume, only 1 replica can use it."
    fi
    ju_run "scale deployment ${JANUSGRAPH_NAME} to ${ARG1}" oc scale "deployment/${JANUSGRAPH_NAME}" -n "${JANUSGRAPH_NAMESPACE}" --replicas="${ARG1}"
    ${DRY} && exit 0
    ju_wait_rollout 600
    jg_info "Closed instances: $(jg_close_stale)"
    ;;
rfcheck)
    _need_hcd
    jg_keyspace_rf_check
    ;;
rotate)
    [[ "${ARG1}" == (cql|gremlin) ]] || jg_die "--rotate-password takes cql or gremlin."
    NS="${JANUSGRAPH_NAMESPACE}" N="${JANUSGRAPH_NAME}"
    T="$(h_private_tmpdir "${TMPDIR:-/tmp}")"; trap 'rm -rf "${T}"' EXIT
    if [[ "${ARG1}" == cql ]]; then
        # Order (gap G38): Secrets -> ALTER ROLE -> mounted file refresh -> stored configs -> rolling restart.
        ROLE="${JANUSGRAPH_CQL_USER:-${JANUSGRAPH_KEYSPACE_PREFIX}}"
        _need_hcd
        if ${DRY}; then jg_info "[dry-run] would rotate the password of CQL role ${ROLE} in 5 steps"; exit 0; fi
        NEWPW="$(h_random_password 28)"
        jg_info "[1/5] Updating Secrets ${N}-cql and ${N}-config..."
        print -rn -- "${NEWPW}" > "${T}/password"
        print -rn -- "${ROLE}"  > "${T}/username"
        ju_secret_apply "${NS}" "${N}-cql" "username=${T}/username" "password=${T}/password"
        for key in configmgmt.properties credentials.properties janusgraph-server.yaml; do
            oc get secret "${N}-config" -n "${NS}" -o json | jq -r --arg k "${key}" '.data[$k] // empty' | base64 -d > "${T}/${key}"
        done
        for key in configmgmt.properties credentials.properties; do
            NEWPW="${NEWPW}" python3 -c '
import os, sys
p = sys.argv[1]; out = []
for line in open(p).read().split("\n"):
    out.append("storage.password=" + os.environ["NEWPW"] if line.startswith("storage.password=") else line)
open(p, "w").write("\n".join(out))' "${T}/${key}"
        done
        ju_secret_apply "${NS}" "${N}-config" "configmgmt.properties=${T}/configmgmt.properties" \
            "credentials.properties=${T}/credentials.properties" "janusgraph-server.yaml=${T}/janusgraph-server.yaml"
        jg_info "[2/5] ALTER ROLE ${ROLE} (open sessions keep working)..."
        print -r -- "ALTER ROLE \"${ROLE}\" WITH PASSWORD = '${NEWPW}';" > "${T}/alter.cql"
        jg_cql_exec "${JG_HCD_NS}" "${JG_SUPERUSER_SECRET}" "${T}/alter.cql" >/dev/null
        jg_info "[3/5] Waiting for the pods to see the new Secret file (up to 90 s)..."
        want="$(ju_line_hash "storage.password=" "${NEWPW}")"
        for pod in ${(f)"$(jg_pods)"}; do
            ok=false
            for (( t = 0; t < 90; t += 10 )); do
                if ju_pod_hash_matches "${pod}" /etc/opt/jg/configmgmt.properties "storage.password=" "${want}"; then ok=true; break; fi
                jg_info "  ${pod}: file not refreshed yet (${t}/90 s)"; sleep 10
            done
            ${ok} || jg_die "${pod} did not pick up the new Secret in 90 s. The role already has the new password: re-run step 4 with --rotate-password cql after the file refreshes."
        done
        jg_info "[4/5] Updating the stored template and graph configurations from the mounted file..."
        jg_info "  configurations updated: $(_groovy_one update_storage_password)"
        jg_info "[5/5] Rolling restart..."
        oc rollout restart "deployment/${N}" -n "${NS}" >/dev/null
        ju_wait_rollout 900
        jg_info "Closed instances: $(jg_close_stale)"
        jg_info "CQL password of ${ROLE} rotated. The old password no longer works."
    else
        if ${DRY}; then jg_info "[dry-run] would rotate the Gremlin password: Secret ${N}-gremlin, credentials graph, config, restart"; exit 0; fi
        USERN="$(oc get secret "${N}-gremlin" -n "${NS}" -o json | jq -r '.data.username' | base64 -d)"
        jg_info "[1/4] Updating Secret ${N}-gremlin..."
        print -rn -- "$(h_random_password 24)" > "${T}/password"
        print -rn -- "${USERN}" > "${T}/username"
        oc get secret "${N}-gremlin" -n "${NS}" -o json | jq -r '.data.hmacSecret // empty' | base64 -d > "${T}/hmacSecret"
        keys=("username=${T}/username" "password=${T}/password")
        [[ -s "${T}/hmacSecret" ]] && keys+=("hmacSecret=${T}/hmacSecret")
        ju_secret_apply "${NS}" "${N}-gremlin" "${keys[@]}"
        want="$(shasum -a 256 < "${T}/password" | awk '{print $1}')"
        jg_info "[2/4] Waiting for the pods to see the new Secret file (up to 90 s)..."
        for pod in ${(f)"$(jg_pods)"}; do
            ok=false
            for (( t = 0; t < 90; t += 10 )); do
                got="$(oc exec -n "${NS}" "${pod}" -- sh -c 'cat /etc/opt/jg-gremlin/password' 2>/dev/null | shasum -a 256 | awk '{print $1}')"
                [[ "${got}" == "${want}" ]] && { ok=true; break; }
                jg_info "  ${pod}: file not refreshed yet (${t}/90 s)"; sleep 10
            done
            ${ok} || jg_die "${pod} did not pick up the new Secret in 90 s."
        done
        jg_info "[3/4] Updating the user in the credentials graph..."
        # Run in a console JVM in the first pod: the server still has the old password, so it cannot be asked.
        _pod="$(jg_pods | head -1)"; [[ -n "${_pod}" ]] || jg_die "No ready JanusGraph pod in ${NS}."
        _jg_groovy rotate_gremlin_password
        if ! oc exec -i -n "${NS}" "${_pod}" -- sh -c 'cat > /tmp/rot.groovy && cd /opt/janusgraph && JAVA_OPTIONS="-Xmx512m" bin/gremlin.sh -e /tmp/rot.groovy >/tmp/rot.log 2>&1; rc=$?; grep -E "Exception|MissingProperty" /tmp/rot.log | head -3; rm -f /tmp/rot.groovy /tmp/rot.log; exit $rc' < "${REPLY}"; then
            jg_die "Updating the credentials graph failed (output above). The Secret ${N}-gremlin already has the new password; the server still accepts the old one."
        fi
        jg_info "[4/4] Re-render and re-deploy so the server yaml carries the new default password (steps 2.1, 2.2)..."
        SD="${SCRIPT_DIR}/../2_deploy_janusgraph"
        if [[ -x "${SD}/2.1_render_manifests.sh" && -x "${SD}/2.2_deploy_janusgraph.sh" ]]; then
            "${SD}/2.1_render_manifests.sh" && "${SD}/2.2_deploy_janusgraph.sh"
        else
            jg_warn "Run 2.1_render_manifests.sh and 2.2_deploy_janusgraph.sh to finish (they are not next to this script)."
        fi
        jg_info "Gremlin password of ${USERN} rotated. Update clients; read it from Secret ${N}-gremlin."
    fi
    ;;
esac
