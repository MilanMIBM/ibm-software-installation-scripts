#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

SECONDS=0
trap '(( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
# --- Universal env load: walk up to repo root (env_bootstrap.sh), source it once ---
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; source "${_b}/env_bootstrap.sh"; unset _b
source "${_CP4D_REPO_ROOT}/src/helpers/cpd_api_helpers.sh"

# =============================================================================
# 5.2_create_streamsets_engine.sh
# -----------------------------------------------------------------------------
# Creates a StreamSets Data Collector engine for an existing StreamSets
# environment (looked up by name) on Cloud Pak for Data.
#
#   - Auth          : the engine runs as whichever user authenticates here:
#                     --username / --api-key if passed (a --username alone takes its
#                     key from service_id_credentials.txt), else the service ID
#                     svc-streamsets (STREAMSETS_SERVICE_ID) when 5.3 saved a working
#                     key for it, else CPD_USERNAME + CPD_APIKEY (cpd_instance_details.sh).
#   - Cluster login : OC_LOGIN (cpd_vars.sh), unless --cluster-url /
#                     --cluster-apikey are passed. Not used with --local.
#   - Namespace     : cpd-streamsets-engine (created if missing, reused otherwise)
#   - Provider      : docker | podman | helm, read from the environment's engine
#                     configuration (falls back to whichever CLI is installed).
#                     docker / podman: a Deployment built from the engine run command.
#                     helm ("Kubernetes (Helm)" in the UI): IBM's chart
#                     oci://icr.io/streamsets/datacollector-helm-chart (SSET_HELM_CHART,
#                     SSET_HELM_CHART_VERSION), a StatefulSet with a /data PVC per engine
#                     on STG_CLASS_BLOCK (SSET_HELM_STORAGE_CLASS). Both get the same
#                     stage-library linking and liveness probe. Switching an
#                     environment's provider replaces its engine of the other kind.
#
# Default target is the OpenShift namespace: the environment's engine run
# command is translated into a Deployment there (same image, env vars and CPU
# limit). With --local the run command is executed on this workstation with
# docker or podman instead.
#
# Usage:
#   ./5.2_create_streamsets_engine.sh <environment_name> [options]
#   ./5.2_create_streamsets_engine.sh --environment-id <id> [options]   (project found from it)
#   ./5.2_create_streamsets_engine.sh [docker|podman] [options]          (the only environment)
#
# The environment can be given by name, --environment-id, or not at all (then the
# only one there is, else the choices are listed), each with or without --project /
# --project-id. A plain 'docker' / 'podman' word is the provider, unless it is the
# only word and an environment has that name.
#
# Options:
#   --project <name|id>     project that owns the environment (default: search all)
#   --provider docker|podman|helm  override the provider from the environment config
#   --local                 run the container locally instead of on OpenShift
#   --image-tag <tag>       engine image tag (default: from environment, else 7.9.0)
#   --cpus <n>              CPUs for the engine (default: from environment, else 4.0)
#   --replicas <n>          number of engines (default: keep the current count, 1 for a new one)
#   --project-id <id>       StreamSets project id      } both set = skip the lookup
#   --environment-id <id>   StreamSets environment id  } alone: its project is looked up;
#                           the environment name may then be left out
#   --cpd-url <url>         CPD URL to auth against (default: CPD_URL)
#   --username <user>       CPD user to auth as (default: CPD_USERNAME)
#   --api-key <key>         API key for that user (default: CPD_APIKEY)
#   --cluster-url <url>     OpenShift API URL to log in to (default: OCP_URL)
#   --cluster-apikey <key>  OpenShift token (sha256~...) or IBM Cloud API key
#                           for that cluster (default: LOGIN_ARGUMENTS)
#
# Every option can also be passed as an env var (flags win):
#   SSET_PROJECT_ID, SSET_ENVIRONMENT_ID, SSET_PROJECT, SSET_PROVIDER,
#   SSET_LOCAL=1, SSET_IMAGE_TAG, SSET_CPUS, SSET_REPLICAS, SSET_BASE_URL,
#   SSET_API_USER, SSET_API_KEY, SSET_CLUSTER_URL, SSET_CLUSTER_APIKEY
#
# Re-running restarts the engines only when something they use changed, such as
# the API user or a rotated API key.
# =============================================================================

NAMESPACE="cpd-streamsets-engine"
IMAGE_REPO="cp.icr.io/cp/cpd/ibm-streamsets-datacollector"
LIBS_REPO="cp.icr.io/cp/cpd/ibm-streamsets-datacollector-libs"

ENV_NAME=""
_positional=()
# Kept for a re-run as CPD_USERNAME when the service ID can't see the environment.
_ORIG_ARGS=("$@")
_AUTO_SERVICE_ID=false
PROJECT_FILTER="${SSET_PROJECT:-}"
PROVIDER="${SSET_PROVIDER:-}"
LOCAL="${SSET_LOCAL:-0}"
IMAGE_TAG="${SSET_IMAGE_TAG:-}"
CPUS="${SSET_CPUS:-}"
REPLICAS="${SSET_REPLICAS:-}"
API_URL="${SSET_BASE_URL:-}"
API_USER="${SSET_API_USER:-}"
API_KEY="${SSET_API_KEY:-}"
CLUSTER_URL="${SSET_CLUSTER_URL:-}"
CLUSTER_APIKEY="${SSET_CLUSTER_APIKEY:-}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project)    PROJECT_FILTER="$2"; shift 2 ;;
    --provider)   PROVIDER="$2"; shift 2 ;;
    --local)      LOCAL=1; shift ;;
    --image-tag)  IMAGE_TAG="$2"; shift 2 ;;
    --cpus)       CPUS="$2"; shift 2 ;;
    --replicas)   REPLICAS="$2"; shift 2 ;;
    --project-id)     SSET_PROJECT_ID="$2"; shift 2 ;;
    --environment-id) SSET_ENVIRONMENT_ID="$2"; shift 2 ;;
    --cpd-url)    API_URL="$2"; shift 2 ;;
    --username)   API_USER="$2"; shift 2 ;;
    --api-key)    API_KEY="$2"; shift 2 ;;
    --cluster-url)    CLUSTER_URL="$2"; shift 2 ;;
    --cluster-apikey) CLUSTER_APIKEY="$2"; shift 2 ;;
    -*) echo "[WARN] unknown argument: $1" >&2; shift ;;
    *)  _positional+=("$1"); shift ;;
  esac
done

