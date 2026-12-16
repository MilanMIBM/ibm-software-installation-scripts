#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

SECONDS=0
trap '(( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
: "${ENV_TARGET:=confluent}"
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; source "${_b}/env_bootstrap.sh"; unset _b
source "${_CP4D_REPO_ROOT}/src/helpers/common_helpers.sh"
source "${_CP4D_REPO_ROOT}/src/helpers/confluent_helpers.sh"

# ==============================================================================
# Confluent Platform for Apache Flink - extra compute pools (Flink 2.3 / 1.19)
# ------------------------------------------------------------------------------
# Creates, deletes, lists or checks CMF compute pools next to the default pool
# (FLINK_COMPUTE_POOL, made by 1.1_flink_install.sh). A Flink 2.3 pool is what
# Flink 2.3-only SQL needs: AI functions, CREATE MODEL / ML_PREDICT, process
# table functions, batch statements. CMF 2.5 already ships the 2.3 compiler.
#
# The payload comes from src/helpers/confluent_flink_pool.py (same shape as the
# default pool); it is written to flink_vars/rendered/compute-pool-<name>.json
# and sent with the local confluent CLI to CMF (route or port-forward, as the
# other utilities). Both deploy modes: there is no compute-pool CR here.
#
# Pools are immutable (spec.type, and the CLI cannot update a pool): --create on
# an existing pool leaves it alone; delete it and create it again to change it.
#
# Usage:
#   ./x.5_flink_compute_pool.sh --create NAME [options] | --delete NAME [--force]
#                               | --list | --status NAME
#
# Options:
#   --create NAME          create the pool (idempotent: an existing one is kept)
#   --delete NAME          delete the pool; refused while statements still use it
#   --list                 every pool of FLINK_ENVIRONMENT
#   --status NAME          phase, type, version, image, statements using it
#   --flink-version V      2.3 (default) or 1.19
#   --image IMG            default: catalog flink/sql_image_2_3 (2.3) or
#                          FLINK_SQL_IMAGE (1.19)
#   --type T               SHARED (default) or DEDICATED
#   --slots N              task slots per TaskManager (default FLINK_TASK_SLOTS)
#   --jm-cpu C --jm-memory M --tm-cpu C --tm-memory M
#                          default FLINK_JOBMANAGER_* / FLINK_TASKMANAGER_*
#   --state pvc|none       pvc = checkpoints on FLINK_STATE_PVC_NAME like the
#                          default pool (default when FLINK_STATE_BACKEND=pvc)
#   --s3-secret NAME       Secret (AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY) the
#                          pool's Flink pods read S3 with (e.g. CMF artifacts);
#                          enables the image's flink-s3-fs-hadoop plugin
#   --s3-endpoint URL      S3 endpoint (e.g. http://s3.openshift-storage.svc:80)
#   --extra-plugins LIST   more built-in plugins to enable, comma list of jar
#                          names in /opt/flink/opt (a name without .jar gets
#                          -<image tag>.jar appended)
#   --wait                 after --create, wait until the pool is RUNNING (300 s)
#   --force                --delete even while statements use the pool
#   --yes                  no confirmation prompt for --delete
#   --dry-run              render and print (to a temp file, removed after),
#                          contact nothing, change nothing
#   -h, --help             this text
# ==============================================================================

ACTION=""
POOL=""
FLINK_VER="2.3"
IMAGE=""
POOL_TYPE="SHARED"
SLOTS="${FLINK_TASK_SLOTS:-2}"
JM_CPU="${FLINK_JOBMANAGER_CPU:-0.5}"
JM_MEM="${FLINK_JOBMANAGER_MEMORY:-1024m}"
TM_CPU="${FLINK_TASKMANAGER_CPU:-1.0}"
TM_MEM="${FLINK_TASKMANAGER_MEMORY:-2048m}"
STATE=""
S3_SECRET=""
S3_ENDPOINT=""
EXTRA_PLUGINS=""
WAIT=false
FORCE=false
ASSUME_YES=false
DRY_RUN=false

_x5_action() {   # <action> <name>
    [[ -z "${ACTION}" ]] || { echo "[ERROR] Give only one of --create, --delete, --list, --status." >&2; exit 1; }
    ACTION="$1"; POOL="${2:-}"
}

