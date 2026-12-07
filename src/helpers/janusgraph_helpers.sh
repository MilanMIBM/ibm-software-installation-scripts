#!/bin/zsh
# =============================================================================
# janusgraph_helpers.sh - shared functions for JanusGraph on DataStax HCD
# (scripts/install_janusgraph/). Works against the watsonx.data HCD (wxd), a
# Mission Control standalone project (mc) or any Cassandra-compatible endpoint
# (external).
# -----------------------------------------------------------------------------
# Source after the env_bootstrap line:
#
#     source "${_CP4D_REPO_ROOT}/src/helpers/janusgraph_helpers.sh"
#     jg_require_config
#
# Must be SOURCED. Safe to source more than once. Contract:
# .claude/plans/janusgraph-hcd-integration/implementation-contract.md section 3.
#
# Secrets never go into local argv or onto the same stdin as a script: CQL
# passwords travel as the first stdin line in front of the CQL text, Gremlin
# credentials are read inside the pod from the mounted Secret.
# =============================================================================

[[ -n "${_JG_HELPERS_LOADED:-}" ]] && return 0
_JG_HELPERS_LOADED=1

autoload -Uz is-at-least
source "${_CP4D_REPO_ROOT}/src/helpers/common_helpers.sh"
source "${_CP4D_REPO_ROOT}/src/helpers/datastax_mc_helpers.sh"

jg_info() { h_info "[janusgraph] $*"; }
jg_warn() { h_warn "[janusgraph] $*"; }
jg_die()  { h_die "[janusgraph] $*"; }

# --- Defaults (contract section 2) -------------------------------------------------
export JANUSGRAPH_NAME="${JANUSGRAPH_NAME:-janusgraph}"
export JANUSGRAPH_NAMESPACE="${JANUSGRAPH_NAMESPACE:-janusgraph}"
export JANUSGRAPH_KEYSPACE_PREFIX="${JANUSGRAPH_KEYSPACE_PREFIX:-${JANUSGRAPH_NAME//-/_}}"
export JANUSGRAPH_CQL_ROUTE="${JANUSGRAPH_CQL_ROUTE:-service}"
export JANUSGRAPH_RF="${JANUSGRAPH_RF:-3}"
export JANUSGRAPH_INDEX_BACKEND="${JANUSGRAPH_INDEX_BACKEND:-none}"
export JANUSGRAPH_IMAGE_SOURCE="${JANUSGRAPH_IMAGE_SOURCE:-public}"
export JANUSGRAPH_EXTERNAL_CQL_PORT="${JANUSGRAPH_EXTERNAL_CQL_PORT:-9042}"
JG_INDEX_DIR_ROOT="/var/lib/janusgraph/index"
JG_TEMPLATES="${_CP4D_REPO_ROOT}/src/helpers/janusgraph_templates"
JG_GROOVY_DIR="${JG_TEMPLATES}/groovy"
JG_VERSION_CATALOG="${JG_VERSION_CATALOG:-${_CP4D_REPO_ROOT}/src/helpers/version_catalog.json}"
JG_INSTANCE_SELECTOR="app.kubernetes.io/part-of=janusgraph,app.kubernetes.io/instance=${JANUSGRAPH_NAME}"

# Generated files and instance details live next to the loaded config.
if [[ "${ENV_TARGET_FILE:-}" == *janusgraph_vars.sh ]]; then
    export JG_CONFIG_DIR="${ENV_TARGET_FILE:h}"
else
    export JG_CONFIG_DIR="${JANUSGRAPH_CONFIG_DIR:-${CONFIGS_ROOT:-${_CP4D_REPO_ROOT}/configs}/janusgraph_config}"
fi

# Used when version_catalog.json has no "janusgraph" entry yet.
_JG_CATALOG_FALLBACK='{"default":"1.2.0","images":{"1.2.0":"sha256:de20eecf766f639ed31c5c3d6c18e0f82669b83d9ec91f477935643eb7ea2b65"},"hcd_min":"2.0","hcd_compat":{"2.0":["1.2.0"]},"hcd_tested":["2.0.7","2.0.8"]}'

# The catalog's "janusgraph" object (or the fallback) as compact JSON -> stdout.
_jg_catalog() {
    local c=""
    [[ -f "${JG_VERSION_CATALOG}" ]] && c="$(jq -c '.janusgraph // empty' "${JG_VERSION_CATALOG}" 2>/dev/null || true)"
    print -r -- "${c:-${_JG_CATALOG_FALLBACK}}"
}

export JANUSGRAPH_VERSION="${JANUSGRAPH_VERSION:-$(_jg_catalog | jq -r '.default')}"

# GraphSON v3 -> plain JSON (g:List/g:Set -> array, g:Map -> object, typed scalars -> value).
_JG_UNWRAP='def u:
  if type == "object" and has("@type") and has("@value") then
    .["@type"] as $t | .["@value"] |
    if $t == "g:List" or $t == "g:Set" then map(u)
    elif $t == "g:Map" then [range(0; length; 2) as $i | {key: (.[$i] | u | tostring), value: (.[$i + 1] | u)}] | from_entries
    elif type == "array" then map(u) elif type == "object" then map_values(u) else . end
  elif type == "array" then map(u)
  elif type == "object" then map_values(u)
  else . end;'