# Plain words: the environment name, and optionally docker / podman / helm (or
# kubernetes) as the provider. A lone provider word is tried as an environment name
# first (see the lookup).
MAYBE_PROVIDER=""
for _w in "${_positional[@]}"; do
  if [[ "${_w}" == (docker|podman|helm|kubernetes) && -z "${MAYBE_PROVIDER}" && -z "${PROVIDER}" ]]; then
    MAYBE_PROVIDER="${_w}"
  elif [[ -z "${ENV_NAME}" ]]; then
    ENV_NAME="${_w}"
  else
    echo "[ERROR] Unexpected argument '${_w}' (environment name is '${ENV_NAME}')." >&2
    exit 1
  fi
done
# With another way to name the environment, docker / podman can only be the provider.
if [[ -n "${MAYBE_PROVIDER}" && ( -n "${ENV_NAME}" || -n "${SSET_ENVIRONMENT_ID:-}" ) ]]; then
  PROVIDER="${MAYBE_PROVIDER}"
  MAYBE_PROVIDER=""
fi
unset _positional _w

# Fall back to the default CPD URL / credentials when none were passed in.
API_URL="${API_URL:-${CPD_URL:-}}"
if [[ -z "${API_URL}" ]]; then
  echo "[ERROR] No CPD URL. Pass --cpd-url, or set CPD_URL in configs/cp4d_config/cpd_instance_details.sh." >&2
  exit 1
fi

CPD_BASE="${API_URL%/}"

# --- Who the engines run as ---
# Explicit --username / --api-key (or SSET_API_USER / SSET_API_KEY) win. Otherwise the
# service ID (STREAMSETS_SERVICE_ID, default svc-streamsets) when its API key is saved in
# service_id_credentials.txt (by 5.3_ensure_streamsets_service_id.sh) and signs in, else
# CPD_USERNAME. A --username without --api-key takes that user's saved key too.
SERVICE_ID="${STREAMSETS_SERVICE_ID-svc-streamsets}"
CREDENTIALS_FILE="${SERVICE_ID_CREDENTIALS_FILE:-${CONFIGS_ROOT:-${_CP4D_REPO_ROOT}/configs}/openshift_config/service_id_credentials.txt}"
# The API key saved under a user in the credentials file (the last one, if several).
saved_key() {
  [[ -f "${CREDENTIALS_FILE}" ]] || return 0
  awk -v u="$1" '
    /^apikey=/   { if (mine) key = substr($0, 8); next }
    /^#/ || /^$/ { next }
    /:/          { mine = (substr($0, 1, index($0, ":") - 1) == u) }
    END          { if (key != "") print key }
  ' "${CREDENTIALS_FILE}"
}

if [[ -n "${API_USER}" && -z "${API_KEY}" ]]; then
  if [[ "${API_USER}" == "${CPD_USERNAME:-}" ]]; then
    API_KEY="${CPD_APIKEY:-}"
  else
    API_KEY="$(saved_key "${API_USER}")"
    [[ -n "${API_KEY}" ]] && echo "[INFO] Using ${API_USER}'s API key from ${CREDENTIALS_FILE:t}."
  fi
  if [[ -z "${API_KEY}" ]]; then
    echo "[ERROR] No API key for ${API_USER}: pass --api-key, or run 5.3_ensure_streamsets_service_id.sh ${API_USER}" >&2
    echo "        to create one (saved in ${CREDENTIALS_FILE})." >&2
    exit 1
  fi
elif [[ -z "${API_USER}" && -z "${API_KEY}" && -n "${SERVICE_ID}" ]]; then
  _svc_key="$(saved_key "${SERVICE_ID}")"
  if [[ -n "${_svc_key}" ]] && cpdapi_login "${CPD_BASE}" "${SERVICE_ID}" api_key "${_svc_key}"; then
    API_USER="${SERVICE_ID}"
    API_KEY="${_svc_key}"
    _AUTO_SERVICE_ID=true
    echo "[INFO] Running the engines as service ID ${SERVICE_ID} (saved API key signs in)."
  elif [[ -n "${_svc_key}" ]]; then
    echo "[WARN] ${SERVICE_ID}'s saved API key does not sign in; falling back to ${CPD_USERNAME:-CPD_USERNAME}." >&2
    echo "       Re-run 5.3_ensure_streamsets_service_id.sh (or 5.x_full_streamsets_setup.sh) to fix it." >&2
  else
    echo "[INFO] No saved API key for service ID ${SERVICE_ID}; running the engines as ${CPD_USERNAME:-CPD_USERNAME}."
  fi
  unset _svc_key
fi

API_USER="${API_USER:-${CPD_USERNAME:-}}"
API_KEY="${API_KEY:-${CPD_APIKEY:-}}"
if [[ -z "${API_USER}" || -z "${API_KEY}" ]]; then
  echo "[ERROR] No credentials. Pass --username and --api-key, or set CPD_USERNAME / CPD_APIKEY" >&2
  echo "        in configs/cp4d_config/cpd_instance_details.sh." >&2
  exit 1
fi

# --- Authenticate against CPD ---
echo "[INFO] Authenticating to ${CPD_BASE} as ${API_USER}..."
if ! cpdapi_login "${CPD_BASE}" "${API_USER}" api_key "${API_KEY}"; then
  echo "[ERROR] Failed to get a bearer token from ${CPD_BASE}/icp4d-api/v1/authorize." >&2
  exit 1
fi

# Prints the response body; fails only when Software Hub is unreachable (like plain curl).
api_get() { cpdapi GET "$1"; [[ "${API_CODE}" != 000 ]] && print -r -- "${API_BODY}"; }

# --- Resolve the environment (project id, environment id, engine config) ---
# Any mix of: environment name (or nothing), --environment-id, --project <name|id>,
# --project-id. With nothing to go on, the only environment there is is used.
ENV_JSON="{}"
_found=false
if [[ -n "${SSET_PROJECT_ID:-}" && -n "${SSET_ENVIRONMENT_ID:-}" ]]; then
  cpdapi GET "/sset/engine_manager/v1/streamsets_environments/${SSET_ENVIRONMENT_ID}?project_id=${SSET_PROJECT_ID}"
  if [[ "${API_CODE}" == 200 ]]; then
    ENV_JSON="${API_BODY}"
    _found=true
  else
    echo "[WARN] Environment ${SSET_ENVIRONMENT_ID} not readable in project ${SSET_PROJECT_ID} (HTTP ${API_CODE}); searching for it." >&2
    PROJECT_FILTER=""
    SSET_PROJECT_ID=""
  fi
fi

