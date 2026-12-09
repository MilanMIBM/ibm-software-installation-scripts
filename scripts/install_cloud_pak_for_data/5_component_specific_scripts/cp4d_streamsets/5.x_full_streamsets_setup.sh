#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

SECONDS=0
trap '(( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
# --- Universal env load: walk up to repo root (env_bootstrap.sh), source it once ---
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; REPO_ROOT="${_b}"; source "${_b}/env_bootstrap.sh"; unset _b
source "${_CP4D_REPO_ROOT}/src/helpers/cpd_api_helpers.sh"
source "${_CP4D_REPO_ROOT}/src/helpers/common_helpers.sh"
ir_dispatch "$@"
# configs/cp4d_config/cpd_vars.sh sets its own SCRIPT_DIR, so keep this script's folder separately.
HERE="${0:A:h}"

# =============================================================================
# 5.x_full_streamsets_setup.sh
# -----------------------------------------------------------------------------
# Sets up StreamSets on Cloud Pak for Data end to end, so a fresh cluster needs
# no clicking in the UI:
#
#   1. Service ID the engines run as (SERVICE_ID), via
#      5.3_ensure_streamsets_service_id.sh: created and given an API key only
#      when configs/openshift_config/service_id_credentials.txt has no working
#      key for it. A working key is never rotated, and other service IDs are not touched.
#   2. Project (cp4d_general/5_create_cpd_project.sh), created and owned by
#      CPD_USERNAME, with the service ID as editor and PROJECT_ADMINS as admins.
#      Every enabled Software Hub user with the Administrator role
#      (zen_administrator_role, held directly or through a user group) is added
#      as an admin too (cp4d_general/5_add_softwarehub_admins_to_project.sh, also
#      runnable on its own), on every run, so admins added later are picked up by
#      re-running. Members already in the project keep their role. Users of a
#      dynamic (attribute-based) group appear only after their first login.
#   3. StreamSets environment in it (5.0_create_streamsets_environment.sh), by
#      CPD_USERNAME: every stage library, ENGINE_CPUS per engine. Default name
#      'streamsets'.
#   4. Stage libraries cached once in a shared ReadWriteMany PVC
#      (5.1_cache_streamsets_stage_libs.sh), for the environment's engine
#      version. Skipped when the PVC already holds them; a half-finished copy is
#      redone. Needed on OpenShift 4.19 and earlier (no ImageVolume); elsewhere it
#      saves every engine node a multi-GB pull. If caching fails, the engine step
#      still runs where the cluster can mount the libs image directly.
#   5. Engines on OpenShift (5.2_create_streamsets_engine.sh), registered as the
#      service ID so they don't depend on CPD_USERNAME's API key. Existing
#      engines are moved onto the cache and onto a rotated key when needed.
#
# Each step reuses what already exists, so re-running is safe, and re-running
# after a failure picks up where it stopped.
#
# Usage:
#   ./5.x_full_streamsets_setup.sh [--project <name>] [--environment <name>] [--service-id <user>]
#                           [--admin <user>]... [--engine-version <id>] [--cpus <n>] [--replicas <n>]
#                           [--provider docker|podman|helm]
#                           [--stagelibs-storage-class <rwx class>] [--stagelibs-size <n>Gi]
#                           [--no-stagelibs-cache] [--no-auto-admins]
#   --service-id ''        run the engines as CPD_USERNAME instead of a service ID
#   --no-auto-admins       don't add Software Hub Administrators to the project
#   --no-stagelibs-cache   skip step 4 (engine nodes pull the libs image themselves;
#                          only works on clusters with ImageVolume support)
#
# Every setting below can also be set as an env var, e.g. in an optional
# configs/cp4d_config/streamsets_setup.sh (flags win).
# =============================================================================

