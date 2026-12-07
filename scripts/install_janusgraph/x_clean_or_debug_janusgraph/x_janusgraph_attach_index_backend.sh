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
Attach (or detach) an EXISTING OpenSearch / Elasticsearch to a JanusGraph instance as the
mixed-index backend "search". Never deploys one. Optional; not part of the install chain.

  x_janusgraph_attach_index_backend.sh --type opensearch|elasticsearch --url URL [options]
  x_janusgraph_attach_index_backend.sh --detach

  --type T               opensearch (default) or elasticsearch
  --url URL              e.g. https://opensearch.example:9200 (http or https)
  --user-secret NAME     Secret (in --user-secret-namespace, default JANUSGRAPH_NAMESPACE) with
                         keys username and password
  --ca-file FILE         CA certificate (PEM) of the server; a PKCS12 truststore is built locally
                         with keytool (or pass --truststore-file)
  --truststore-file F    Ready-made PKCS12 truststore instead of --ca-file (password: --truststore-password)
  --major-version N      Backend major version (OpenSearch 2 or 3, Elasticsearch 7-9)
  --detach               Remove all index.search.* settings from the template and every graph
  --dry-run              Print the plan, change nothing
  --backend ...          Override JANUSGRAPH_BACKEND
Credentials and truststore are stored in Secret <name>-index, mounted at /etc/opt/jg-index; the
Gremlin requests never carry them. Existing graphs: indexes you build afterwards use "search".
USAGE
}
TYPE=opensearch URL="" USERSEC="" USERSEC_NS="" CAFILE="" TSFILE="" TSPW="" MAJOR="" DETACH=false DRY=false
while (( $# )); do
    case "$1" in
        --type) TYPE="${2:?--type needs opensearch or elasticsearch}"; shift 2 ;;
        --url) URL="${2:?--url needs a URL}"; shift 2 ;;
        --user-secret) USERSEC="${2:?--user-secret needs a Secret name}"; shift 2 ;;
        --user-secret-namespace) USERSEC_NS="${2:?needs a namespace}"; shift 2 ;;
        --ca-file) CAFILE="${2:?--ca-file needs a file}"; shift 2 ;;
        --truststore-file) TSFILE="${2:?--truststore-file needs a file}"; shift 2 ;;
        --truststore-password) TSPW="${2:?--truststore-password needs a value}"; shift 2 ;;
        --major-version) MAJOR="${2:?--major-version needs a number}"; shift 2 ;;
        --detach) DETACH=true; shift ;;
        --dry-run) DRY=true; shift ;;
        --backend) export JANUSGRAPH_BACKEND="${2:?--backend needs wxd, mc or external}"; shift 2 ;;
        -h|--help) usage; exit 0 ;;
        *) jg_die "Unknown option: $1 (see --help)" ;;
    esac
done
jg_require_config
eval "${OC_LOGIN}"
NS="${JANUSGRAPH_NAMESPACE}" N="${JANUSGRAPH_NAME}"
oc get deployment "${N}" -n "${NS}" >/dev/null 2>&1 || jg_die "Deployment ${NS}/${N} not found - install first."
_one() { local pod="$(jg_pods | head -1)"; [[ -n "${pod}" ]] || jg_die "No ready JanusGraph pod."; _jg_groovy "$1"; jg_gremlin "${pod}" "${REPLY}" "$2"; }
_restart() { oc rollout restart "deployment/${N}" -n "${NS}" >/dev/null; ju_wait_rollout 900; jg_info "Closed instances: $(jg_close_stale)"; }

if ${DETACH}; then
    if ${DRY}; then jg_info "[dry-run] would remove index.search.* from the template and every graph, then restart"; exit 0; fi
    jg_info "[1/2] Removing index.search.* settings..."
    jg_info "  configurations rebuilt: $(_one attach_index '{"action":"detach","settings":{},"withAuth":false,"withTrustStore":false}')"
    jg_info "[2/2] Rolling restart..."; _restart
    jg_info "Detached. Secret ${N}-index and its mount stay (harmless); delete the Secret if unused."
    exit 0
fi