if [[ "${_found}" != true ]]; then
  # A lone --project-id is just a project filter.
  [[ -n "${SSET_PROJECT_ID:-}" ]] && PROJECT_FILTER="${SSET_PROJECT_ID}"
  SSET_PROJECT_ID=""
  _what="${SSET_ENVIRONMENT_ID:+id ${SSET_ENVIRONMENT_ID}}"
  _what="${_what:-${ENV_NAME:+'${ENV_NAME}'}}"
  echo "[INFO] Looking up StreamSets environment ${_what:-(any)}${PROJECT_FILTER:+ in project '${PROJECT_FILTER}'}..."

  # "<guid>\t<name>" of the projects to search.
  _list_projects() {
    cpdapi GET "/v2/projects?limit=100"
    [[ "${API_CODE}" == 200 ]] || { echo "[ERROR] Listing projects failed (HTTP ${API_CODE}): ${API_BODY}" >&2; return 1; }
    print -r -- "${API_BODY}" | python3 -c '
import sys, json
flt = sys.argv[1]
for r in json.load(sys.stdin).get("resources", []):
    guid, name = r["metadata"]["guid"], r["entity"]["name"]
    if not flt or flt in (guid, name):
        print("%s\t%s" % (guid, name))
' "$1"
  }
  # Writes every environment of the given projects to the file $2, one JSON object a line.
  _collect() {
    local _pid _pname _try
    : > "$2"
    while IFS=$'\t' read -r _pid _pname; do
      [[ -n "${_pid}" ]] || continue
      # A failed call would read as "no environments here", so retry it before moving on.
      for _try in 1 2 3; do
        cpdapi GET "/sset/engine_manager/v1/streamsets_environments?project_id=${_pid}&limit=200"
        [[ "${API_CODE}" == 200 ]] && break
        sleep 3
      done
      if [[ "${API_CODE}" != 200 ]]; then
        echo "[WARN] Listing StreamSets environments in project '${_pname}' failed (HTTP ${API_CODE}); skipped." >&2
        continue
      fi
      print -r -- "${API_BODY}" | python3 -c '
import sys, json
try:
    data = json.load(sys.stdin)
except Exception:
    sys.exit(0)
items = data if isinstance(data, list) else next((v for v in data.values() if isinstance(v, list)), [])
for e in items:
    print(json.dumps({"pid": sys.argv[1], "pname": sys.argv[2], "env": e}))
' "${_pid}" "${_pname}" >> "$2"
    done <<< "$1"
  }
  # Picks the environment from the file $1. Prints "OK", "PROVIDER" (the lone docker /
  # podman word was not an environment) then the match as JSON, or an error message.
  _pick() {
    python3 - "$1" "${SSET_ENVIRONMENT_ID:-}" "${ENV_NAME:-${MAYBE_PROVIDER}}" "${MAYBE_PROVIDER}" <<'PICK'
import sys, json
path, want_id, want_name, maybe_provider = sys.argv[1:5]
rows = [json.loads(l) for l in open(path) if l.strip()]
def eid(e):
    m = e.get("metadata", {})
    return e.get("environment_id") or e.get("id") or m.get("asset_id") or ""
def ename(e):
    return e.get("name") or e.get("metadata", {}).get("name") or ""
def show(rs):
    return "; ".join("'%s' (%s) in project '%s'" % (ename(r["env"]), eid(r["env"]), r["pname"]) for r in rs)
status = "OK"
if want_id:
    hits = [r for r in rows if eid(r["env"]) == want_id]
elif want_name:
    hits = [r for r in rows if ename(r["env"]) == want_name]
    if not hits and maybe_provider:
        status, hits = "PROVIDER", rows   # it was the provider; fall through to "any"
else:
    hits = rows
if len(hits) == 1:
    print(status)
    print(json.dumps(hits[0]))
elif not hits:
    print("ERROR")
    print("not found. Available: " + (show(rows) or "none"))
else:
    print("ERROR")
    print(("%d environments match" % len(hits)) + ("" if (want_id or want_name) and status == "OK" else " (no name given)")
          + ": " + show(hits) + ". Pass the name, --environment-id or --project.")
PICK
  }

  _tmp="$(mktemp)"
  _collect "$(_list_projects "${PROJECT_FILTER}")" "${_tmp}"
  _pick_out="$(_pick "${_tmp}")"
  # An environment id is unique, so if a --project filter missed it, look everywhere.
  if [[ "${_pick_out%%$'\n'*}" == ERROR && -n "${SSET_ENVIRONMENT_ID:-}" && -n "${PROJECT_FILTER}" ]]; then
    _collect "$(_list_projects "")" "${_tmp}"
    _pick_out="$(_pick "${_tmp}")"
    [[ "${_pick_out%%$'\n'*}" != ERROR ]] && echo "[WARN] Environment ${SSET_ENVIRONMENT_ID} is not in project '${PROJECT_FILTER}'; using the project it is in." >&2
  fi
  rm -f "${_tmp}"

  _status="${_pick_out%%$'\n'*}"
  _body="${_pick_out#*$'\n'}"
  if [[ "${_status}" == ERROR && "${_body}" == "not found"* && "${_AUTO_SERVICE_ID}" == true \
        && -n "${CPD_USERNAME:-}" && -n "${CPD_APIKEY:-}" ]]; then
    # Environments are only listed to some project members; the service ID may not see
    # one created in the UI. Start over as CPD_USERNAME.
    echo "[WARN] ${API_USER} can't find this environment; retrying as ${CPD_USERNAME}." >&2
    SSET_API_USER="${CPD_USERNAME}" SSET_API_KEY="${CPD_APIKEY}" exec zsh "$0" "${_ORIG_ARGS[@]}"
  fi
  if [[ "${_status}" == ERROR ]]; then
    echo "[ERROR] StreamSets environment${_what:+ ${_what}}${PROJECT_FILTER:+ in project '${PROJECT_FILTER}'}: ${_body}" >&2
    echo "        (only projects ${API_USER} is a member of are searched)" >&2
    exit 1
  fi
  if [[ "${_status}" == PROVIDER ]]; then
    PROVIDER="${MAYBE_PROVIDER}"
    echo "[INFO] No environment named '${MAYBE_PROVIDER}'; taking it as the container provider."
  elif [[ -n "${MAYBE_PROVIDER}" ]]; then
    echo "[INFO] '${MAYBE_PROVIDER}' is an environment name here (use --provider for the provider)."
  fi
  SSET_PROJECT_ID="$(python3 -c 'import sys, json; print(json.loads(sys.argv[1])["pid"])' "${_body}")"
  ENV_JSON="$(python3 -c 'import sys, json; print(json.dumps(json.loads(sys.argv[1])["env"]))' "${_body}")"
  SSET_ENVIRONMENT_ID="$(python3 -c '