# --- Edit these ---------------------------------------------------------------
PROJECT_NAME="${STREAMSETS_PROJECT_NAME:-data_platform}"
PROJECT_DESCRIPTION="${STREAMSETS_PROJECT_DESCRIPTION:-Shared data platform project. Created by 5.x_full_streamsets_setup.sh.}"
# Software Hub usernames added to the project as admins (CPD_USERNAME owns it already).
PROJECT_ADMINS=(${=STREAMSETS_PROJECT_ADMINS:-})
ENVIRONMENT_NAME="${STREAMSETS_ENVIRONMENT_NAME:-streamsets}"
# Empty: the newest released Data Collector version.
ENGINE_VERSION="${STREAMSETS_ENGINE_VERSION:-}"
ENGINE_CPUS="${STREAMSETS_ENGINE_CPUS:-4}"
# Container provider of a new environment: docker | podman | helm ("Kubernetes (Helm)":
# the engines are installed with IBM's Helm chart). Empty: the platform default (docker).
# On the cluster both run the same engine image; an existing environment keeps its own.
ENGINE_PROVIDER="${STREAMSETS_ENGINE_PROVIDER:-}"
# Empty: keep the current number of engines (1 for a new deployment).
ENGINE_REPLICAS="${STREAMSETS_ENGINE_REPLICAS:-}"
# The engines' identity. Empty: CPD_USERNAME.
SERVICE_ID="${STREAMSETS_SERVICE_ID-svc-streamsets}"
# 1 = add every Software Hub administrator (directly or via a group) as project admin,
# via cp4d_general/5_add_softwarehub_admins_to_project.sh.
AUTO_ADD_ADMINS="${STREAMSETS_AUTO_ADD_ADMINS:-1}"
# Step 4: 1 = cache the stage libraries in a shared PVC, 0 = skip.
STAGELIBS_CACHE="${STREAMSETS_STAGELIBS_CACHE:-1}"
# Empty: 5.1's defaults (STG_CLASS_FILE, else the first CephFS / NFS / file class; 20Gi).
STAGELIBS_STORAGE_CLASS="${STREAMSETS_STAGELIBS_STORAGE_CLASS:-}"
STAGELIBS_SIZE="${STREAMSETS_STAGELIBS_SIZE:-}"
# ------------------------------------------------------------------------------

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project)        PROJECT_NAME="$2"; shift 2 ;;
    --environment)    ENVIRONMENT_NAME="$2"; shift 2 ;;
    --service-id)     SERVICE_ID="$2"; shift 2 ;;
    --admin)          PROJECT_ADMINS+=("$2"); shift 2 ;;
    --engine-version) ENGINE_VERSION="$2"; shift 2 ;;
    --cpus)           ENGINE_CPUS="$2"; shift 2 ;;
    --provider)       ENGINE_PROVIDER="$2"; shift 2 ;;
    --replicas)       ENGINE_REPLICAS="$2"; shift 2 ;;
    --stagelibs-storage-class) STAGELIBS_STORAGE_CLASS="$2"; shift 2 ;;
    --stagelibs-size)          STAGELIBS_SIZE="$2"; shift 2 ;;
    --no-stagelibs-cache)      STAGELIBS_CACHE=0; shift ;;
    --no-auto-admins)          AUTO_ADD_ADMINS=0; shift ;;
    *) echo "[ERROR] unknown argument: $1" >&2; exit 1 ;;
  esac
done

for var in CPD_URL CPD_USERNAME CPD_APIKEY; do
  if [[ -z "${(P)var:-}" ]]; then
    echo "[ERROR] ${var} is not set. Check configs/cp4d_config/cpd_instance_details.sh." >&2
    exit 1
  fi
done
CPD_BASE="${CPD_URL%/}"
# An empty --environment '' / STREAMSETS_ENVIRONMENT_NAME='' still gets the default name.
ENVIRONMENT_NAME="${ENVIRONMENT_NAME:-streamsets}"

step() { echo; echo "[INFO] ===== $* ====="; }
# Runs a script with its output shown (on stderr), and prints the value of its last <key>=<value> line.
run_and_capture() {
  local _key="$1"; shift
  local _out
  _out="$("$@" | tee /dev/stderr)"
  print -r -- "$(sed -n "s/^${_key}=//p" <<< "${_out}" | tail -n 1)"
}
# The value of the last <key>=<value> line in captured output.
value_of() { sed -n "s/^$1=//p" <<< "$2" | tail -n 1; }

# =============================================================================
# 1. Service ID
# =============================================================================
ENGINE_USER="${CPD_USERNAME}"
ENGINE_KEY="${CPD_APIKEY}"
if [[ -n "${SERVICE_ID}" ]]; then
  step "1/5 Service ID '${SERVICE_ID}'"
  ENGINE_KEY="$("${HERE}/5.3_ensure_streamsets_service_id.sh" "${SERVICE_ID}" --cpd-url "${CPD_BASE}" --print-key)"
  [[ -n "${ENGINE_KEY}" ]] || { echo "[ERROR] The service ID script printed no API key." >&2; exit 1; }
  ENGINE_USER="${SERVICE_ID}"
else
  step "1/5 Service ID: none, engines run as ${CPD_USERNAME}"
fi

# =============================================================================
# 2. Project
# =============================================================================
step "2/5 Project '${PROJECT_NAME}'"
_members=()
[[ -n "${SERVICE_ID}" ]] && _members+=(--member "${SERVICE_ID}:editor")
for _a in "${PROJECT_ADMINS[@]}"; do _members+=(--member "${_a}:admin"); done
PROJECT_ID="$(run_and_capture PROJECT_ID "${HERE}/../cp4d_general/5_create_cpd_project.sh" \
  "${PROJECT_NAME}" --description "${PROJECT_DESCRIPTION}" "${_members[@]}")"
[[ -n "${PROJECT_ID}" ]] || { echo "[ERROR] The project script printed no PROJECT_ID." >&2; exit 1; }
unset _members _a
if [[ "${AUTO_ADD_ADMINS}" == 1 ]]; then
  # Standalone script; the owner and the service ID are members already.
  _excl=(--exclude "${CPD_USERNAME}")
  [[ -n "${SERVICE_ID}" ]] && _excl+=(--exclude "${SERVICE_ID}")
  "${HERE}/../cp4d_general/5_add_softwarehub_admins_to_project.sh" "${PROJECT_NAME}" "${_excl[@]}"
  unset _excl