# =============================================================================
# Config
# =============================================================================
jg_require_config() {
    if [[ "${ENV_TARGET_FILE:-}" != *janusgraph_vars.sh ]]; then
        jg_die "configs/janusgraph_config/janusgraph_vars.sh is not loaded (ENV_TARGET=${ENV_TARGET:-unset}). Create it with scripts/install_janusgraph/0_initial_setup/0.0_generate_janusgraph_config.sh"
    fi
    local -a need=(OCP_URL OC_LOGIN JANUSGRAPH_BACKEND JANUSGRAPH_NAME JANUSGRAPH_NAMESPACE)
    case "${JANUSGRAPH_BACKEND:-}" in
        wxd)      need+=(JANUSGRAPH_HCD_NAMESPACE) ;;
        mc)       [[ -n "${JANUSGRAPH_HCD_NAMESPACE:-}" ]] || need+=(JANUSGRAPH_MC_PROJECT) ;;
        external) need+=(JANUSGRAPH_EXTERNAL_CQL_HOST JANUSGRAPH_EXTERNAL_SUPERUSER_SECRET JANUSGRAPH_HCD_LOCAL_DC) ;;
        "")       ;;
        *)        jg_die "JANUSGRAPH_BACKEND must be wxd, mc or external (got '${JANUSGRAPH_BACKEND}')." ;;
    esac
    h_missing_vars "${need[@]}" || jg_die "Not set in janusgraph_vars.sh: ${REPLY}"
    [[ "${JANUSGRAPH_NAME}" =~ '^[a-z][a-z0-9-]{0,30}$' ]] || jg_die "JANUSGRAPH_NAME '${JANUSGRAPH_NAME}' must match [a-z][a-z0-9-]{0,30}."
    [[ "${JANUSGRAPH_CQL_ROUTE}" == (service|gateway) ]] || jg_die "JANUSGRAPH_CQL_ROUTE must be service or gateway (got '${JANUSGRAPH_CQL_ROUTE}')."
    [[ "${JANUSGRAPH_INDEX_BACKEND}" == (none|lucene) ]] || jg_die "JANUSGRAPH_INDEX_BACKEND must be none or lucene (got '${JANUSGRAPH_INDEX_BACKEND}'); attach OpenSearch/Elasticsearch with x_janusgraph_attach_index_backend.sh."
}

# =============================================================================
# HCD backend
# =============================================================================
# CassandraDatacenter resource in <ns> whose metadata.name or spec.datacenterName is <dc> -> REPLY.
_jg_dc_resource() {
    local ns="$1" dc="$2"
    REPLY="$(oc get cassandradatacenters.cassandra.datastax.com -n "${ns}" -o json 2>/dev/null \
        | jq -r --arg d "${dc}" '.items[]? | select(.metadata.name == $d or .spec.datacenterName == $d) | .metadata.name' | head -1)"
    [[ -n "${REPLY}" ]] || jg_die "No HCD datacenter '${dc}' in namespace ${ns}."
}

# MC project namespace for <project>: name match or project-name annotation -> REPLY.
_jg_mc_project_ns() {
    local project="$1"
    REPLY="$(oc get namespaces -l mission-control.datastax.com/is-project=true -o json 2>/dev/null \
        | jq -r --arg p "${project}" '.items[]? | select(.metadata.name == $p
            or (.metadata.annotations["mission-control.datastax.com/project-name"] // "") == $p) | .metadata.name' | head -1)"
    [[ -n "${REPLY}" ]] || jg_die "No Mission Control project '${project}' (namespace label mission-control.datastax.com/is-project=true)."
}

jg_resolve_backend() {
    local ns dc="${JANUSGRAPH_HCD_DC:-}" json
    case "${JANUSGRAPH_BACKEND:-}" in
        wxd)
            ns="${JANUSGRAPH_HCD_NAMESPACE:-${PROJECT_CPD_INST_OPERANDS:-}}"
            [[ -n "${ns}" ]] || jg_die "JANUSGRAPH_HCD_NAMESPACE is empty." ;;
        mc)
            if [[ -n "${JANUSGRAPH_HCD_NAMESPACE:-}" ]]; then ns="${JANUSGRAPH_HCD_NAMESPACE}"
            else _jg_mc_project_ns "${JANUSGRAPH_MC_PROJECT:-}"; ns="${REPLY}"; fi ;;
        external)
            export JG_HCD_NS="${JANUSGRAPH_HCD_NAMESPACE:-${JANUSGRAPH_NAMESPACE}}"
            export JG_HCD_CLUSTER="external" JG_HCD_DC="external" JG_DC_BASE=""
            export JG_HCD_DC_NAME="${JANUSGRAPH_HCD_LOCAL_DC:-}"
            export JG_HCD_SIZE="${JANUSGRAPH_EXTERNAL_DC_SIZE:-3}"
            export JG_HCD_SERVER_TYPE="${JANUSGRAPH_EXTERNAL_SERVER_TYPE:-hcd}"
            export JG_HCD_VERSION="${JANUSGRAPH_EXTERNAL_HCD_VERSION:-}"
            export JG_SUPERUSER_SECRET="${JANUSGRAPH_EXTERNAL_SUPERUSER_SECRET:-}"
            export JG_CQL_HOST="${JANUSGRAPH_EXTERNAL_CQL_HOST:-}" JG_CQL_PORT="${JANUSGRAPH_EXTERNAL_CQL_PORT}"
            [[ -n "${JG_CQL_HOST}" ]] || jg_die "JANUSGRAPH_EXTERNAL_CQL_HOST is empty."
            jg_info "Backend: external CQL ${JG_CQL_HOST}:${JG_CQL_PORT} (DC '${JG_HCD_DC_NAME}', ${JG_HCD_SIZE} node(s))"
            return 0 ;;
        *) jg_die "JANUSGRAPH_BACKEND must be wxd, mc or external (got '${JANUSGRAPH_BACKEND:-}')." ;;
    esac
    [[ -n "${dc}" ]] && { _jg_dc_resource "${ns}" "${dc}"; dc="${REPLY}"; }
    mc_resolve_datacenter "${ns}" "${dc}"
    json="$(oc get cassandradatacenters.cassandra.datastax.com "${MC_DB_DC}" -n "${MC_DB_PROJECT}" -o json 2>/dev/null)" \
        || jg_die "Cannot read CassandraDatacenter ${MC_DB_PROJECT}/${MC_DB_DC}."
    export JG_HCD_NS="${MC_DB_PROJECT}" JG_HCD_CLUSTER="${MC_DB_CLUSTER}" JG_HCD_DC="${MC_DB_DC}" JG_HCD_DC_NAME="${MC_DB_DC_NAME}"
    export JG_SUPERUSER_SECRET="${MC_DB_SUPERUSER_SECRET}"
    export JG_HCD_SIZE="$(jq -r '.spec.size // 1' <<<"${json}")"
    export JG_HCD_SERVER_TYPE="$(jq -r '.spec.serverType // "cassandra"' <<<"${json}")"
    export JG_HCD_VERSION="$(jq -r '.spec.serverVersion // ""' <<<"${json}")"
    # cass-operator names services and MC the cqlsh deployment <cluster>-<dc resource>-*
    # (live: datastax606-dc606-service, hcd-hcd-db-service for resource hcd-db / datacenterName db).
    export JG_DC_BASE="${JG_HCD_CLUSTER:l}-${JG_HCD_DC:l}"
    export JG_CQL_HOST="${JG_DC_BASE}-service.${JG_HCD_NS}.svc" JG_CQL_PORT=9042
    jg_info "Backend ${JANUSGRAPH_BACKEND}: ${JG_HCD_NS}/${JG_HCD_DC} (DC '${JG_HCD_DC_NAME}', ${JG_HCD_SERVER_TYPE} ${JG_HCD_VERSION}, ${JG_HCD_SIZE} node(s)), CQL ${JG_CQL_HOST}:${JG_CQL_PORT}"
}