import sys, json
e = json.loads(sys.argv[1])
print(e.get("environment_id") or e.get("id") or e.get("metadata", {}).get("asset_id", ""))' "${ENV_JSON}")"
  unset -f _list_projects _collect _pick
  unset _tmp _pick_out _status _body _what
fi
unset _found MAYBE_PROVIDER
# The engine is named after the environment, so use its real name: a different name
# here would start a second engine for the same environment.
_real_name="$(python3 -c '
import sys, json
e = json.loads(sys.argv[1])
print(e.get("name") or e.get("metadata", {}).get("name") or "")
' "${ENV_JSON}" 2>/dev/null || true)"
if [[ -n "${_real_name}" && "${_real_name}" != "${ENV_NAME}" ]]; then
  [[ -n "${ENV_NAME}" ]] && echo "[WARN] Environment ${SSET_ENVIRONMENT_ID} is named '${_real_name}', not '${ENV_NAME}'; using '${_real_name}'." >&2
  ENV_NAME="${_real_name}"
fi
if [[ -z "${ENV_NAME}" ]]; then
  echo "[ERROR] Could not read the name of environment ${SSET_ENVIRONMENT_ID}; pass it as the first argument." >&2
  exit 1
fi
unset _real_name
echo "[INFO] Environment    : ${ENV_NAME}"
echo "[INFO] Project id     : ${SSET_PROJECT_ID}"
echo "[INFO] Environment id : ${SSET_ENVIRONMENT_ID}"

# Pull provider / engine version / cpus out of the environment config, wherever they live.
env_field() {
  python3 -c '
import sys, json
try:
    e = json.loads(sys.argv[1] or "{}")
except Exception:
    e = {}
want = sys.argv[2]
def walk(o):
    if isinstance(o, dict):
        for k, v in o.items():
            kl = k.lower()
            if want == "provider" and ("provider" in kl or "container" in kl) and str(v).lower() in ("docker", "podman", "helm", "kubernetes"):
                return str(v).lower()
            if want == "version" and kl in ("engine_version", "engine_image_tag", "image_tag") and v:
                return str(v)
            if want == "cpus" and ("cpu" in kl) and isinstance(v, (int, float, str)) and str(v):
                return str(v)
            r = walk(v)
            if r: return r
    elif isinstance(o, list):
        for i in o:
            r = walk(i)
            if r: return r
    return ""
print(walk(e))
' "${ENV_JSON}" "$1"
}

PROVIDER="${PROVIDER:-$(env_field provider)}"
IMAGE_TAG="${IMAGE_TAG:-$(env_field version)}"
IMAGE_TAG="${IMAGE_TAG:-7.9.0}"
if [[ -z "${CPUS}" ]]; then
  CPUS="$(env_field cpus)"
  CPUS="${CPUS:-4.0}"
  # With 2 CPUs the engines stop answering the control plane within minutes of
  # flow-editor use; the same image with 4 CPUs (IBM's default) does not. Only an
  # explicit --cpus goes below 4.
  if (( CPUS < 4 )); then
    echo "[WARN] Environment allocates ${CPUS} CPUs per engine; using 4.0 instead (pass --cpus to override)."
    CPUS=4.0
  fi
fi

# The UI's "Kubernetes (Helm)" provider is stored as "helm".
[[ "${PROVIDER:l}" == (kubernetes|k8s) ]] && PROVIDER=helm
PROVIDER="${PROVIDER:l}"
if [[ -z "${PROVIDER}" ]]; then
  if command -v docker &>/dev/null; then PROVIDER=docker
  elif command -v podman &>/dev/null; then PROVIDER=podman
  else PROVIDER=docker; fi
  echo "[WARN] No container provider in the environment config, defaulting to ${PROVIDER}."
fi
if [[ "${PROVIDER}" != (docker|podman|helm) ]]; then
  echo "[ERROR] Unsupported provider '${PROVIDER}' (expected docker, podman or helm)." >&2
  exit 1
fi
if [[ "${PROVIDER}" == helm ]] && (( LOCAL )); then
  echo "[ERROR] --local runs the engine with docker or podman; a helm environment's engines run on the cluster." >&2
  echo "        Drop --local, or pass --provider docker|podman to run this environment's engine locally anyway." >&2
  exit 1
fi

ENGINE_NAME="sset-engine-$(echo "${ENV_NAME}" | tr '[:upper:]' '[:lower:]' | tr -c 'a-z0-9-' '-' | sed 's/-*$//' | cut -c1-40)"
IMAGE="${IMAGE_REPO}:${IMAGE_TAG}"
LIBS_IMAGE="${LIBS_REPO}:${IMAGE_TAG}"

echo "[INFO] Provider       : ${PROVIDER}"
echo "[INFO] Image          : ${IMAGE}"
echo "[INFO] CPUs           : ${CPUS}"

export SSET_API_KEY="${API_KEY}"

# =============================================================================
# Local run with docker / podman
# =============================================================================
if (( LOCAL )); then
  if ! command -v "${PROVIDER}" &>/dev/null; then
    echo "[ERROR] ${PROVIDER} is not installed on this workstation." >&2
    exit 1
  fi
  if [[ -n "${IBM_ENTITLEMENT_KEY:-}" ]]; then
    echo "${IBM_ENTITLEMENT_KEY}" | ${PROVIDER} login cp.icr.io -u cp --password-stdin >/dev/null
  fi

  # The UI command mounts ~/.docker for registry auth; podman keeps its auth elsewhere.
  mount_args=()
  [[ "${PROVIDER}" == "docker" && -d "${HOME}/.docker" ]] && \
    mount_args=(--mount "type=bind,source=${HOME}/.docker/,target=/home/default/.docker,readonly")

  ${PROVIDER} rm -f "${ENGINE_NAME}" &>/dev/null || true
  CONTAINER_ID="$(${PROVIDER} run \
    "${mount_args[@]}" \
    -d \
    --name "${ENGINE_NAME}" \
    --cpus "${CPUS}" \
    -e SSET_PROJECT_ID="${SSET_PROJECT_ID}" \
    -e SSET_ENVIRONMENT_ID="${SSET_ENVIRONMENT_ID}" \
    -e SSET_BASE_URL="${CPD_BASE}" \
    -e SSET_API_USER="${API_USER}" \
    -e SSET_JUMPSTART_SYNC_REPOSITORY="${LIBS_IMAGE}" \
    -e SSET_API_KEY="${SSET_API_KEY}" \
    "${IMAGE}")"

  echo "[INFO] Engine container started: ${CONTAINER_ID}"
  echo "[INFO] Logs: ${PROVIDER} logs -f ${ENGINE_NAME}"
  exit 0