while (( $# > 0 )); do
    case "$1" in
        --create)        h_need_value "$1" "${2:-}"; _x5_action create "$2"; shift 2 ;;
        --delete)        h_need_value "$1" "${2:-}"; _x5_action delete "$2"; shift 2 ;;
        --status)        h_need_value "$1" "${2:-}"; _x5_action status "$2"; shift 2 ;;
        --list)          _x5_action list ""; shift ;;
        --flink-version) h_need_value "$1" "${2:-}"; FLINK_VER="$2"; shift 2 ;;
        --image)         h_need_value "$1" "${2:-}"; IMAGE="$2"; shift 2 ;;
        --type)          h_need_value "$1" "${2:-}"; POOL_TYPE="${(U)2}"; shift 2 ;;
        --slots)         h_need_value "$1" "${2:-}"; SLOTS="$2"; shift 2 ;;
        --jm-cpu)        h_need_value "$1" "${2:-}"; JM_CPU="$2"; shift 2 ;;
        --jm-memory)     h_need_value "$1" "${2:-}"; JM_MEM="$2"; shift 2 ;;
        --tm-cpu)        h_need_value "$1" "${2:-}"; TM_CPU="$2"; shift 2 ;;
        --tm-memory)     h_need_value "$1" "${2:-}"; TM_MEM="$2"; shift 2 ;;
        --state)         h_need_value "$1" "${2:-}"; STATE="$2"; shift 2 ;;
        --s3-secret)     h_need_value "$1" "${2:-}"; S3_SECRET="$2"; shift 2 ;;
        --s3-endpoint)   h_need_value "$1" "${2:-}"; S3_ENDPOINT="$2"; shift 2 ;;
        --extra-plugins) h_need_value "$1" "${2:-}"; EXTRA_PLUGINS="$2"; shift 2 ;;
        --wait)          WAIT=true; shift ;;
        --force)         FORCE=true; shift ;;
        --yes|-y)        ASSUME_YES=true; shift ;;
        --dry-run)       DRY_RUN=true; shift ;;
        -h|--help)
            awk '/^# =+$/ { n++; next } n == 1' "$0" | sed 's/^# \{0,1\}//'
            exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done
if [[ -z "${ACTION}" ]]; then
    echo "[ERROR] Give one of --create NAME, --delete NAME, --list, --status NAME. Use --help." >&2
    exit 1
fi
case "${FLINK_VER}" in
    2.3|v2_3) FLINK_VER="2.3" ;;
    1.19|v1_19) FLINK_VER="1.19" ;;
    *) echo "[ERROR] --flink-version must be 2.3 or 1.19 (got '${FLINK_VER}')." >&2; exit 1 ;;
esac
if [[ -z "${STATE}" ]]; then
    [[ "${FLINK_STATE_BACKEND:-}" == pvc ]] && STATE=pvc || STATE=none
fi
[[ "${STATE}" == (pvc|none) ]] || { echo "[ERROR] --state must be pvc or none (got '${STATE}')." >&2; exit 1; }
if [[ -n "${S3_ENDPOINT}" && -z "${S3_SECRET}" ]]; then
    echo "[ERROR] --s3-endpoint needs --s3-secret (the Flink pods read S3 with their own credentials)." >&2
    exit 1
fi
# 1.19 pools follow the platform's FLINK_SQL_IMAGE like the default pool; 2.3
# pools take the catalog image (confluent_flink_pool.py) unless --image is given.
[[ -z "${IMAGE}" && "${FLINK_VER}" == "1.19" && -n "${FLINK_SQL_IMAGE:-}" ]] && IMAGE="${FLINK_SQL_IMAGE}"

NS="${PROJECT_CONFLUENT_FLINK:-}"
ENV_NAME="${FLINK_ENVIRONMENT:-}"
if [[ -z "${NS}" || -z "${ENV_NAME}" ]]; then
    echo "[ERROR] PROJECT_CONFLUENT_FLINK and FLINK_ENVIRONMENT must be set (run the Flink add-on generator first)." >&2
    exit 1
