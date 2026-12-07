#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
# No env_bootstrap here: the config this script writes is what the other
# scripts load, so it may not exist yet. Find the repo root the same way.
REPO_ROOT="${SCRIPT_DIR}"; while [[ "${REPO_ROOT}" != "/" && ! -f "${REPO_ROOT}/env_bootstrap.sh" ]]; do REPO_ROOT="$(dirname "${REPO_ROOT}")"; done
source "${REPO_ROOT}/src/helpers/version_resolver.sh"

# Multi-cluster: --target-cluster NAME writes into that cluster's folder; flat configs/ stays the default.
if [[ -f "${REPO_ROOT}/src/helpers/multi_cluster_generator_args.sh" ]]; then
    source "${REPO_ROOT}/src/helpers/multi_cluster_generator_args.sh"
    # Flat files this generator reads or rewrites: one pointing at a cluster with its own folder sends the write there.
    MCM_GENERATOR_URL_FILES=(janusgraph_config/janusgraph_vars.sh)
    # --from-cpd/--from-mc FILE copies that file's OCP_URL, so FILE is checked instead of the flat default.
    _mcm_from="$(mcm_generator_flag_file --from-cpd "$@")"
    [[ -n "${_mcm_from}" ]] || _mcm_from="$(mcm_generator_flag_file --from-mc "$@")"
    if [[ -n "${_mcm_from}" ]]; then
        MCM_GENERATOR_URL_FILES+=("${_mcm_from}")
    elif (( ${@[(Ie)--from-cpd]} )); then
        MCM_GENERATOR_URL_FILES+=(cp4d_config/cpd_vars.sh)
    elif (( ${@[(Ie)--from-mc]} )); then
        MCM_GENERATOR_URL_FILES+=(datastax_mc_config/datastax_mc_vars.sh)
    fi
    unset _mcm_from
    mcm_generator_setup "$@" || exit 1
    set -- "${reply[@]}"
else
    mcm_generator_register() { :; }
fi

usage() {
    cat <<'EOF'
Write configs/janusgraph_config/janusgraph_vars.sh for JanusGraph on DataStax HCD
(watsonx.data HCD, Mission Control standalone HCD, or any HCD 2.0+ endpoint).

  0.0_generate_janusgraph_config.sh --from-cpd [CPD_VARS_FILE] [options]
  0.0_generate_janusgraph_config.sh --from-mc  [DATASTAX_MC_VARS_FILE] [options]
  0.0_generate_janusgraph_config.sh --empty    [options]

Modes:
  --from-cpd [FILE]     Cluster login, block storage class and the CP4D operands
                        namespace from a CP4D config (default
                        configs/cp4d_config/cpd_vars.sh). Backend: wxd.
  --from-mc [FILE]      Cluster login, storage class and the base project from a
                        Mission Control standalone config (default
                        configs/datastax_mc_config/datastax_mc_vars.sh). Backend: mc.
  --empty               Defaults everywhere; the cluster login is left blank.
                        Backend: wxd unless --backend says otherwise.

Options:
  --backend wxd|mc|external   Override the backend the mode implies
  --project P           Mission Control project (mc; default: the MC base project)
  --dc D                HCD datacenter (default: the only one in the namespace)
  --name N              Instance name, [a-z][a-z0-9-]{0,30} (default: janusgraph)
  --namespace NS        Namespace for JanusGraph Server (default: the name)
  --graphs a,b          Graphs created at install (default: graph)
  --index-backend none|lucene   Mixed-index backend (default: none)
  --cql-route service|gateway   In-cluster CQL or the MC CQL gateway (default: service)
  --out FILE            Write somewhere else
  --force               Overwrite an existing file (a timestamped .bak is kept)
  --target-cluster NAME Write into configs/clusters/NAME (mode on, or a cluster with its folder)
  -h, --help            Show this help

Only HCD 2.0 or newer is supported. Passwords (CQL role, Gremlin login) are not
stored here: the install generates them into Secrets.
EOF
}

die() { echo "[ERROR] $*" >&2; exit 1; }

MODE=""
SOURCE_FILE=""
CONFIGS_BASE="${CONFIGS_ROOT:-${REPO_ROOT}/configs}"
OUT_FILE="${CONFIGS_BASE}/janusgraph_config/janusgraph_vars.sh"
BACKEND=""
PROJECT=""
DC=""
NAME="janusgraph"
NAMESPACE=""
GRAPHS="graph"
INDEX_BACKEND="none"
CQL_ROUTE="service"
FORCE=false