# HCD 2.0+ and JanusGraph 1.2+ only; an untested HCD 2.x version warns.
jg_check_compat() {
    local cat mm min allowed
    cat="$(_jg_catalog)"
    min="$(jq -r '.hcd_min // "2.0"' <<<"${cat}")"
    is-at-least 1.2 "${JANUSGRAPH_VERSION}" || jg_die "JanusGraph ${JANUSGRAPH_VERSION} is not supported; use 1.2.0 or newer."
    [[ "${JG_HCD_SERVER_TYPE:-}" == hcd ]] || jg_die "Server type '${JG_HCD_SERVER_TYPE:-unknown}' is not supported; JanusGraph needs HCD ${min} or newer."
    if [[ -z "${JG_HCD_VERSION:-}" ]]; then
        jg_warn "HCD version unknown (external backend) - make sure it is ${min} or newer."
        return 0
    fi
    is-at-least "${min}" "${JG_HCD_VERSION}" || jg_die "HCD ${JG_HCD_VERSION} is not supported; JanusGraph needs HCD ${min} or newer."
    mm="${JG_HCD_VERSION%.*}"
    allowed="$(jq -r --arg m "${mm}" '.hcd_compat[$m] // empty | join(" ")' <<<"${cat}")"
    if [[ -z "${allowed}" ]]; then
        jg_warn "HCD ${JG_HCD_VERSION} has no tested pairing - run the smoke test (3.1) after installing."
    elif [[ " ${allowed} " != *" ${JANUSGRAPH_VERSION} "* ]]; then
        jg_die "JanusGraph ${JANUSGRAPH_VERSION} is not paired with HCD ${mm}.x (supported: ${allowed})."
    elif ! jq -e --arg v "${JG_HCD_VERSION}" '(.hcd_tested // []) | index($v)' <<<"${cat}" >/dev/null; then
        jg_warn "HCD ${JG_HCD_VERSION} is not in the tested list - run the smoke test (3.1) after installing."
    fi
    return 0
}

# =============================================================================
# CQL
# =============================================================================
# jg_cql_exec <user-secret-ns> <user-secret> <cql-file>
# Run a CQL file as the user in that Secret (keys username/password), inside the
# HCD namespace. Stdin of oc exec = password line, then the CQL text.
jg_cql_exec() {
    local sns="$1" sec="$2" file="$3" user pw target container=""
    [[ "${JANUSGRAPH_BACKEND:-}" != external ]] \
        || jg_die "CQL from the scripts needs a wxd or mc backend (no cqlsh pod for external); run the CQL yourself."
    [[ -r "${file}" ]] || jg_die "CQL file ${file} not readable."
    user="$(mc_secret_value "${sns}" "${sec}" username)"
    pw="$(mc_secret_value "${sns}" "${sec}" password)"
    [[ -n "${user}" && -n "${pw}" ]] || jg_die "Secret ${sns}/${sec} has no username/password."
    if oc get deployment "${JG_DC_BASE}-cqlsh" -n "${JG_HCD_NS}" >/dev/null 2>&1; then
        target="deploy/${JG_DC_BASE}-cqlsh"
        { print -r -- "${pw}"; cat "${file}"; } | oc exec -i -n "${JG_HCD_NS}" "${target}" -- \
            sh -c 'read -r P; HOME=/tmp exec /opt/cqlsh-astra/bin/cqlsh --cqlshrc /dev/null -u "$1" -p "$P" "$2" "$3"' \
            _ "${user}" "${JG_CQL_HOST}" "${JG_CQL_PORT}"
    else
        target="$(oc get pods -n "${JG_HCD_NS}" -l "cassandra.datastax.com/cluster=${JG_HCD_CLUSTER}" -o json 2>/dev/null \
            | jq -r '.items[]? | select(any(.status.conditions[]?; .type == "Ready" and .status == "True")) | .metadata.name' | head -1)"
        [[ -n "${target}" ]] || jg_die "No cqlsh deployment ${JG_DC_BASE}-cqlsh and no ready HCD pod in ${JG_HCD_NS}."
        { print -r -- "${pw}"; cat "${file}"; } | oc exec -i -n "${JG_HCD_NS}" "${target}" -c cassandra -- \
            sh -c 'read -r P; HOME=/tmp exec cqlsh -u "$1" -p "$P" "$2" "$3"' \
            _ "${user}" "${JG_CQL_HOST}" "${JG_CQL_PORT}"
    fi
}

