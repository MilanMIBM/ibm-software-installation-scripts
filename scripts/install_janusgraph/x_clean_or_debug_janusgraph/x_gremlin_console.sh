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
Open an interactive Gremlin console against a JanusGraph instance.

  x_gremlin_console.sh [--port-forward] [--backend ...]

Starts a temporary pod (same image as the server, restricted-v2) with the Gremlin user's
credentials mounted from Secret <name>-gremlin and connects the console to the instance.
Use the per-graph traversal sources:  g = <graph>_traversal   (there is no plain "g").
The pod is deleted when you exit.

  --port-forward   Only print the oc port-forward command (for gremlinpython etc.) and exit.
USAGE
}
PF=false
while (( $# )); do
    case "$1" in
        --port-forward) PF=true; shift ;;
        --backend) export JANUSGRAPH_BACKEND="${2:?--backend needs wxd, mc or external}"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) jg_die "Unknown option: $1 (see --help)" ;;
    esac
done
jg_require_config
eval "${OC_LOGIN}"
NS="${JANUSGRAPH_NAMESPACE}" N="${JANUSGRAPH_NAME}"
if ${PF}; then
    print -r -- "oc port-forward -n ${NS} svc/${N} 8182:8182"
    print -r -- "then use ws://localhost:8182/gremlin or http://localhost:8182 with the user and password in Secret ${N}-gremlin"
    exit 0
fi
IMG="$(oc get deployment "${N}" -n "${NS}" -o jsonpath='{.spec.template.spec.containers[0].image}')"
[[ -n "${IMG}" ]] || jg_die "Deployment ${NS}/${N} not found."
POD="${N}-console-$(date +%s)"
CMD='cd /opt/janusgraph
U="$(cat /etc/opt/jg-gremlin/username)"; P="$(cat /etc/opt/jg-gremlin/password)"
cat > /tmp/remote.yaml <<YAML
hosts: ['"${N}.${NS}.svc"']
port: 8182
username: ${U}
password: ${P}
serializer: { className: org.apache.tinkerpop.gremlin.util.ser.GraphBinaryMessageSerializerV1, config: { ioRegistries: [org.janusgraph.graphdb.tinkerpop.JanusGraphIoRegistry] }}
YAML
echo "In the console: :remote connect tinkerpop.server /tmp/remote.yaml session  then  :remote console  (graphs: <graph>_traversal)"
exec bin/gremlin.sh'
OVERRIDES="$(jq -cn --arg name "${POD}" --arg img "${IMG}" --arg n "${N}" --arg cmd "${CMD}" '{
  spec: {
    securityContext: {runAsNonRoot: true, seccompProfile: {type: "RuntimeDefault"}},
    containers: [{name: $name, image: $img, stdin: true, tty: true, command: ["/bin/sh", "-c", $cmd],
      env: [{name: "JAVA_OPTIONS", value: "-Xmx512m"}],
      resources: {requests: {cpu: "100m", memory: "768Mi"}, limits: {memory: "1Gi"}},
      securityContext: {allowPrivilegeEscalation: false, capabilities: {drop: ["ALL"]}},
      volumeMounts: [{name: "gremlin", mountPath: "/etc/opt/jg-gremlin", readOnly: true}]}],
    volumes: [{name: "gremlin", secret: {secretName: ($n + "-gremlin")}}]}}')"
jg_info "Starting console pod ${POD} (image ${IMG##*/}) - exit with :exit"
exec oc run "${POD}" -n "${NS}" -it --rm --restart=Never --image="${IMG}" \
    --labels="app.kubernetes.io/managed-by=janusgraph-scripts,app.kubernetes.io/instance=${N}-console" \
    --annotations="openshift.io/required-scc=restricted-v2" --overrides="${OVERRIDES}"