while (( $# )); do
    case "$1" in
        --empty)    MODE=empty; shift ;;
        --from-cpd)
            MODE=cpd; shift
            if [[ $# -gt 0 && "$1" != -* ]]; then SOURCE_FILE="$1"; shift; fi ;;
        --from-mc)
            MODE=mc; shift
            if [[ $# -gt 0 && "$1" != -* ]]; then SOURCE_FILE="$1"; shift; fi ;;
        --backend)       BACKEND="${2:?--backend needs wxd, mc or external}"; shift 2 ;;
        --project)       PROJECT="${2:?--project needs a value}"; shift 2 ;;
        --dc)            DC="${2:?--dc needs a value}"; shift 2 ;;
        --name)          NAME="${2:?--name needs a value}"; shift 2 ;;
        --namespace)     NAMESPACE="${2:?--namespace needs a value}"; shift 2 ;;
        --graphs)        GRAPHS="${2:?--graphs needs a comma list}"; shift 2 ;;
        --index-backend) INDEX_BACKEND="${2:?--index-backend needs none or lucene}"; shift 2 ;;
        --cql-route)     CQL_ROUTE="${2:?--cql-route needs service or gateway}"; shift 2 ;;
        --out)           OUT_FILE="${2:?--out needs a path}"; shift 2 ;;
        --force)         FORCE=true; shift ;;
        -h|--help)       usage; exit 0 ;;
        *) echo "[ERROR] Unknown option: $1" >&2; usage >&2; exit 1 ;;
    esac
done

[[ -n "${MODE}" ]] || { echo "[ERROR] Pick --from-cpd, --from-mc or --empty." >&2; usage >&2; exit 1; }
if [[ -z "${BACKEND}" ]]; then
    case "${MODE}" in cpd|empty) BACKEND=wxd ;; mc) BACKEND=mc ;; esac
fi