fi

# =============================================================================
# OpenShift run in the cpd-streamsets-engine namespace
# =============================================================================
# Either cluster flag alone falls back to cpd_vars.sh for the other half.
if [[ -n "${CLUSTER_APIKEY}" ]]; then
  CLUSTER_URL="${CLUSTER_URL:-${OCP_URL:-}}"
  if [[ -z "${CLUSTER_URL}" ]]; then
    echo "[ERROR] No cluster URL. Pass --cluster-url, or set OCP_URL in ./cpd_vars.sh." >&2
    exit 1
  fi
  echo "[INFO] Logging in to ${CLUSTER_URL}..."
  if [[ "${CLUSTER_APIKEY}" == sha256~* ]]; then
    # OpenShift API token (oc whoami -t / "Copy login command" in the console)
    oc login --server="${CLUSTER_URL}" --token="${CLUSTER_APIKEY}"
  else
    # IBM Cloud API key (ROKS clusters log in via IAM as user "apikey")
    oc login --server="${CLUSTER_URL}" --username=apikey --password="${CLUSTER_APIKEY}"
  fi
elif [[ -n "${CLUSTER_URL}" ]]; then
  if [[ -z "${LOGIN_ARGUMENTS:-}" ]]; then
    echo "[ERROR] No cluster credentials. Pass --cluster-apikey, or set LOGIN_ARGUMENTS in ./cpd_vars.sh." >&2
    exit 1
  fi
  echo "[INFO] Logging in to ${CLUSTER_URL}..."
  eval "oc login --server=\"${CLUSTER_URL}\" ${LOGIN_ARGUMENTS}"
else
  if [[ -z "${OC_LOGIN:-}" ]]; then
    echo "[ERROR] OC_LOGIN is not set. Set it in ./cpd_vars.sh, or pass --cluster-url / --cluster-apikey." >&2
    exit 1
  fi
  eval "${OC_LOGIN}"
fi

if oc get namespace "${NAMESPACE}" &>/dev/null; then
  echo "[INFO] Namespace ${NAMESPACE} already exists, reusing it."
else
  echo "[INFO] Creating namespace ${NAMESPACE}..."
  oc create namespace "${NAMESPACE}"
fi

# Copy the cluster's default pull secret (openshift-config/pull-secret) into the
# namespace so the engine pods get the same registry creds as the rest of the cluster.
PULL_SECRETS_YAML=""
if oc get secret pull-secret -n openshift-config &>/dev/null; then
  echo "[INFO] Copying cluster pull secret into ${NAMESPACE}..."
  oc create secret generic pull-secret -n "${NAMESPACE}" \
    --type=kubernetes.io/dockerconfigjson \
    --from-file=.dockerconfigjson=<(oc get secret pull-secret -n openshift-config \
      -o jsonpath='{.data.\.dockerconfigjson}' | base64 -d) \
    --dry-run=client -o yaml | oc apply -f -
  PULL_SECRETS_YAML+=$'\n        - name: pull-secret'
else
  echo "[WARN] openshift-config/pull-secret not found (or no access), skipping copy."
fi

# Dedicated cp.icr.io secret from the entitlement key, if one is set.
if [[ -n "${IBM_ENTITLEMENT_KEY:-}" ]]; then
  oc create secret docker-registry ibm-entitlement-key -n "${NAMESPACE}" \
    --docker-server=cp.icr.io --docker-username=cp --docker-password="${IBM_ENTITLEMENT_KEY}" \
    --dry-run=client -o yaml | oc apply -f -
  PULL_SECRETS_YAML+=$'\n        - name: ibm-entitlement-key'
fi

if [[ -z "${PULL_SECRETS_YAML}" ]]; then
  echo "[ERROR] No pull secret available for cp.icr.io (no cluster pull-secret, no IBM_ENTITLEMENT_KEY)." >&2
  exit 1
fi

# The engine also pulls stage libraries from cp.icr.io itself at startup, using
# /home/default/.docker/config.json (the UI command mounts ~/.docker there).
# Mount a pull secret at that path: the entitlement key if set, else the cluster one.
if [[ "${PULL_SECRETS_YAML}" == *ibm-entitlement-key* ]]; then
  DOCKER_CONFIG_SECRET="ibm-entitlement-key"
else
  DOCKER_CONFIG_SECRET="pull-secret"
fi

# (Helm environments: the chart keeps the key in a Secret of its own.)
if [[ "${PROVIDER}" != helm ]]; then
  oc create secret generic "${ENGINE_NAME}-apikey" -n "${NAMESPACE}" \
    --from-literal=SSET_API_KEY="${SSET_API_KEY}" \
    --dry-run=client -o yaml | oc apply -f -
fi

# Jumpstart (the engine's start-up step) installs the environment's stage
# libraries at every start. Without SSET_JUMPSTART_SYNC_REPOSITORY it looks for
# them as OCI referrers of the engine image, which cp.icr.io does not serve (404),
# so it installs nothing; with it (jumpstart 2.18+) it pulls each library from the
# libs image itself, at a few bytes/s from cp.icr.io (seen on 7.9.0: stuck for 40+
# min, the engine never started). So on the cluster the variable is not set, and
# the libraries come from ${LIBS_IMAGE} (laid out as
# streamsets-datacollector-<ver>/streamsets-libs/<lib>/lib), mounted as an image
# volume or the PVC from 5.1_cache_streamsets_stage_libs.sh: each of the
# environment's libraries gets a real directory in streamsets-libs with its
# contents symlinked, so jumpstart sees it as already installed.
SDC_HOME="/opt/streamsets-datacollector-${IMAGE_TAG##*_}"

# The environment's stage libraries (their IDs are the directory names in the
# libs image). Only these are linked, so an environment with fewer libraries gets
# a smaller engine from the same image or cache. Empty (environment not read):
# every library.
STAGE_LIBS="$(python3 -c '
import sys, json
def find(o):
    if isinstance(o, dict):
        if isinstance(o.get("stage_libs"), list):
            return o["stage_libs"]
        o = list(o.values())
    if isinstance(o, list):
        for v in o:
            r = find(v)
            if r is not None:
                return r
    return None
try:
    libs = find(json.loads(sys.argv[1] or "{}")) or []