fi
POOL_PY="${_CP4D_REPO_ROOT}/src/helpers/confluent_flink_pool.py"
_x5_py() {
    if [[ -x "${_CP4D_REPO_ROOT}/.venv/bin/python" ]]; then
        "${_CP4D_REPO_ROOT}/.venv/bin/python" -I "${POOL_PY}" "$@"
    else
        python3 -I "${POOL_PY}" "$@"
    fi
}
RESOURCE_DIR="${MCM_CLUSTER_ROOT:-${SCRIPT_DIR:h}}/flink_vars/rendered"

# ------------------------------------------------------------------------------
# Render (create only)
# ------------------------------------------------------------------------------
POOL_FILE=""
_x5_render() {
    local -a args
    args=(render --name "${POOL}" --flink-version "${FLINK_VER}" --type "${POOL_TYPE}" --slots "${SLOTS}"
          --jm-cpu "${JM_CPU}" --jm-memory "${JM_MEM}" --tm-cpu "${TM_CPU}" --tm-memory "${TM_MEM}"
          --checkpoint-interval "${FLINK_CHECKPOINT_INTERVAL:-60s}")
    [[ -n "${IMAGE}" ]] && args+=(--image "${IMAGE}")
    [[ "${STATE}" == pvc ]] && args+=(--state-pvc "${FLINK_STATE_PVC_NAME:-flink-state}")
    [[ -n "${S3_SECRET}" ]] && args+=(--s3-secret "${S3_SECRET}")
    [[ -n "${S3_ENDPOINT}" ]] && args+=(--s3-endpoint "${S3_ENDPOINT}")
    [[ -n "${EXTRA_PLUGINS}" ]] && args+=(--extra-plugins "${EXTRA_PLUGINS}")
    if [[ "${DRY_RUN}" == "true" ]]; then
        POOL_FILE="$(mktemp "${TMPDIR:-/tmp}/compute-pool-${POOL}.XXXXXX")" || return 1
    else
        mkdir -p "${RESOURCE_DIR}"
        POOL_FILE="${RESOURCE_DIR}/compute-pool-${POOL}.json"
    fi
    _x5_py "${args[@]}" --out "${POOL_FILE}"
}

_x5_phase() {
    confluent flink compute-pool describe "${POOL}" --environment "${ENV_NAME}" --url "${CMF_URL}" -o json 2>/dev/null \
        | _x5_py phase 2>/dev/null || true
}

_x5_exists() {
    confluent flink compute-pool describe "${POOL}" --environment "${ENV_NAME}" --url "${CMF_URL}" &>/dev/null
}

_x5_statements() {   # stdout: "<name> <phase> active|done" lines for statements on POOL; rc 1 = could not list
    local json
    json="$(confluent flink statement list --environment "${ENV_NAME}" --url "${CMF_URL}" -o json 2>/dev/null)" || return 1
    print -r -- "${json}" | _x5_py statements-using --strict --pool "${POOL}" 2>/dev/null
}

echo "=============================================================================="
echo " Flink compute pool (${ACTION}${POOL:+ ${POOL}}) - environment '${ENV_NAME}', project '${NS}'"
echo "=============================================================================="

# ------------------------------------------------------------------------------
# Dry run: no CMF, no cluster
# ------------------------------------------------------------------------------
if [[ "${DRY_RUN}" == "true" ]]; then
    case "${ACTION}" in
        create)
            echo "[1/1] Render compute pool '${POOL}' (Flink ${FLINK_VER}, ${POOL_TYPE}, state ${STATE})"
            _x5_render || { [[ -n "${POOL_FILE}" ]] && rm -f "${POOL_FILE}"; exit 1; }
            echo "[INFO] --dry-run: would run  confluent flink compute-pool create ${RESOURCE_DIR}/compute-pool-${POOL}.json --environment ${ENV_NAME} --url <CMF>"
            cat "${POOL_FILE}"
            rm -f "${POOL_FILE}"
            ;;
        delete)
            _f=""; ${FORCE} && _f=" (--force)"
            echo "[INFO] --dry-run: would delete compute pool '${POOL}' from environment '${ENV_NAME}'${_f}."
            ;;
        *)
            echo "[INFO] --dry-run: --${ACTION} only reads; nothing to simulate."
            ;;
    esac
    echo "[INFO] --dry-run: nothing was changed."
    exit 0
fi

