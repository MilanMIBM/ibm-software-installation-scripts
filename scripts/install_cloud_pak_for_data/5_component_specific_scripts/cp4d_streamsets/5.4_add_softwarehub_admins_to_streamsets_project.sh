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
# configs/cp4d_config/cpd_vars.sh sets its own SCRIPT_DIR, so keep this script's folder separately.
HERE="${0:A:h}"

# =============================================================================
# 5.4_add_softwarehub_admins_to_streamsets_project.sh
# -----------------------------------------------------------------------------
# Adds every Software Hub administrator to the project the StreamSets engines
# belong to, using cp4d_general/5_add_softwarehub_admins_to_project.sh.
#
# The project is found automatically: each engine Deployment or StatefulSet in
# cpd-streamsets-engine (from 5.2_create_streamsets_engine.sh) carries its
# project id (SSET_PROJECT_ID), which is looked up by name. Engines of several
# projects: every one of them is done. No engines yet: STREAMSETS_PROJECT_NAME,
# else data_platform (5.x_full_streamsets_setup.sh's default).
#
# Usage:
#   ./5.4_add_softwarehub_admins_to_streamsets_project.sh [--project <name>] [--engine <deployment>]
#                                            [--role admin|editor|viewer] [--exclude <user>]... [--dry-run]
#   --project <name>       skip the lookup and use this project
#   --engine <deployment>  only the project of this engine (e.g. sset-engine-streamsets)
#   other options          passed to 5_add_softwarehub_admins_to_project.sh
# =============================================================================

NAMESPACE="cpd-streamsets-engine"
PROJECTS=()
ENGINE=""
PASS=()

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project) PROJECTS+=("$2"); shift 2 ;;
    --engine)  ENGINE="$2"; shift 2 ;;
    --role|--exclude) PASS+=("$1" "$2"); shift 2 ;;
    --dry-run) PASS+=("$1"); shift ;;
    *) echo "[ERROR] unknown argument: $1" >&2; exit 1 ;;
  esac
done

if (( ${#PROJECTS} == 0 )); then
  if [[ -n "${OC_LOGIN:-}" ]]; then
    eval "${OC_LOGIN}"
  elif ! oc whoami &>/dev/null; then
    echo "[ERROR] oc is not logged in and OC_LOGIN is not set (configs/cp4d_config/cpd_vars.sh)." >&2
    exit 1
  fi

  # "<deployment> <project id>" per engine.
  # Deployments (docker / podman environments) and StatefulSets (Helm environments).
  _engines="$(oc get deploy,statefulset -n "${NAMESPACE}" -o json 2>/dev/null | python3 -c '
import json, sys
for d in json.load(sys.stdin).get("items", []):
    for c in d["spec"]["template"]["spec"]["containers"]:
        pid = next((e.get("value") for e in c.get("env", []) if e["name"] == "SSET_PROJECT_ID"), "")
        if pid:
            print(d["metadata"]["name"], pid)
            break
' || true)"
  if [[ -n "${ENGINE}" ]]; then
    _engines="$(awk -v e="${ENGINE}" '$1 == e' <<< "${_engines}")"
    [[ -n "${_engines}" ]] || { echo "[ERROR] No StreamSets engine '${ENGINE}' in ${NAMESPACE}." >&2; exit 1; }
  fi

  if [[ -z "${_engines}" ]]; then
    PROJECTS=("${STREAMSETS_PROJECT_NAME:-data_platform}")
    echo "[INFO] No StreamSets engines in ${NAMESPACE}; using project '${PROJECTS[1]}'."
  else
    for var in CPD_URL CPD_USERNAME CPD_APIKEY; do
      if [[ -z "${(P)var:-}" ]]; then
        echo "[ERROR] ${var} is not set. Check configs/cp4d_config/cpd_instance_details.sh." >&2
        exit 1
      fi
    done
    if ! cpdapi_login "${CPD_URL%/}" "${CPD_USERNAME}" api_key "${CPD_APIKEY}"; then
      echo "[ERROR] Failed to sign in to ${CPD_URL%/} as ${CPD_USERNAME}." >&2
      exit 1
    fi
    for _pid in $(awk '{ print $2 }' <<< "${_engines}" | sort -u); do
      cpdapi GET "/v2/projects/${_pid}"
      if [[ "${API_CODE}" != 200 ]]; then
        echo "[WARN] Project ${_pid} (engines: $(awk -v p="${_pid}" '$2 == p { printf "%s ", $1 }' <<< "${_engines}")) is not readable by ${CPD_USERNAME} (HTTP ${API_CODE}); skipped." >&2
        continue
      fi
      _name="$(python3 -c 'import sys, json; print(json.loads(sys.argv[1])["entity"]["name"])' "${API_BODY}")"
      echo "[INFO] Engines $(awk -v p="${_pid}" '$2 == p { printf "%s ", $1 }' <<< "${_engines}")-> project '${_name}' (${_pid})"
      PROJECTS+=("${_name}")
    done
    (( ${#PROJECTS} )) || { echo "[ERROR] None of the engines' projects could be read." >&2; exit 1; }
  fi
  unset _engines _pid _name
fi

for _p in "${PROJECTS[@]}"; do
  echo
  echo "[INFO] ===== Software Hub administrators -> '${_p}' ====="
  "${HERE}/../cp4d_general/5_add_softwarehub_admins_to_project.sh" "${_p}" "${PASS[@]}"
done