except Exception:
    libs = []
print(" ".join(l if isinstance(l, str) else l.get("stage_lib_id", "") for l in libs))
' "${ENV_JSON}")"
if [[ -n "${STAGE_LIBS}" ]]; then
  echo "[INFO] Stage libs     : the environment's ${#${=STAGE_LIBS}} libraries"
else
  echo "[WARN] Could not read the environment's stage libraries; linking every library in the image."
fi

# If 5.1_cache_streamsets_stage_libs.sh has copied the libs image into a shared
# PVC, mount that instead, so no node has to pull the image before its engine starts.
STAGELIBS_PVC="sset-stagelibs-$(print -r -- "${IMAGE_TAG:l}" | tr -c 'a-z0-9-' '-' | sed 's/-*$//')"
if [[ "$(oc get pvc "${STAGELIBS_PVC}" -n "${NAMESPACE}" \
      -o jsonpath='{.metadata.annotations.streamsets/stagelibs-image}' 2>/dev/null || true)" == "${LIBS_IMAGE}" ]]; then
  echo "[INFO] Stage libs src : cached in PVC ${STAGELIBS_PVC}"
  STAGELIBS_VOLUME_YAML="persistentVolumeClaim:
            claimName: ${STAGELIBS_PVC}
            readOnly: true"
else
  # Without the ImageVolume feature gate (off on OpenShift 4.19 and earlier) the
  # API server silently drops an image volume, and the engines would start with
  # only the image's 3 built-in libraries. A server-side dry run shows whether the
  # volume survives.
  _probe="$(oc create -n "${NAMESPACE}" --dry-run=server -o jsonpath='{.spec.volumes[0].image.reference}' -f - 2>/dev/null <<EOF || true
apiVersion: v1
kind: Pod
metadata:
  name: sset-imagevolume-probe
spec:
  containers:
    - name: probe
      image: ${IMAGE}
  volumes:
    - name: libs
      image:
        reference: ${LIBS_IMAGE}
EOF
)"
  if [[ "${_probe}" != "${LIBS_IMAGE}" ]]; then
    echo "[ERROR] The stage libraries are not cached in PVC ${STAGELIBS_PVC}, and this cluster cannot mount" >&2
    echo "        the libs image directly (no ImageVolume support). Run 5.1_cache_streamsets_stage_libs.sh" >&2
    echo "        --image-tag ${IMAGE_TAG} first, then re-run this script." >&2
    exit 1
  fi
  unset _probe
  echo "[INFO] Stage libs src : ${LIBS_IMAGE}, pulled by each node (5.1_cache_streamsets_stage_libs.sh caches it once)"
  STAGELIBS_VOLUME_YAML="image:
            reference: ${LIBS_IMAGE}
            pullPolicy: IfNotPresent"
fi

# Init container script: seed streamsets-libs with the image's built-in libs, then
# link in the environment's other libraries (all of them when STAGE_LIBS is empty);
# seed /data and /logs from the image when they are still empty.
read -r -d '' LINK_SCRIPT <<'SH' || true
set -e
# Empty when the source volume was dropped or the cache is empty:
# fail rather than start an engine with only the built-in libraries.
if ! ls -d /stagelibs/streamsets-datacollector-*/streamsets-libs/* >/dev/null 2>&1; then
  echo "ERROR: no stage libraries under /stagelibs (volume not mounted, or the cache is empty)"
  exit 1
fi
cp -R SDC_HOME_DIR/streamsets-libs/* /target/
for lib in /stagelibs/streamsets-datacollector-*/streamsets-libs/*; do
  name="$(basename "$lib")"
  [ -e "/target/$name" ] && continue
  case " $STAGE_LIBS " in
    # A real directory with its contents linked: jumpstart counts only directories
    # as installed libraries (a symlinked library would be downloaded again).
    "  "|*" $name "*) mkdir "/target/$name" && ln -s "$lib"/* "/target/$name/" ;;
  esac
done
for name in $STAGE_LIBS; do
  [ -e "/target/$name" ] || echo "WARNING: stage library $name is not in the libs image"
done
echo "streamsets-libs now has $(ls /target | wc -l) stage libraries"
[ -n "$(ls -A /seed-data 2>/dev/null)" ] || cp -R /data/. /seed-data/
[ -n "$(ls -A /seed-logs 2>/dev/null)" ] || cp -R /logs/. /seed-logs/
SH
LINK_SCRIPT="${LINK_SCRIPT//SDC_HOME_DIR/${SDC_HOME}}"

# Engines can stop answering the control plane while staying "online": after a
# few flow-editor requests are tunnelled to an engine at once, every sync-up to
# the engine gateway times out (logged every 15s with a consecutive-error count)
# and only a restart recovers it. The liveness probe restarts the container once
# that has gone on for 12 errors (~3 min), or once the engine passes 2500
# threads: every tunnelled request also leaks an HttpClient with its own thread
# pool, and around 3500 threads the 1 GB heap is full. /data (holds sdc.id) and /logs are
# emptyDirs, so the engine comes back under the same engine ID and keeps its log
# from before the restart.
SYNCUP_PROBE='t=$(sed -n "s/^Threads:[[:space:]]*//p" /proc/1/status)
if [ "${t:-0}" -gt 2500 ]; then echo "engine has $t threads (leaked HTTP clients)"; exit 1; fi
l=$(grep "Error sending sync-up request (consecutive errors:" /logs/sdc.log 2>/dev/null | tail -n 1)
[ -n "$l" ] || exit 0
n=$(echo "$l" | sed -E "s/.*consecutive errors: ([0-9]+).*/\1/")
age=$(( $(date +%s) - $(date -d "$(echo "$l" | cut -c1-19)" +%s) ))
if [ "$age" -le 60 ] && [ "$n" -ge 12 ]; then echo "gateway sync-up failing: $n consecutive errors"; exit 1; fi'
# Indented to sit inside the YAML block scalar below.
NL=$'\n'
SYNCUP_PROBE_YAML="${SYNCUP_PROBE//${NL}/${NL}                  }"
LINK_SCRIPT_YAML="${LINK_SCRIPT//${NL}/${NL}              }"

# Keep a replica count that was scaled up after the first run, unless one was passed
# (from either kind, so switching the provider keeps it too).
if [[ -z "${REPLICAS}" ]]; then
  REPLICAS="$(oc get deployment "${ENGINE_NAME}" -n "${NAMESPACE}" -o jsonpath='{.spec.replicas}' 2>/dev/null || true)"
  REPLICAS="${REPLICAS:-$(oc get statefulset "${ENGINE_NAME}" -n "${NAMESPACE}" -o jsonpath='{.spec.replicas}' 2>/dev/null || true)}"
  REPLICAS="${REPLICAS:-1}"