# Run CQL text (argument) as the HCD superuser -> stdout.
_jg_cql_super() {
    local tmp rc=0
    tmp="$(h_private_tmpdir "${TMPDIR:-/tmp}")"
    print -r -- "$1" > "${tmp}/q.cql"
    jg_cql_exec "${JG_HCD_NS}" "${JG_SUPERUSER_SECRET}" "${tmp}/q.cql" || rc=$?
    rm -rf "${tmp}"
    return ${rc}
}

# First data cell of a one-column cqlsh result (the line after the dashes).
_jg_cql_first_value() {
    awk '/^-+(\+-+)*$/ { getline; gsub(/^[ \t]+|[ \t]+$/, ""); print; exit }'
}

jg_discover_local_dc() {
    local found
    if [[ -n "${JANUSGRAPH_HCD_LOCAL_DC:-}" ]]; then
        found="${JANUSGRAPH_HCD_LOCAL_DC}"
        [[ -n "${JG_HCD_DC_NAME:-}" && "${JG_HCD_DC_NAME}" != "${found}" ]] \
            && jg_warn "JANUSGRAPH_HCD_LOCAL_DC=${found} differs from the datacenter name '${JG_HCD_DC_NAME}' - using ${found}."
    else
        [[ "${JANUSGRAPH_BACKEND:-}" != external ]] || jg_die "Set JANUSGRAPH_HCD_LOCAL_DC for the external backend."
        found="$(_jg_cql_super "SELECT data_center FROM system.local;" | _jg_cql_first_value)"
        [[ -n "${found}" ]] || jg_die "Could not read data_center from system.local on ${JG_CQL_HOST}."
        [[ -n "${JG_HCD_DC_NAME:-}" && "${JG_HCD_DC_NAME}" != "${found}" ]] \
            && jg_warn "HCD reports data center '${found}', the CassandraDatacenter says '${JG_HCD_DC_NAME}' - using '${found}'."
    fi
    export JG_NTS_DC="${found}"
    if [[ "${JANUSGRAPH_CQL_ROUTE}" == gateway ]]; then
        export JG_LOCAL_DC="${JG_GATEWAY_LOCAL_DC:-dc1}"
    else
        export JG_LOCAL_DC="${found}"
    fi
    jg_info "Local data center: ${JG_LOCAL_DC} (replication uses '${JG_NTS_DC}')"
}

jg_rf() {
    local want="${JANUSGRAPH_RF:-3}" size="${JG_HCD_SIZE:-1}"
    [[ "${want}" == <-> && "${size}" == <-> ]] || jg_die "JANUSGRAPH_RF (${want}) and the DC size (${size}) must be numbers."
    export JG_RF=$(( want < size ? want : size ))
    (( JG_RF >= 1 )) || jg_die "Replication factor resolved to ${JG_RF}."
    (( JG_RF < 3 )) && jg_warn "Replication factor ${JG_RF} (DC has ${size} node(s)): JanusGraph data is not highly available."
    return 0
}

# =============================================================================
# Image and rendering
# =============================================================================
jg_image_ref() {
    local digest host
    digest="$(_jg_catalog | jq -r --arg v "${JANUSGRAPH_VERSION}" '.images[$v] // empty')"
    [[ -n "${digest}" ]] || jg_die "No image digest for JanusGraph ${JANUSGRAPH_VERSION} in version_catalog.json (janusgraph.images)."
    case "${JANUSGRAPH_IMAGE_SOURCE}" in
        public) export JG_IMAGE="docker.io/janusgraph/janusgraph@${digest}" ;;
        private|local)
            host="${JANUSGRAPH_PRIVATE_REGISTRY_HOST:-}"
            [[ -n "${host}" ]] || jg_die "JANUSGRAPH_IMAGE_SOURCE=${JANUSGRAPH_IMAGE_SOURCE} needs JANUSGRAPH_PRIVATE_REGISTRY_HOST (registry_overrides.sh)."
            export JG_IMAGE="${host}/${JANUSGRAPH_REGISTRY_PATH:-janusgraph}/janusgraph@${digest}" ;;
        *) jg_die "JANUSGRAPH_IMAGE_SOURCE must be public, private or local (got '${JANUSGRAPH_IMAGE_SOURCE}')." ;;
    esac
}

# jg_render <template.j2> <out>: values = every JANUSGRAPH_* / JG_* env var. Output mode 0600.
jg_render() {
    local tpl="$1" out="$2" py="${_CP4D_REPO_ROOT}/.venv/bin/python"
    [[ -x "${py}" ]] || py=python3
    mkdir -p "${out:h}"
    ( umask 077; "${py}" "${_CP4D_REPO_ROOT}/src/helpers/janusgraph_render.py" --template "${tpl}" --out "${out}" ) \
        || jg_die "Rendering ${tpl:t} failed."
    chmod 600 "${out}"
}