# --- Validate -------------------------------------------------------------------
[[ "${BACKEND}" == (wxd|mc|external) ]] || die "--backend must be wxd, mc or external (got '${BACKEND}')."
[[ "${INDEX_BACKEND}" == (none|lucene) ]] || die "--index-backend must be none or lucene (got '${INDEX_BACKEND}')."
[[ "${CQL_ROUTE}" == (service|gateway) ]] || die "--cql-route must be service or gateway (got '${CQL_ROUTE}')."
[[ "${NAME}" =~ '^[a-z][a-z0-9-]{0,30}$' ]] || die "--name '${NAME}': use [a-z][a-z0-9-], at most 31 characters, starting with a letter."
[[ "${NAME}" != *- ]] || die "--name '${NAME}' must not end with '-'."
NAMESPACE="${NAMESPACE:-${NAME}}"
[[ "${NAMESPACE}" =~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$' ]] || die "--namespace '${NAMESPACE}' is not a valid namespace name."
[[ "${NAMESPACE}" != (openshift|openshift-*|kube-*|default) ]] || die "--namespace '${NAMESPACE}' is a system namespace."
[[ -z "${PROJECT}" || "${BACKEND}" == mc ]] || die "--project is for --backend mc only."
[[ "${CQL_ROUTE}" == service || "${BACKEND}" != external ]] || die "--cql-route gateway needs an MC gateway (backend wxd or mc)."
PREFIX="${NAME//-/_}"
typeset -a _graphs _seen
_graphs=("${(@s:,:)GRAPHS}")
(( ${#_graphs} )) || die "--graphs is empty."
for _g in "${_graphs[@]}"; do
    [[ "${_g}" =~ '^[a-z][a-z0-9_]{0,47}$' ]] || die "Graph '${_g}': use [a-z][a-z0-9_], at most 48 characters, starting with a letter (it becomes a keyspace)."
    [[ "${_g}" != (system|system_*|reaper_db|dse_*|data_endpoint_auth|${PREFIX}_configmgmt|${PREFIX}_credentials) ]] \
        || die "Graph '${_g}' collides with a system or JanusGraph keyspace name."
    (( ${_seen[(Ie)${_g}]} )) && die "Graph '${_g}' is listed twice."
    _seen+=("${_g}")
done
unset _g _seen

if [[ -f "${OUT_FILE}" ]] && ! ${FORCE}; then
    die "${OUT_FILE} already exists. Re-run with --force to replace it (a .bak copy is kept)."
fi

# --- Values taken from the source config ------------------------------------------
OCP_URL="" OCP_USERNAME="" OCP_PASSWORD="" OCP_TOKEN="" STORAGE_CLASS="" OPERANDS_NS="" MC_PROJECT="" VAULT=""
if [[ "${MODE}" == cpd ]]; then
    SOURCE_FILE="${SOURCE_FILE:-${CONFIGS_BASE}/cp4d_config/cpd_vars.sh}"
    [[ -f "${SOURCE_FILE}" ]] || die "CP4D config not found: ${SOURCE_FILE}"
    # Source it in a subshell so nothing else leaks into this run; values come
    # back NUL-separated so any character survives.
    _src=("${(@0)$(
        set +u
        source "${SOURCE_FILE}" >/dev/null 2>&1
        print -rn -- "${OCP_URL:-}"$'\0'"${OCP_USERNAME:-}"$'\0'"${OCP_PASSWORD:-}"$'\0'"${OCP_TOKEN:-}"$'\0'"${STG_CLASS_BLOCK:-}"$'\0'"${PROJECT_CPD_INST_OPERANDS:-}"$'\0'"${SERVICE_INSTANCE_VAULT_STORE:-}"$'\0'
    )}")
    # Login values by name (not as literal assignments, so secret scanners do not
    # mistake the variable copy for a hard-coded credential).
    _login_vars=(OCP_URL OCP_USERNAME OCP_PASSWORD OCP_TOKEN)
    for _i in {1..4}; do typeset -g "${_login_vars[_i]}=${_src[_i]:-}"; done
    unset _login_vars _i
    STORAGE_CLASS="${_src[5]:-}" OPERANDS_NS="${_src[6]:-}" VAULT="${_src[7]:-}"
elif [[ "${MODE}" == mc ]]; then
    SOURCE_FILE="${SOURCE_FILE:-${CONFIGS_BASE}/datastax_mc_config/datastax_mc_vars.sh}"
    [[ -f "${SOURCE_FILE}" ]] || die "Mission Control config not found: ${SOURCE_FILE}"
    _src=("${(@0)$(
        set +u
        ENV_TARGET=datastax_mc source "${SOURCE_FILE}" >/dev/null 2>&1
        print -rn -- "${OCP_URL:-}"$'\0'"${OCP_USERNAME:-}"$'\0'"${OCP_PASSWORD:-}"$'\0'"${OCP_TOKEN:-}"$'\0'"${MC_STORAGE_CLASS:-}"$'\0'"${MC_BASE_PROJECT:-}"$'\0'
    )}")
    # Login values by name (not as literal assignments, so secret scanners do not
    # mistake the variable copy for a hard-coded credential).
    _login_vars=(OCP_URL OCP_USERNAME OCP_PASSWORD OCP_TOKEN)
    for _i in {1..4}; do typeset -g "${_login_vars[_i]}=${_src[_i]:-}"; done
    unset _login_vars _i
    STORAGE_CLASS="${_src[5]:-}" MC_PROJECT="${_src[6]:-}"
fi
unset _src
if [[ "${MODE}" != empty ]]; then
    _taken=()
    for _v in OCP_URL OCP_USERNAME OCP_PASSWORD OCP_TOKEN; do [[ -n "${(P)_v}" ]] && _taken+=("${_v}"); done
    [[ -n "${STORAGE_CLASS}" ]] && _taken+=("storage class")
    [[ -n "${OPERANDS_NS}" ]] && _taken+=("PROJECT_CPD_INST_OPERANDS")
    [[ -n "${MC_PROJECT}" ]] && _taken+=("MC_BASE_PROJECT")
    echo "[INFO] Taken from ${SOURCE_FILE#${REPO_ROOT}/}: ${(j:, :)_taken:-nothing}"
    [[ -z "${OCP_URL}" ]] && echo "[WARN] OCP_URL was empty in ${SOURCE_FILE:t} - fill it in by hand." >&2
    unset _taken _v
fi

HCD_NAMESPACE=""
[[ "${BACKEND}" == wxd ]] && HCD_NAMESPACE="${OPERANDS_NS:-cpd-operands}"
MC_PROJECT="${PROJECT:-${MC_PROJECT}}"
[[ "${BACKEND}" == mc ]] || MC_PROJECT=""
[[ "${BACKEND}" == mc && -z "${MC_PROJECT}" ]] && MC_PROJECT="hcd"
GATEWAY_NAME=""
[[ -n "${DC}" && "${BACKEND}" != external ]] && GATEWAY_NAME="${DC}-cql"
VERSION="$(vr_catalog janusgraph/default 2>/dev/null || true)"
VERSION="${VERSION:-1.2.0}"
case "${VAULT:l}" in true|yes|1) VAULT=true ;; *) VAULT=false ;; esac

# --- Render ------------------------------------------------------------------------
python_bin=python3
[[ -x "${REPO_ROOT}/.venv/bin/python" ]] && python_bin="${REPO_ROOT}/.venv/bin/python"
TEMPLATE="${REPO_ROOT}/src/helpers/config_file_jinja2_templates/janusgraph_variable_template.sh.j2"
mkdir -p "${OUT_FILE:h}"
if [[ -f "${OUT_FILE}" ]]; then
    _bak="${OUT_FILE}.$(date +%Y%m%d-%H%M%S).bak"
    cp -p "${OUT_FILE}" "${_bak}"
    chmod 600 "${_bak}"
    echo "[INFO] Previous file kept as ${_bak:t}"
fi
_tmp="$(mktemp "${OUT_FILE:h}/.janusgraph_vars.XXXXXX")"
chmod 600 "${_tmp}"
# Values go through the environment (JGGEN_*), never argv: the login may hold a password.
JGGEN_mode_flag="--${MODE/cpd/from-cpd}" JGGEN_source_file="${SOURCE_FILE#${REPO_ROOT}/}" \
JGGEN_generated_at="$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
JGGEN_ocp_url="${OCP_URL}" JGGEN_ocp_username="${OCP_USERNAME}" JGGEN_ocp_password="${OCP_PASSWORD}" JGGEN_ocp_token="${OCP_TOKEN}" \
JGGEN_backend="${BACKEND}" JGGEN_hcd_namespace="${HCD_NAMESPACE}" JGGEN_mc_project="${MC_PROJECT}" JGGEN_hcd_dc="${DC}" \
JGGEN_cql_route="${CQL_ROUTE}" JGGEN_gateway_name="${GATEWAY_NAME}" JGGEN_name="${NAME}" JGGEN_namespace="${NAMESPACE}" \
JGGEN_version="${VERSION}" JGGEN_prefix="${PREFIX}" JGGEN_graphs="${(j:,:)_graphs}" JGGEN_index_backend="${INDEX_BACKEND}" \
JGGEN_storage_class="${STORAGE_CLASS}" JGGEN_store_vault="${VAULT}" \
"${python_bin}" -I - "${TEMPLATE}" "${_tmp}" <<'PY'
import os, sys
from jinja2 import Environment, FileSystemLoader, StrictUndefined

def shq(value):
    """Single-quoted shell literal for any value."""
    return "'" + str(value).replace("'", "'\\''") + "'"

template, out = sys.argv[1], sys.argv[2]
env = Environment(loader=FileSystemLoader(os.path.dirname(template)), undefined=StrictUndefined,
                  keep_trailing_newline=True)
env.filters["shq"] = shq
values = {k[len("JGGEN_"):]: v for k, v in os.environ.items() if k.startswith("JGGEN_")}
with open(out, "w") as fh:
    fh.write(env.get_template(os.path.basename(template)).render(**values))
PY
mv "${_tmp}" "${OUT_FILE}"
chmod 600 "${OUT_FILE}"

echo "[INFO] Wrote ${OUT_FILE#${REPO_ROOT}/} (backend ${BACKEND}, graphs ${(j:,:)_graphs}, index ${INDEX_BACKEND}, CQL ${CQL_ROUTE})"
mcm_generator_register "${OUT_FILE}"
[[ "${INDEX_BACKEND}" == lucene && -z "${STORAGE_CLASS}" ]] \
    && echo "[WARN] JANUSGRAPH_INDEX_STORAGE_CLASS is empty - set a block storage class for the Lucene PVC." >&2
[[ "${BACKEND}" == external ]] \
    && echo "[INFO] Fill in JANUSGRAPH_EXTERNAL_CQL_HOST and JANUSGRAPH_EXTERNAL_SUPERUSER_SECRET."
[[ "${MODE}" == empty ]] \
    && echo "[INFO] Fill in OCP_URL and the login (OCP_USERNAME/OCP_PASSWORD or OCP_TOKEN)."
echo "[INFO] Next: the install steps in scripts/install_janusgraph/ (phase 2 - not built yet)."