fi

# =============================================================================
# Kubernetes (Helm) environments: IBM's Data Collector chart
# =============================================================================
# The chart (a StatefulSet, one /data PVC per replica, the API key in a Secret it
# creates) is what the UI's "Kubernetes (Helm)" run command installs. The release is
# named ${ENGINE_NAME} and fullnameOverride keeps every resource on that name. On
# top of the UI command: the stage libraries are linked in exactly like the
# Deployment below (jumpstart can't fetch them from cp.icr.io either), the sync-up
# liveness probe replaces the chart's HTTP one, and an engine of the other kind for
# the same environment is removed so the two don't run side by side.
if [[ "${PROVIDER}" == helm ]]; then
  HELM_CHART="${SSET_HELM_CHART:-oci://icr.io/streamsets/datacollector-helm-chart}"
  HELM_CHART_VERSION="${SSET_HELM_CHART_VERSION:-}"
  # Empty: the cluster's default storage class.
  HELM_STORAGE_CLASS="${SSET_HELM_STORAGE_CLASS-${STG_CLASS_BLOCK:-}}"

  if ! command -v helm &>/dev/null; then
    echo "[WARN] helm is not installed; offering src/utilities/cli_tool_utils/install_helm.sh" >&2
    zsh "${_CP4D_REPO_ROOT}/src/utilities/cli_tool_utils/install_helm.sh" || true
    if ! command -v helm &>/dev/null; then
      echo "[ERROR] helm is required for Kubernetes (Helm) environments." >&2
      exit 1
    fi
  fi

  if oc get deployment "${ENGINE_NAME}" -n "${NAMESPACE}" &>/dev/null; then
    echo "[INFO] Removing the docker/podman-style Deployment ${ENGINE_NAME} (the environment now uses Helm)..."
    oc delete deployment "${ENGINE_NAME}" -n "${NAMESPACE}" --wait=true
    oc delete secret "${ENGINE_NAME}-apikey" -n "${NAMESPACE}" --ignore-not-found >/dev/null
  fi

  if [[ "${STAGELIBS_VOLUME_YAML}" == persistentVolumeClaim:* ]]; then
    _src_kind=pvc
  else
    _src_kind=image
  fi
  _values="$(mktemp)"
  chmod 600 "${_values}"
  # JSON is YAML; built in python so no value needs quoting by hand. The API key
  # goes in this file (deleted below), not on the helm command line.
  ENGINE_NAME="${ENGINE_NAME}" REPLICAS="${REPLICAS}" IMAGE="${IMAGE}" LIBS_IMAGE="${LIBS_IMAGE}" \
  REG_SECRET="${DOCKER_CONFIG_SECRET}" PROJECT_ID="${SSET_PROJECT_ID}" ENVIRONMENT_ID="${SSET_ENVIRONMENT_ID}" \
  BASE_URL="${CPD_BASE}" ENGINE_USER="${API_USER}" CPUS="${CPUS}" STORAGE_CLASS="${HELM_STORAGE_CLASS}" \
  SRC_KIND="${_src_kind}" STAGELIBS_PVC="${STAGELIBS_PVC}" SDC_HOME="${SDC_HOME}" STAGE_LIBS="${STAGE_LIBS}" \
  LINK_SCRIPT="${LINK_SCRIPT}" SYNCUP_PROBE="${SYNCUP_PROBE}" python3 -c '
import json, os, sys
e = os.environ
src = ({"name": "stagelibs-source", "persistentVolumeClaim": {"claimName": e["STAGELIBS_PVC"], "readOnly": True}}
       if e["SRC_KIND"] == "pvc" else
       {"name": "stagelibs-source", "image": {"reference": e["LIBS_IMAGE"], "pullPolicy": "IfNotPresent"}})
values = {
    "fullnameOverride": e["ENGINE_NAME"],
    "replicaCount": int(e["REPLICAS"]),
    "image": {"name": e["IMAGE"], "registrySecret": e["REG_SECRET"]},
    "config": {"projectId": e["PROJECT_ID"], "environmentId": e["ENVIRONMENT_ID"],
               "baseUrl": e["BASE_URL"], "apiUser": e["ENGINE_USER"]},
    "apiKeySecret": {"create": True, "value": e["SSET_API_KEY"]},
    "resources": {"requests": {"cpu": e["CPUS"]}, "limits": {"cpu": e["CPUS"]}},
    "persistence": {"storageClassName": e["STORAGE_CLASS"]},
    "extraPodLabels": {"streamsets/environment-id": e["ENVIRONMENT_ID"]},
    "extraEnv": [
        # OpenShift runs the pod as a random UID, so point at the mounted creds explicitly.
        {"name": "DOCKER_CONFIG", "value": "/home/default/.docker"},
    ],
    "extraVolumes": [src, {"name": "stage-libs", "emptyDir": {}}, {"name": "sdc-logs", "emptyDir": {}}],
    "extraVolumeMounts": [
        {"name": "stagelibs-source", "mountPath": "/stagelibs", "readOnly": True},
        {"name": "stage-libs", "mountPath": e["SDC_HOME"] + "/streamsets-libs"},
        {"name": "sdc-logs", "mountPath": "/logs"},
    ],
    "extraInitContainers": [{
        "name": "link-stage-libs", "image": e["IMAGE"], "imagePullPolicy": "IfNotPresent",
        "env": [{"name": "STAGE_LIBS", "value": e["STAGE_LIBS"]}],
        "command": ["sh", "-c"], "args": [e["LINK_SCRIPT"]],
        "volumeMounts": [
            {"name": "stagelibs-source", "mountPath": "/stagelibs", "readOnly": True},
            {"name": "stage-libs", "mountPath": "/target"},
            {"name": "data", "mountPath": "/seed-data"},
            {"name": "sdc-logs", "mountPath": "/seed-logs"},
        ],
    }],
    # null drops the chart default httpGet, so exec is the only handler.
    "livenessProbe": {"enabled": True, "httpGet": None, "exec": {"command": ["sh", "-c", e["SYNCUP_PROBE"]]},
                      "initialDelaySeconds": 120, "periodSeconds": 30, "timeoutSeconds": 10, "failureThreshold": 2},
}
json.dump(values, open(sys.argv[1], "w"), indent=1)
' "${_values}"

  # A release left half-done (interrupted, or a first install that failed) would make
  # the upgrade fail: remove it first. Its /data PVCs stay and are reused.
  _state="$(helm status "${ENGINE_NAME}" -n "${NAMESPACE}" -o json 2>/dev/null | python3 -c '