# =============================================================================
# Gremlin (through a JanusGraph pod; credentials read inside the pod)
# =============================================================================
# Ready pods of the instance, one name per line.
jg_pods() {
    oc get pods -n "${JANUSGRAPH_NAMESPACE}" -l "${JG_INSTANCE_SELECTOR}" -o json 2>/dev/null \
        | jq -r '.items[]? | select(.metadata.deletionTimestamp == null)
            | select(any(.status.conditions[]?; .type == "Ready" and .status == "True")) | .metadata.name'
}

_jg_first_pod() {
    REPLY="$(jg_pods | head -1)"
    [[ -n "${REPLY}" ]] || jg_die "No ready JanusGraph pod in ${JANUSGRAPH_NAMESPACE} (${JG_INSTANCE_SELECTOR})."
}

# jg_gremlin <pod> <groovy-file> [bindings-json] -> result data as plain JSON (one line).
jg_gremlin() {
    local pod="${1#pod/}" file="$2" bindings="${3:-}" resp code
    [[ -n "${bindings}" ]] || bindings='{}'
    [[ -r "${file}" ]] || jg_die "Gremlin script ${file} not readable."
    resp="$(jq -n --rawfile g "${file}" --argjson b "${bindings}" '{gremlin: $g, bindings: $b}' \
        | oc exec -i -n "${JANUSGRAPH_NAMESPACE}" "${pod}" -- sh -c \
            'curl -s -m 150 -u "$(cat /etc/opt/jg-gremlin/username):$(cat /etc/opt/jg-gremlin/password)" -H "Content-Type: application/json" --data-binary @- http://localhost:8182')" \
        || jg_die "Gremlin request to ${pod} failed (${file:t})."
    code="$(jq -r '.status.code // empty' <<<"${resp}" 2>/dev/null || true)"
    case "${code}" in
        200) jq -c "${_JG_UNWRAP} .result.data | u" <<<"${resp}" ;;
        204) print -r -- '[]' ;;
        *)   jg_die "Gremlin ${file:t} on ${pod}: status ${code:-none}: $(jq -r '.status.message // .message // empty' <<<"${resp}" 2>/dev/null | cut -c1-300)" ;;
    esac
}

_jg_groovy() {
    REPLY="${JG_GROOVY_DIR}/$1.groovy"
    [[ -r "${REPLY}" ]] || jg_die "Missing ${REPLY#${_CP4D_REPO_ROOT}/}."
}

# Graph names, one per line.
jg_graph_names() {
    _jg_first_pod; local pod="${REPLY}"
    _jg_groovy graph_names
    jg_gremlin "${pod}" "${REPLY}" | jq -r '(if (length == 1 and (.[0] | type) == "array") then .[0] else . end)[]'
}

_jg_valid_graph_name() {
    [[ "$1" =~ '^[a-z][a-z0-9_]{0,47}$' ]] || jg_die "Graph name '$1' must match [a-z][a-z0-9_]{0,47} (it becomes a keyspace)."
    [[ "$1" != (system*|${JANUSGRAPH_KEYSPACE_PREFIX}_configmgmt|${JANUSGRAPH_KEYSPACE_PREFIX}_credentials|reaper_db|data_endpoint_auth) ]] \
        || jg_die "Graph name '$1' is reserved."
}

# Keyspace names on the HCD cluster, one per line.
_jg_keyspaces() {
    _jg_cql_super "SELECT keyspace_name FROM system_schema.keyspaces;" \
        | awk 'f && NF == 1 && $1 !~ /^\(/ { print $1 } /^-+$/ { f = 1 }'
}

# jg_graph_create <name>: one graph per call, idempotent, verified.
# True when this instance's CQL role holds permissions on keyspace <ks> (it created it, e.g. an interrupted create).
_jg_role_owns_keyspace() {
    local role="${JANUSGRAPH_CQL_USER:-${JANUSGRAPH_KEYSPACE_PREFIX}}" out
    out="$(_jg_cql_super "LIST ALL PERMISSIONS OF \"${role}\";")" || return 1
    print -r -- "${out}" | grep -qE "<keyspace ${1}>"    # grep -q after a pipe would trip pipefail (SIGPIPE)
}

jg_graph_create() {
    local name="$1" pod names out dir="" try attempts=4
    _jg_valid_graph_name "${name}"
    _jg_first_pod; pod="${REPLY}"
    names="$(jg_graph_names)"
    if ! print -r -- "${names}" | grep -qx "${name}"; then
        if _jg_keyspaces | grep -qx "${name}"; then
            _jg_role_owns_keyspace "${name}" \
                && jg_info "Keyspace '${name}' exists from an interrupted create by this instance - completing it." \
                || jg_die "Keyspace '${name}' already exists and is not a graph of ${JANUSGRAPH_NAME} - pick another name."
        fi
    fi
    [[ "${JANUSGRAPH_INDEX_BACKEND}" == lucene ]] && dir="${JG_INDEX_DIR_ROOT}"
    _jg_groovy create_graph
    # On a multi-node DC a table can be used before every node has it ("table ... does not exist"): retry,
    # create is idempotent and finishes what the failed attempt left.
    for (( try = 1; try <= attempts; try++ )); do
        if out="$(jg_gremlin "${pod}" "${REPLY}" "$(jq -cn --arg n "${name}" --arg d "${dir}" '{name: $n, indexDirRoot: $d}')" 2>&1)"; then
            out="$(print -r -- "${out}" | jq -r '.[0] // empty' 2>/dev/null)"; break
        fi
        if (( try < attempts )) && print -r -- "${out}" | grep -qE 'does not exist|not .*available|schema'; then
            jg_warn "Graph ${name}: attempt ${try}/${attempts} hit a schema race (${out[1,120]}); retrying in 15 s"
            sleep 15
        else
            jg_die "${out}"
        fi
    done
    jg_graph_names | grep -qx "${name}" || jg_die "Graph ${name} is not listed after create (${out:-no answer})."
    _jg_keyspaces | grep -qx "${name}" || jg_die "Graph ${name} has no keyspace after create."
    jg_info "Graph ${name}: ${out:-created}"
}