if ! command -v confluent &>/dev/null; then
    echo "[ERROR] The confluent CLI is required for this script (or run the same commands in-cluster with x.6_flink_cli_job.sh)." >&2
    exit 1
fi
eval "${OC_LOGIN:-true}"
if ! oc get namespace "${NS}" &>/dev/null; then
    echo "[ERROR] Project '${NS}' does not exist. Run the Flink install first." >&2
    exit 1
fi
source "${SCRIPT_DIR}/../flink_cmf_connect.sh"
cmf_connect

case "${ACTION}" in
# ------------------------------------------------------------------------------
list)
    echo "[1/1] Compute pools in '${ENV_NAME}'"
    _json="$(confluent flink compute-pool list --environment "${ENV_NAME}" --url "${CMF_URL}" -o json 2>/dev/null)" || {
        echo "[ERROR] Could not list compute pools (is environment '${ENV_NAME}' there?)." >&2; exit 1; }
    printf '  %-24s %-10s %-6s %-10s %s\n' NAME TYPE FLINK PHASE IMAGE
    print -r -- "${_json}" | _x5_py summary
    ;;
# ------------------------------------------------------------------------------
status)
    echo "[1/2] Compute pool '${POOL}'"
    _json="$(confluent flink compute-pool describe "${POOL}" --environment "${ENV_NAME}" --url "${CMF_URL}" -o json 2>/dev/null)" || {
        echo "[ERROR] Compute pool '${POOL}' not found in environment '${ENV_NAME}'." >&2; exit 1; }
    print -r -- "${_json}" | _x5_py summary
    _phase="$(print -r -- "${_json}" | _x5_py phase)"
    echo "[2/2] Statements on '${POOL}'"
    if ! _stmts="$(_x5_statements)"; then
        echo "  [WARN] could not list statements (confluent flink statement list failed)" >&2
    elif [[ -n "${_stmts}" ]]; then
        print -r -- "${_stmts}" | sed 's/^/  /'
    else
        echo "  (none)"
    fi
    oc get pods -n "${NS}" -l "app=${POOL}" 2>/dev/null | sed 's/^/  /' || true
    if [[ "${_phase}" == RUNNING ]]; then
        echo "[OK] Compute pool '${POOL}' is RUNNING."
        exit 0
    fi
    echo "[WARN] Compute pool '${POOL}' is ${_phase:-unknown}."
    exit 1
    ;;
# ------------------------------------------------------------------------------
create)
    _n=3; ${WAIT} && _n=4
    echo "[1/${_n}] Render compute pool '${POOL}' (Flink ${FLINK_VER}, ${POOL_TYPE}, state ${STATE})"
    _x5_render || exit 1
    echo "[INFO] Spec: ${POOL_FILE}"

    echo "[2/${_n}] Checks"
    if [[ "${STATE}" == pvc ]] && ! oc get pvc "${FLINK_STATE_PVC_NAME:-flink-state}" -n "${NS}" &>/dev/null; then
        echo "[ERROR] Checkpoint PVC '${FLINK_STATE_PVC_NAME:-flink-state}' is not in ${NS} - use --state none or run 1.0_flink_prep.sh." >&2
        exit 1
    fi
    if [[ -n "${S3_SECRET}" ]] && ! oc get secret "${S3_SECRET}" -n "${NS}" &>/dev/null; then
        echo "[ERROR] Secret '${S3_SECRET}' (AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY) is not in ${NS}." >&2
        exit 1
    fi
    # Environment computePoolDefaults win over the pool's own flinkVersion/image.
    _over="$(confluent flink environment describe "${ENV_NAME}" --url "${CMF_URL}" -o json 2>/dev/null \
        | _x5_py env-overrides 2>/dev/null || true)"
    if [[ -n "${_over}" ]]; then
        echo "[WARN] Environment '${ENV_NAME}' has computePoolDefaults that override every pool's: ${(f)_over}" >&2
        echo "[WARN] The pool may not get Flink ${FLINK_VER}; remove those defaults or use another environment." >&2
    fi
    echo "[OK] Checks passed."

    echo "[3/${_n}] Create"
    if _x5_exists; then
        _cur="$(confluent flink compute-pool describe "${POOL}" --environment "${ENV_NAME}" --url "${CMF_URL}" -o json 2>/dev/null \
            | _x5_py summary 2>/dev/null || true)"
        echo "[INFO] Compute pool '${POOL}' already exists - leaving it:"
        [[ -n "${_cur}" ]] && print -r -- "${_cur}"
        echo "[INFO] Pools cannot be updated (spec.type is immutable); --delete ${POOL} and --create it again to change it."
    else
        confluent flink compute-pool create "${POOL_FILE}" --environment "${ENV_NAME}" --url "${CMF_URL}" >/dev/null || {
            echo "[ERROR] CMF refused compute pool '${POOL}' (spec: ${POOL_FILE})." >&2; exit 1; }
        echo "[OK] Compute pool '${POOL}' created."
    fi

    if ${WAIT}; then
        echo "[4/${_n}] Wait for RUNNING (300 s)"
        _waited=0; _phase=""
        while (( _waited < 300 )); do
            _phase="$(_x5_phase)"
            [[ "${_phase}" == RUNNING ]] && break
            echo "  [${_waited}s/300s] compute pool ${POOL}: ${_phase:-pending}"
            sleep 5; _waited=$(( _waited + 5 ))
        done
        if [[ "${_phase}" != RUNNING ]]; then
            echo "[ERROR] Compute pool '${POOL}' is ${_phase:-unknown} after ${_waited}s. Check:" >&2
            echo "[ERROR]   oc get pods -n ${NS} -l app=${POOL}" >&2
            exit 1
        fi
        echo "[OK] Compute pool '${POOL}' RUNNING after ${_waited}s."
    fi
    ;;