import json, sys
d = json.load(sys.stdin)
print(d.get("info", {}).get("status", ""), d.get("version", 0))' 2>/dev/null || true)"
  if [[ "${_state%% *}" == pending-* || "${_state}" == "failed 1" ]]; then
    echo "[INFO] Release ${ENGINE_NAME} is '${_state%% *}' from an earlier run; removing it before installing again..."
    helm uninstall "${ENGINE_NAME}" -n "${NAMESPACE}" --wait
  fi
  unset _state

  _ver_args=()
  [[ -n "${HELM_CHART_VERSION}" ]] && _ver_args=(--version "${HELM_CHART_VERSION}")
  echo "[INFO] Chart          : ${HELM_CHART}${HELM_CHART_VERSION:+ ${HELM_CHART_VERSION}}"
  echo "[INFO] Release        : ${ENGINE_NAME} (${REPLICAS} replica(s), /data on ${HELM_STORAGE_CLASS:-the default storage class})"
  _rc=0
  helm upgrade --install "${ENGINE_NAME}" "${HELM_CHART}" "${_ver_args[@]}" \
    --namespace "${NAMESPACE}" -f "${_values}" --wait --timeout 15m || _rc=$?
  rm -f "${_values}"
  if (( _rc != 0 )); then
    echo "[ERROR] helm upgrade --install failed (exit ${_rc}). Pods:" >&2
    oc get pods -n "${NAMESPACE}" -l "app.kubernetes.io/instance=${ENGINE_NAME}" >&2 || true
    exit "${_rc}"
  fi
  unset _values _src_kind _ver_args _rc
  echo "[INFO] Engine running. Logs: oc logs -f statefulset/${ENGINE_NAME} -n ${NAMESPACE}"
  echo "[INFO] Remove it with: helm uninstall ${ENGINE_NAME} -n ${NAMESPACE} (its /data PVCs stay; delete them with"
  echo "       oc delete pvc -l app.kubernetes.io/instance=${ENGINE_NAME} -n ${NAMESPACE})"
  exit 0
fi

# A Helm release of this environment's engine (the environment used to be Helm): remove it.
if command -v helm &>/dev/null && helm status "${ENGINE_NAME}" -n "${NAMESPACE}" &>/dev/null; then
  echo "[INFO] Removing Helm release ${ENGINE_NAME} (the environment now uses ${PROVIDER})..."
  helm uninstall "${ENGINE_NAME}" -n "${NAMESPACE}" --wait
fi

# The engines read the API key from the secret only when they start. A hash of it
# on the pod template makes a re-run after a key rotation restart them with the new one.
API_KEY_SHA="$(python3 -c 'import hashlib,sys; print(hashlib.sha256(sys.argv[1].encode()).hexdigest()[:16])' "${SSET_API_KEY}")"

oc apply -f - <<EOF
apiVersion: apps/v1
kind: Deployment
metadata:
  name: ${ENGINE_NAME}
  namespace: ${NAMESPACE}
  labels:
    app: ${ENGINE_NAME}
    streamsets/environment-id: "${SSET_ENVIRONMENT_ID}"
spec:
  replicas: ${REPLICAS}
  selector:
    matchLabels:
      app: ${ENGINE_NAME}
  template:
    metadata:
      labels:
        app: ${ENGINE_NAME}
      annotations:
        streamsets/api-key-sha256: "${API_KEY_SHA}"
    spec:
      imagePullSecrets:${PULL_SECRETS_YAML}
      volumes:
        - name: docker-config
          secret:
            secretName: ${DOCKER_CONFIG_SECRET}
            items:
              - key: .dockerconfigjson
                path: config.json
        - name: stagelibs-source
          ${STAGELIBS_VOLUME_YAML}
        - name: stage-libs
          emptyDir: {}
        - name: sdc-data
          emptyDir: {}
        - name: sdc-logs
          emptyDir: {}
      initContainers:
        # Seed streamsets-libs with the image's built-in libs, then link in the
        # environment's other libraries (all of them when STAGE_LIBS is empty).
        - name: link-stage-libs
          image: ${IMAGE}
          imagePullPolicy: IfNotPresent
          env:
            - name: STAGE_LIBS
              value: "${STAGE_LIBS}"
          command: ["sh", "-c"]
          args:
            - |
              ${LINK_SCRIPT_YAML}
          volumeMounts:
            - name: stagelibs-source
              mountPath: /stagelibs
              readOnly: true
            - name: stage-libs
              mountPath: /target
            - name: sdc-data
              mountPath: /seed-data
            - name: sdc-logs
              mountPath: /seed-logs
      containers:
        - name: datacollector
          image: ${IMAGE}
          imagePullPolicy: IfNotPresent
          env:
            - name: SSET_PROJECT_ID
              value: "${SSET_PROJECT_ID}"
            - name: SSET_ENVIRONMENT_ID
              value: "${SSET_ENVIRONMENT_ID}"
            - name: SSET_BASE_URL
              value: "${CPD_BASE}"
            - name: SSET_API_USER
              value: "${API_USER}"
            # OpenShift runs the pod as a random UID, so point at the mounted creds explicitly.
            - name: DOCKER_CONFIG
              value: /home/default/.docker
            - name: SSET_API_KEY
              valueFrom:
                secretKeyRef:
                  name: ${ENGINE_NAME}-apikey
                  key: SSET_API_KEY
          volumeMounts:
            - name: docker-config
              mountPath: /home/default/.docker
              readOnly: true
            - name: stagelibs-source
              mountPath: /stagelibs
              readOnly: true
            - name: stage-libs
              mountPath: ${SDC_HOME}/streamsets-libs
            - name: sdc-data
              mountPath: /data
            - name: sdc-logs
              mountPath: /logs
          livenessProbe:
            exec:
              command:
                - sh
                - -c
                - |
                  ${SYNCUP_PROBE_YAML}
            initialDelaySeconds: 120
            periodSeconds: 30
            timeoutSeconds: 10
            failureThreshold: 2
          resources:
            limits:
              cpu: "${CPUS}"
EOF

echo "[INFO] Waiting for ${ENGINE_NAME} to become ready..."
oc rollout status deployment/"${ENGINE_NAME}" -n "${NAMESPACE}" --timeout=10m
echo "[INFO] Engine running. Logs: oc logs -f deployment/${ENGINE_NAME} -n ${NAMESPACE}"