# jg_graph_drop <name> [--restart]: drop on one pod, evict on all others (gap G36).
jg_graph_drop() {
    local name="$1" restart=false pod out
    [[ "${2:-}" == --restart ]] && restart=true
    _jg_valid_graph_name "${name}"
    local -a pods=("${(@f)$(jg_pods)}")
    pods=(${pods:#})
    (( ${#pods} )) || jg_die "No ready JanusGraph pod in ${JANUSGRAPH_NAMESPACE}."
    _jg_groovy drop_graph
    out="$(jg_gremlin "${pods[1]}" "${REPLY}" "$(jq -cn --arg n "${name}" '{name: $n}')" | jq -r '.[0] // empty')"
    jg_info "Graph ${name} on ${pods[1]}: ${out:-dropped}"
    _jg_groovy evict_graph
    for pod in "${pods[@]:1}"; do
        out="$(jg_gremlin "${pod}" "${REPLY}" "$(jq -cn --arg n "${name}" '{name: $n}')" | jq -r '.[0] // empty')"
        jg_info "  ${pod}: ${out:-evicted}"
    done
    if ${restart}; then
        oc rollout restart "deployment/${JANUSGRAPH_NAME}" -n "${JANUSGRAPH_NAMESPACE}" >/dev/null
        jg_info "Rolling restart of ${JANUSGRAPH_NAME} started (clears the ${name}_traversal binding)."
    elif (( ${#pods} > 1 )); then
        jg_warn "The ${name}_traversal binding stays on the other pods until they restart (pass --restart)."
    fi
}

# Force-close instances of pods that no longer exist (gap G18).
jg_close_stale() {
    local live pod
    _jg_first_pod; pod="${REPLY}"
    live="$(jg_pods | jq -Rsc 'split("\n") | map(select(length > 0))')"
    _jg_groovy close_stale
    jg_gremlin "${pod}" "${REPLY}" "$(jq -cn --argjson l "${live}" '{live: $l}')" | jq -c '.[0] // {}'
}

# jg_keyspace_rf_check [keyspace...]: compare replication with {JG_NTS_DC: JG_RF}.
# Defaults: the instance's configmgmt/credentials keyspaces and JANUSGRAPH_GRAPHS.
# Warns per drifted keyspace; REPLY = number of drifted keyspaces.
jg_keyspace_rf_check() {
    local -a kss=("$@")
    (( ${#kss} )) || kss=("${JANUSGRAPH_KEYSPACE_PREFIX}_configmgmt" "${JANUSGRAPH_KEYSPACE_PREFIX}_credentials" ${(s:,:)JANUSGRAPH_GRAPHS:-})
    local rows drift
    rows="$(_jg_cql_super "SELECT keyspace_name, replication FROM system_schema.keyspaces;")"
    drift="$(print -r -- "${rows}" | python3 -c '
import ast, sys
want_dc, want_rf, names = sys.argv[1], sys.argv[2], sys.argv[3:]
rows = {}
for line in sys.stdin:
    if "|" not in line:
        continue
    k, _, rep = line.partition("|")
    k = k.strip()
    try:
        rows[k] = ast.literal_eval(rep.strip())
    except Exception:
        continue
for n in names:
    r = rows.get(n)
    if r is None:
        print(f"{n}: not found")
    elif not r.get("class", "").endswith("NetworkTopologyStrategy") or {x: y for x, y in r.items() if x != "class"} != {want_dc: want_rf}:
        print(f"{n}: {r}")
' "${JG_NTS_DC}" "${JG_RF}" "${kss[@]}")"
    if [[ -n "${drift}" ]]; then
        local line
        for line in "${(@f)drift}"; do jg_warn "Replication drift (want NTS {'${JG_NTS_DC}': '${JG_RF}'}) - ${line}"; done
        REPLY="${#${(@f)drift}}"
    else
        REPLY=0
        jg_info "Replication OK on ${#kss} keyspace(s): NTS {'${JG_NTS_DC}': '${JG_RF}'}"
    fi
    return 0
}

# =============================================================================
# Step support (scripts/install_janusgraph/ steps; contract section 10)
# =============================================================================
export JG_DRY_RUN=false
typeset -ga JG_ARGS=()

# jg_parse_args "$@": takes --dry-run and --backend X, leaves the rest in JG_ARGS.
jg_parse_args() {
    JG_DRY_RUN=false; JG_ARGS=()
    while (( $# )); do
        case "$1" in
            --dry-run) JG_DRY_RUN=true; shift ;;
            --backend) export JANUSGRAPH_BACKEND="${2:?--backend needs wxd, mc or external}"; shift 2 ;;
            *)         JG_ARGS+=("$1"); shift ;;
        esac
    done
}

# Defaults that every step and template needs.
jg_defaults() {
    export JANUSGRAPH_GRAPHS="${JANUSGRAPH_GRAPHS:-graph}"
    export JANUSGRAPH_CQL_USER="${JANUSGRAPH_CQL_USER:-${JANUSGRAPH_KEYSPACE_PREFIX}}"
    export JANUSGRAPH_GREMLIN_USER="${JANUSGRAPH_GREMLIN_USER:-admin}"
    export JANUSGRAPH_ENDPOINT_MODE="${JANUSGRAPH_ENDPOINT_MODE:-local}"
    [[ "${JANUSGRAPH_CQL_USER}" =~ '^[a-z][a-z0-9_]{0,47}$' ]] || jg_die "JANUSGRAPH_CQL_USER '${JANUSGRAPH_CQL_USER}' must match [a-z][a-z0-9_]{0,47}."
    [[ "${JANUSGRAPH_ENDPOINT_MODE}" == (local|public|both) ]] || jg_die "JANUSGRAPH_ENDPOINT_MODE must be local, public or both (got '${JANUSGRAPH_ENDPOINT_MODE}')."
    local g
    for g in ${(s:,:)JANUSGRAPH_GRAPHS}; do _jg_valid_graph_name "${g// /}"; done
}

# No HCD datacenter yet: say what to do next (short, UI or script) and exit 3 (= skipped).
jg_require_target() {
    local ns="" count
    case "${JANUSGRAPH_BACKEND:-}" in
        wxd) ns="${JANUSGRAPH_HCD_NAMESPACE:-${PROJECT_CPD_INST_OPERANDS:-}}" ;;
        mc)
            if [[ -n "${JANUSGRAPH_HCD_NAMESPACE:-}" ]]; then ns="${JANUSGRAPH_HCD_NAMESPACE}"
            else
                ns="$(oc get namespaces -l mission-control.datastax.com/is-project=true -o json 2>/dev/null \
                    | jq -r --arg p "${JANUSGRAPH_MC_PROJECT:-}" '.items[]? | select(.metadata.name == $p
                        or (.metadata.annotations["mission-control.datastax.com/project-name"] // "") == $p) | .metadata.name' | head -1)"
            fi ;;
        *) return 0 ;;
    esac
    count=0
    [[ -n "${ns}" ]] && count="$(oc get cassandradatacenters.cassandra.datastax.com -n "${ns}" -o name 2>/dev/null | grep -c . || true)"
    (( count > 0 )) && return 0
    local next="scripts/install_janusgraph/0_x_full_quick_install_script/full_janusgraph_installprocess.sh --target-cluster <name>"
    if [[ "${JANUSGRAPH_BACKEND}" == mc ]]; then
        print -r -- "[janusgraph] skipped: no HCD datacenter found in project ${JANUSGRAPH_MC_PROJECT:-?}." >&2
        print -r -- "  Create one in the Mission Control UI (project ${JANUSGRAPH_MC_PROJECT:-?} -> Create cluster) or run:" >&2
        print -r -- "    scripts/install_datastax_mc_standalone/3_post_install/3.4_create_hcd_cluster.sh --project ${JANUSGRAPH_MC_PROJECT:-<project>}" >&2
    else
        print -r -- "[janusgraph] skipped: no HCD datacenter found in ${ns:-the HCD namespace}." >&2
        print -r -- "  Create one in the Mission Control UI or run:" >&2
        print -r -- "    scripts/install_cloud_pak_for_data/4.5_service_instance_setups/4.5_provision_datastax_hcd.sh" >&2
    fi
    print -r -- "  Then: ${next}" >&2
    exit 3
}

# Resolve everything a step needs about the HCD target and image.
jg_load_target() {
    jg_defaults
    jg_require_target
    jg_resolve_backend
    jg_check_compat
    jg_discover_local_dc
    jg_rf
    jg_image_ref
}

jg_ensure_namespace() {
    oc get namespace "${JANUSGRAPH_NAMESPACE}" >/dev/null 2>&1 && return 0
    if ${JG_DRY_RUN}; then jg_info "(dry run) would create namespace ${JANUSGRAPH_NAMESPACE}"; return 0; fi
    oc apply -f - >/dev/null <<YAML
apiVersion: v1
kind: Namespace
metadata:
  name: ${JANUSGRAPH_NAMESPACE}
  labels:
    app.kubernetes.io/managed-by: janusgraph-scripts
    app.kubernetes.io/part-of: janusgraph
YAML
    jg_info "Namespace ${JANUSGRAPH_NAMESPACE} created"
}

# jg_secret <name> <key> -> value (empty when missing).
jg_secret() { mc_secret_value "${JANUSGRAPH_NAMESPACE}" "$1" "$2" 2>/dev/null || true; }

# jg_ensure_secret <name> <key>...: create Secret <name> in the JanusGraph namespace only when
# it is missing. A key's value is $JG_SV_<key> when set, else a random 24-character one.
# Values travel through env into jq and oc's stdin, never argv. Returns 0 either way.
jg_ensure_secret() {
    local name="$1" k json; shift
    if oc get secret "${name}" -n "${JANUSGRAPH_NAMESPACE}" >/dev/null 2>&1; then
        jg_info "Secret ${name} exists - kept"; return 0
    fi
    if ${JG_DRY_RUN}; then jg_info "(dry run) would create Secret ${name} (keys: $*)"; return 0; fi
    for k in "$@"; do
        [[ -n "${(P)${:-JG_SV_${k}}:-}" ]] || export "JG_SV_${k}=$(h_random_password 24)"
    done
    json="$(jq -n --arg n "${name}" --arg ns "${JANUSGRAPH_NAMESPACE}" --arg inst "${JANUSGRAPH_NAME}" --args \
        '{apiVersion: "v1", kind: "Secret",
          metadata: {name: $n, namespace: $ns, labels: {"app.kubernetes.io/managed-by": "janusgraph-scripts",
            "app.kubernetes.io/instance": $inst, "app.kubernetes.io/part-of": "janusgraph"}},
          type: "Opaque",
          data: ([$ARGS.positional[] as $k | {($k): (env["JG_SV_" + $k] | @base64)}] | add)}' "$@")"
    print -r -- "${json}" | oc apply -f - >/dev/null
    for k in "$@"; do unset "JG_SV_${k}"; done
    jg_info "Secret ${name} created"
}

# Passwords for rendering (placeholders in a dry run, so rendered files hold no secret).
jg_export_passwords() {
    if ${JG_DRY_RUN} && ! oc get secret "${JANUSGRAPH_NAME}-cql" -n "${JANUSGRAPH_NAMESPACE}" >/dev/null 2>&1; then
        export JG_CQL_PASSWORD="<generated-at-install>" JG_GREMLIN_PASSWORD="<generated-at-install>" JG_HMAC_SECRET="<generated-at-install>"
        return 0
    fi
    export JG_CQL_PASSWORD="$(jg_secret "${JANUSGRAPH_NAME}-cql" password)"
    export JG_GREMLIN_PASSWORD="$(jg_secret "${JANUSGRAPH_NAME}-gremlin" password)"
    export JG_HMAC_SECRET="$(jg_secret "${JANUSGRAPH_NAME}-gremlin" hmacSecret)"
    [[ -n "${JG_CQL_PASSWORD}" ]] || jg_die "Secret ${JANUSGRAPH_NAME}-cql not found - run 1.1_prepare_hcd_role.sh."
    [[ -n "${JG_GREMLIN_PASSWORD}" && -n "${JG_HMAC_SECRET}" ]] || jg_die "Secret ${JANUSGRAPH_NAME}-gremlin not found - run 2.0_prepare_namespace.sh."
}

# Directory for rendered files (0700), REPLY = path.
jg_rendered_dir() {
    REPLY="${JG_CONFIG_DIR}/rendered/${JANUSGRAPH_NAME}"
    ( umask 077; mkdir -p "${REPLY}" ); chmod 700 "${JG_CONFIG_DIR}/rendered" "${REPLY}" 2>/dev/null || true
}

# Replicas the Deployment will really have (Lucene forces 1).
jg_effective_replicas() {
    [[ "${JANUSGRAPH_INDEX_BACKEND}" == lucene ]] && { REPLY=1; return 0; }
    REPLY="${JANUSGRAPH_REPLICAS:-1}"
}

# jg_wait_deployment <timeout-s>: rollout done when updated = ready = available = desired; progress every 10 s.
jg_wait_deployment() {
    local timeout="${1:-600}" start=${SECONDS} out gen obs want upd rdy avl pct
    while true; do
        out="$(oc get deployment "${JANUSGRAPH_NAME}" -n "${JANUSGRAPH_NAMESPACE}" \
            -o jsonpath='{.metadata.generation} {.status.observedGeneration} {.spec.replicas} {.status.updatedReplicas} {.status.readyReplicas} {.status.availableReplicas}' 2>/dev/null || true)"
        read -r gen obs want upd rdy avl <<<"${out}"
        want="${want:-1}"; upd="${upd:-0}"; rdy="${rdy:-0}"; avl="${avl:-0}"
        pct=$(( want > 0 ? rdy * 100 / want : 100 ))
        if [[ "${gen:-x}" == "${obs:-y}" ]] && (( upd == want && rdy == want && avl == want )); then
            jg_info "Deployment ${JANUSGRAPH_NAME}: ${rdy}/${want} ready (100%)"; return 0
        fi
        jg_info "Deployment ${JANUSGRAPH_NAME}: ${rdy}/${want} ready (${pct}%), updated ${upd}, $(( SECONDS - start ))s"
        (( SECONDS - start >= timeout )) && jg_die "Deployment ${JANUSGRAPH_NAME} not ready after ${timeout}s: oc get pods -n ${JANUSGRAPH_NAMESPACE}; oc logs -n ${JANUSGRAPH_NAMESPACE} deploy/${JANUSGRAPH_NAME}"
        sleep 10
    done
}

# Gateway route: gateway CqlConnectivity name (resource name) -> REPLY.
jg_gateway_name() { REPLY="${JANUSGRAPH_CQL_GATEWAY_NAME:-${JG_HCD_DC}-cql}"; }

# jg_write_instance_details KEY=VALUE...: wxd -> the CP4D instance-details store (+ vault), else the janusgraph config dir.
jg_write_instance_details() {
    local f kv
    if [[ "${JANUSGRAPH_BACKEND}" == wxd && -n "${CONFIG_DIR:-}" ]]; then
        h_write_instance_details janusgraph "${JANUSGRAPH_NAME}" "${JANUSGRAPH_NAMESPACE}" "$@"
        return
    fi
    f="${JG_CONFIG_DIR}/managed-service-instances/janusgraph/${JANUSGRAPH_NAME}-instance_details.sh"
    ( umask 077; mkdir -p "${f:h}" )
    chmod 700 "${f:h}"
    (
        umask 077
        print -r -- "# janusgraph instance ${JANUSGRAPH_NAME} in ${JANUSGRAPH_NAMESPACE}, written by ${ZSH_ARGZERO:t} on $(date -u +%Y-%m-%dT%H:%M:%SZ)"
        for kv in "$@"; do [[ "${kv}" == *=* ]] && print -r -- "export ${kv%%=*}=${(qq)${kv#*=}}"; done
    ) > "${f}.tmp.$$"
    chmod 600 "${f}.tmp.$$"; mv -f "${f}.tmp.$$" "${f}"
    REPLY="${f}"
}