# ------------------------------------------------------------------------------
delete)
    echo "[1/3] Compute pool '${POOL}'"
    if ! _x5_exists; then
        echo "[INFO] Compute pool '${POOL}' does not exist in '${ENV_NAME}' - nothing to delete."
        exit 0
    fi
    echo "[2/3] Statements using it"
    if ! _stmts="$(_x5_statements)"; then
        if ! ${FORCE}; then
            echo "[ERROR] Could not list the statements on compute pool '${POOL}' (confluent flink statement list failed" >&2
            echo "[ERROR] or did not return JSON); not deleting a pool that may be in use. Re-run, or use --force." >&2
            exit 1
        fi
        echo "[WARN] Could not list the statements on '${POOL}'; deleting anyway (--force)." >&2
        _stmts=""
    fi
    _active="$(print -r -- "${_stmts}" | awk '$3 == "active"' || true)"
    if [[ -n "${_stmts}" ]]; then
        print -r -- "${_stmts}" | sed 's/^/  /'
    else
        echo "  (none)"
    fi
    if [[ -n "${_active}" ]] && ! ${FORCE}; then
        echo "[BLOCKED] Statements still use compute pool '${POOL}' (see above). Delete them first:" >&2
        echo "[BLOCKED]   confluent flink statement delete <name> --environment ${ENV_NAME} --url <CMF>" >&2
        echo "[BLOCKED] or re-run with --force." >&2
        exit 2
    fi
    if [[ "${POOL}" == "${FLINK_COMPUTE_POOL:-}" ]]; then
        echo "[WARN] '${POOL}' is the add-on's default pool (FLINK_COMPUTE_POOL); 1.1_flink_install.sh recreates it." >&2
    fi
    if ! ${ASSUME_YES}; then
        echo "This deletes compute pool '${POOL}' and the Flink cluster it runs."
        cf_continue_or_abort
    fi
    echo "[3/3] Delete"
    confluent flink compute-pool delete "${POOL}" --environment "${ENV_NAME}" --url "${CMF_URL}" --force &>/dev/null \
        || confluent flink compute-pool delete "${POOL}" --environment "${ENV_NAME}" --url "${CMF_URL}" >/dev/null \
        || { echo "[ERROR] CMF refused to delete compute pool '${POOL}'." >&2; exit 1; }
    _waited=0
    while _x5_exists && (( _waited < 120 )); do
        sleep 5; _waited=$(( _waited + 5 ))
    done
    if _x5_exists; then
        echo "[WARN] Compute pool '${POOL}' is still listed after ${_waited}s (CMF tears the cluster down in the background)."
    else
        echo "[OK] Compute pool '${POOL}' deleted."
    fi
    ;;
esac