fi

# =============================================================================
# 3. StreamSets environment
# =============================================================================
step "3/5 StreamSets environment '${ENVIRONMENT_NAME}'"
_env_args=(--project "${PROJECT_ID}" --cpus "${ENGINE_CPUS}")
[[ -n "${ENGINE_VERSION}" ]] && _env_args+=(--engine-version "${ENGINE_VERSION}")
[[ -n "${ENGINE_PROVIDER}" ]] && _env_args+=(--provider "${ENGINE_PROVIDER}")
_env_out="$("${HERE}/5.0_create_streamsets_environment.sh" "${ENVIRONMENT_NAME}" "${_env_args[@]}" | tee /dev/stderr)"
ENVIRONMENT_ID="$(value_of ENVIRONMENT_ID "${_env_out}")"
[[ -n "${ENVIRONMENT_ID}" ]] || { echo "[ERROR] The environment script printed no ENVIRONMENT_ID." >&2; exit 1; }
# An existing environment keeps its own version, whatever --engine-version says.
_env_version="$(value_of ENGINE_VERSION "${_env_out}")"
if [[ -n "${ENGINE_VERSION}" && -n "${_env_version}" && "${_env_version}" != "${ENGINE_VERSION}" ]]; then
  echo "[WARN] '${ENVIRONMENT_NAME}' already exists with engine version ${_env_version}, not ${ENGINE_VERSION}; using ${_env_version}." >&2
fi
ENGINE_VERSION="${_env_version:-${ENGINE_VERSION}}"
unset _env_args _env_out _env_version

# =============================================================================
# 4. Stage libraries cache
# =============================================================================
STAGELIBS_NOTE="not cached (engine nodes pull the libs image)"
if [[ "${STAGELIBS_CACHE}" != 1 ]]; then
  step "4/5 Stage libraries cache: skipped"
  STAGELIBS_NOTE="cache step skipped (5.2 still uses a cache PVC from an earlier run)"
elif [[ -z "${ENGINE_VERSION}" ]]; then
  step "4/5 Stage libraries cache"
  echo "[WARN] The environment script printed no ENGINE_VERSION; leaving the cache to 5.2's defaults." >&2
else
  step "4/5 Stage libraries cache (${ENGINE_VERSION})"
  _cache_args=(--image-tag "${ENGINE_VERSION}")
  [[ -n "${STAGELIBS_STORAGE_CLASS}" ]] && _cache_args+=(--storage-class "${STAGELIBS_STORAGE_CLASS}")
  [[ -n "${STAGELIBS_SIZE}" ]] && _cache_args+=(--size "${STAGELIBS_SIZE}")
  if "${HERE}/5.1_cache_streamsets_stage_libs.sh" "${_cache_args[@]}"; then
    STAGELIBS_NOTE="cached in a shared PVC (${ENGINE_VERSION})"
  else
    # 5.2 checks whether the cluster can mount the libs image directly, and stops
    # with a clear message if it can't, so there is no need to stop here.
    echo "[WARN] Caching the stage libraries failed (see above). The engine step goes ahead and uses" >&2
    echo "       the libs image directly if this cluster supports it; re-run this script to retry the cache." >&2
  fi
  unset _cache_args
fi

# =============================================================================
# 4. Engines
# =============================================================================
step "5/5 Engines, running as ${ENGINE_USER}"
_engine_args=(--project-id "${PROJECT_ID}" --environment-id "${ENVIRONMENT_ID}")
# Same tag as the cache, so 5.2 finds the PVC.
[[ -n "${ENGINE_VERSION}" ]] && _engine_args+=(--image-tag "${ENGINE_VERSION}")
[[ -n "${ENGINE_REPLICAS}" ]] && _engine_args+=(--replicas "${ENGINE_REPLICAS}")
# Passed as env vars rather than flags so the key doesn't show up in ps.
SSET_API_USER="${ENGINE_USER}" SSET_API_KEY="${ENGINE_KEY}" SSET_BASE_URL="${CPD_BASE}" \
  "${HERE}/5.2_create_streamsets_engine.sh" "${ENVIRONMENT_NAME}" "${_engine_args[@]}"
unset _engine_args

echo
echo "[INFO] StreamSets is set up:"
echo "[INFO]   Project     : ${PROJECT_NAME} (${PROJECT_ID})"
echo "[INFO]   Environment : ${ENVIRONMENT_NAME} (${ENVIRONMENT_ID})"
echo "[INFO]   Engine      : ${ENGINE_VERSION:-(from the environment)}, running as ${ENGINE_USER}"
echo "[INFO]   Stage libs  : ${STAGELIBS_NOTE}"