[[ "${TYPE}" == (opensearch|elasticsearch) ]] || jg_die "--type must be opensearch or elasticsearch."
[[ "${URL}" =~ '^https?://[^/ ]+' ]] || jg_die "--url must look like https://host:9200."
[[ -z "${MAJOR}" || "${MAJOR}" == <-> ]] || jg_die "--major-version must be a number."
[[ -z "${CAFILE}" || -r "${CAFILE}" ]] || jg_die "CA file ${CAFILE} not readable."
[[ -z "${TSFILE}" || -r "${TSFILE}" ]] || jg_die "Truststore file ${TSFILE} not readable."
[[ -z "${CAFILE}" || -z "${TSFILE}" ]] || jg_die "Give --ca-file or --truststore-file, not both."
[[ "${URL}" == https://* && -z "${CAFILE}${TSFILE}" ]] && jg_warn "https URL without --ca-file: the server certificate must be signed by a CA the JanusGraph image trusts."
[[ -z "${CAFILE}" ]] || command -v keytool >/dev/null || jg_die "--ca-file needs keytool (a JDK) on this machine; or build a PKCS12 truststore and pass --truststore-file."
HOSTPORT="${URL#*://}"; HOSTPORT="${HOSTPORT%%/*}"
HOST="${HOSTPORT%%:*}"; PORT="${HOSTPORT##*:}"; [[ "${PORT}" == "${HOSTPORT}" ]] && PORT=$([[ "${URL}" == https://* ]] && print 443 || print 9200)
SETTINGS="$(jq -cn --arg h "${HOST}" --argjson p "${PORT}" --arg m "${MAJOR}" --arg t "${TYPE}" '
    {"index.search.backend": "elasticsearch", "index.search.hostname": $h, "index.search.port": $p}
    + (if $m != "" then {"index.search.elasticsearch.major-version": ($m | tonumber)} else {} end)')"
WITH_AUTH=$([[ -n "${USERSEC}" ]] && print true || print false)
WITH_TS=$([[ -n "${CAFILE}${TSFILE}" ]] && print true || print false)
[[ "${URL}" == https://* ]] && SETTINGS="$(jq -c '. + {"index.search.elasticsearch.ssl.enabled": true}' <<<"${SETTINGS}")"

jg_info "Plan: ${TYPE} at ${HOST}:${PORT} (auth: ${WITH_AUTH}, truststore: ${WITH_TS}); Secret ${N}-index mounted at /etc/opt/jg-index; template + graph configs updated; rolling restarts."
if ${DRY}; then jg_info "[dry-run] nothing changed."; exit 0; fi

T="$(h_private_tmpdir "${TMPDIR:-/tmp}")"; trap 'rm -rf "${T}"' EXIT
FILES=()
if [[ -n "${USERSEC}" ]]; then
    SN="${USERSEC_NS:-${NS}}"
    mc_secret_value "${SN}" "${USERSEC}" username > "${T}/username"
    mc_secret_value "${SN}" "${USERSEC}" password > "${T}/password"
    [[ -s "${T}/username" && -s "${T}/password" ]] || jg_die "Secret ${SN}/${USERSEC} needs keys username and password."
    FILES+=("username=${T}/username" "password=${T}/password")
fi
if [[ -n "${CAFILE}${TSFILE}" ]]; then
    if [[ -n "${CAFILE}" ]]; then
        TSPW="$(h_random_password 20)"
        keytool -importcert -noprompt -trustcacerts -alias search-ca -file "${CAFILE}" -keystore "${T}/truststore.p12" \
            -storetype PKCS12 -storepass "${TSPW}" >/dev/null 2>&1 || jg_die "keytool could not build the truststore from ${CAFILE}."
    else
        [[ -n "${TSPW}" ]] || jg_die "--truststore-file needs --truststore-password."
        cp "${TSFILE}" "${T}/truststore.p12"
    fi
    print -rn -- "${TSPW}" > "${T}/truststore-password"
    FILES+=("truststore.p12=${T}/truststore.p12" "truststore-password=${T}/truststore-password")
fi
(( ${#FILES} )) || { print -rn -- "none" > "${T}/placeholder"; FILES+=("placeholder=${T}/placeholder"); }

jg_info "[1/5] Secret ${N}-index"; ju_secret_apply "${NS}" "${N}-index" "${FILES[@]}"
if ! oc get deployment "${N}" -n "${NS}" -o json | jq -e '.spec.template.spec.volumes[]? | select(.name == "index-credentials")' >/dev/null; then
    jg_info "[2/5] Mounting the Secret in the Deployment (rolling restart)..."
    oc patch deployment "${N}" -n "${NS}" --type=strategic -p "$(jq -cn --arg s "${N}-index" '{spec: {template: {spec: {
        containers: [{name: "janusgraph", volumeMounts: [{name: "index-credentials", mountPath: "/etc/opt/jg-index", readOnly: true}]}],
        volumes: [{name: "index-credentials", secret: {secretName: $s}}]}}}}')" >/dev/null
    ju_wait_rollout 900
else
    jg_info "[2/5] Secret already mounted."
fi
jg_info "[3/5] Checking that ${URL} answers from a pod..."
POD="$(jg_pods | head -1)"
CODE="$(oc exec -n "${NS}" "${POD}" -- sh -c 'U=""; [ -f /etc/opt/jg-index/username ] && U="$(cat /etc/opt/jg-index/username):$(cat /etc/opt/jg-index/password)"
    if [ -n "$U" ]; then curl -sk -m 15 -o /dev/null -w "%{http_code}" -u "$U" "$1"; else curl -sk -m 15 -o /dev/null -w "%{http_code}" "$1"; fi' _ "${URL}" 2>/dev/null || true)"
[[ "${CODE}" == 2* ]] || jg_die "${URL} answered HTTP ${CODE:-none} from the pod (needs 2xx): check the URL, credentials and network policy."
jg_info "[4/5] Updating the template and all graph configurations..."
BIND="$(jq -cn --argjson s "${SETTINGS}" --argjson a "${WITH_AUTH}" --argjson t "${WITH_TS}" '{action: "attach", settings: $s, withAuth: $a, withTrustStore: $t}')"
jg_info "  configurations updated: $(_one attach_index "${BIND}")"
jg_info "[5/5] Rolling restart..."; _restart
jg_info "Attached. Build mixed indexes on the index name \"search\" (buildIndex(...).buildMixedIndex(\"search\")), then x_janusgraph_admin.sh --reindex."
