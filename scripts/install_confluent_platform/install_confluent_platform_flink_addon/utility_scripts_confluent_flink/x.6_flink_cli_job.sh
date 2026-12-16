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
[[ -f "${_CP4D_REPO_ROOT}/src/helpers/confluent_cli_job.sh" ]] && source "${_CP4D_REPO_ROOT}/src/helpers/confluent_cli_job.sh"

# ==============================================================================
# Confluent CLI as an in-cluster Job
# ------------------------------------------------------------------------------
# Runs the Confluent CLI (image catalog confluent/cli_image, CONFLUENT_CLI_IMAGE
# overrides it) as a one-shot Job, so CMF can be driven without a local
# confluent binary and without a port-forward. The Job gets
#   CONFLUENT_CMF_URL=http://<FLINK_CMF_SERVICE>.<PROJECT_CONFLUENT_FLINK>.svc.cluster.local:<FLINK_CMF_PORT>
# so `confluent flink ...` needs no --url. The pod log is printed and the
# script exits with the CLI's exit status. Job and ConfigMap are deleted
# afterwards unless --keep. Helper: src/helpers/confluent_cli_job.sh (ccj_run).
#
# Usage:
#   ./x.6_flink_cli_job.sh [options] -- <confluent args...>
#   ./x.6_flink_cli_job.sh [options] --script FILE
#
# Examples:
#   ./x.6_flink_cli_job.sh -- flink environment list -o json
#   ./x.6_flink_cli_job.sh --file pool.json -- flink compute-pool create pool.json --environment cp-env
#
# Options:
#   --namespace NS     where the Job runs (default PROJECT_CONFLUENT_FLINK)
#   --name N           Job name (default confluent-cli-<timestamp>)
#   --script FILE      a /bin/sh script to run instead of one confluent command
#   --file F           extra file, mounted as /work/<base name> (the working
#                      directory); repeatable
#   --env K=V          extra environment; K=secret:<secret>/<key> takes the
#                      value from a Secret in the namespace; repeatable
#   --image IMG        CLI image override
#   --timeout S        seconds before the Job is stopped (default 600)
#   --keep             keep the Job and its ConfigMap afterwards
#   --dry-run          print the Job manifest, contact nothing, change nothing
#   -h, --help         this text
# ==============================================================================

JOB_NS=""
JOB_NAME=""
SCRIPT_FILE=""
IMAGE=""
TIMEOUT="600"
KEEP=false
DRY_RUN=false
typeset -a FILES ENVS CLI_ARGS
FILES=(); ENVS=(); CLI_ARGS=()
_have_args=false

while (( $# > 0 )); do
    case "$1" in
        --namespace) h_need_value "$1" "${2:-}"; JOB_NS="$2"; shift 2 ;;
        --name)      h_need_value "$1" "${2:-}"; JOB_NAME="$2"; shift 2 ;;
        --script)    h_need_value "$1" "${2:-}"; SCRIPT_FILE="$2"; shift 2 ;;
        --file)      h_need_value "$1" "${2:-}"; FILES+=("$2"); shift 2 ;;
        --env)       h_need_value "$1" "${2:-}"; ENVS+=("$2"); shift 2 ;;
        --image)     h_need_value "$1" "${2:-}"; IMAGE="$2"; shift 2 ;;
        --timeout)   h_need_value "$1" "${2:-}"; TIMEOUT="$2"; shift 2 ;;
        --keep)      KEEP=true; shift ;;
        --dry-run)   DRY_RUN=true; shift ;;
        -h|--help)
            awk '/^# =+$/ { n++; next } n == 1' "$0" | sed 's/^# \{0,1\}//'
            exit 0 ;;
        --)          shift; _have_args=true; CLI_ARGS=("$@"); break ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help (confluent arguments go after --)." >&2; exit 1 ;;
    esac
done

if ! (( ${+functions[ccj_run]} )); then
    echo "[ERROR] src/helpers/confluent_cli_job.sh is missing or did not load - cannot continue." >&2
    exit 1
fi
if [[ -n "${SCRIPT_FILE}" ]] && ${_have_args}; then
    echo "[ERROR] Give either --script FILE or -- <confluent args>, not both." >&2
    exit 1
fi
if [[ -z "${SCRIPT_FILE}" ]] && (( ${#CLI_ARGS} == 0 )); then
    echo "[ERROR] Nothing to run: give --script FILE or -- <confluent args...>. Use --help." >&2
    exit 1
fi

JOB_NS="${JOB_NS:-${PROJECT_CONFLUENT_FLINK:-}}"
if [[ -z "${JOB_NS}" ]]; then
    echo "[ERROR] No namespace: set PROJECT_CONFLUENT_FLINK or pass --namespace." >&2
    exit 1
fi
JOB_NAME="${JOB_NAME:-confluent-cli-$(date +%Y%m%d%H%M%S)}"

typeset -a RUN
RUN=("${JOB_NS}" --name "${JOB_NAME}" --timeout "${TIMEOUT}")
if [[ -n "${SCRIPT_FILE}" ]]; then
    RUN+=(--script "${SCRIPT_FILE}")
else
    # Quoted for /bin/sh in the pod; a leading "confluent" is accepted too.
    [[ "${CLI_ARGS[1]}" == confluent ]] && shift CLI_ARGS
    RUN+=(--command "confluent ${(j: :)${(qq)CLI_ARGS[@]}}")
fi
for _f in "${FILES[@]}"; do RUN+=(--file "${_f}"); done
for _e in "${ENVS[@]}"; do RUN+=(--env "${_e}"); done
[[ -n "${IMAGE}" ]] && RUN+=(--image "${IMAGE}")
${KEEP} && RUN+=(--keep)

echo "=============================================================================="
echo " Confluent CLI Job '${JOB_NAME}' - project '${JOB_NS}'"
echo "=============================================================================="

if ${DRY_RUN}; then
    echo "[1/1] Render"
    ccj_run "${RUN[@]}" --dry-run || exit 1
    echo "[INFO] --dry-run: nothing was changed."
    exit 0
fi

eval "${OC_LOGIN:-true}"
if ! oc get namespace "${JOB_NS}" &>/dev/null; then
    echo "[ERROR] Project '${JOB_NS}' does not exist." >&2
    exit 1
fi
echo "[1/1] Run"
_rc=0
ccj_run "${RUN[@]}" || _rc=$?
exit "${_rc}"
