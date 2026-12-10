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
# x.1_patch_toggle_streamsets_jetstream.sh
# -----------------------------------------------------------------------------
# *** TEMPORARY WORKAROUND (added 2026-12-09, Software Hub 5.4.0 patch 9,
# *** StreamSets operator 6.4.9). Remove this script and run it with "off" once a
# *** Software Hub refresh ships Jetstream versions of its own: check with
# *** "status" after each StreamSets upgrade. While on, the SDIInstaller CR
# *** carries the annotation streamsets.workaround/jetstream=<this script>.
#
# Makes Jetstream (the Flink engine) selectable in the StreamSets UI, or puts the
# stock setup back.
#
# Software Hub 5.4 (StreamSets operator 6.4.9) ships no Jetstream versions: the
# engine manager only knows the Data Collector versions the operator lists from
# cp.icr.io, so every Jetstream environment fails with "JETSTREAM engine version
# not found". The operator does have a switch for the engine registry,
# global.engineRegistry.mode, settable through the SDIInstaller CR (spec.values
# is overlaid onto every chart's global values, so it survives reconciles):
#
#   on   mode oci, prefix icr.io/streamsets: the engine manager lists versions
#        from IBM's public engine registry, the one SaaS uses. Both engine types
#        then show in the UI:
#          Data Collector  icr.io/streamsets/datacollector  (7.9.0, 7.10.0, ...)
#          Jetstream       icr.io/streamsets/jetstream       (1.0.0 ... 1.7.0)
#        The UI's Jetstream run command uses the chart
#        oci://icr.io/streamsets/jetstream-helm-chart (0.1.0, the only release).
#        Pick the version in the UI; 1.7.0 is the newest.
#   off  mode compat (the operator default): versions come from the operator's
#        cp.icr.io list again (Data Collector 7.9.0 only, no Jetstream).
#
# Not affected either way: engines from 5.2_create_streamsets_engine.sh always
# run the entitled cp.icr.io Data Collector image with the 5.1 stage-libs cache,
# and running engines are never touched. Switching (on or off) makes the
# operator roll every StreamSets service pod: the StreamSets UI shows load
# errors for ~10 min until the sdi-ui pods are back (CR status Completed).
# Unsupported by IBM: public images are the SaaS builds.
#
# Usage:
#   ./x.1_patch_toggle_streamsets_jetstream.sh [on|off|status] [--prefix <registry/namespace>]
#     no action   flip the current state
#     --prefix    oci registry for "on" (default icr.io/streamsets)
# =============================================================================

ACTION=""
PREFIX="${SSET_OCI_ENGINE_REGISTRY:-icr.io/streamsets}"
TIMEOUT_MIN="${SSET_TOGGLE_TIMEOUT_MIN:-20}"
EM_DEPLOY="ibm-streamsets-sdi-engine-manager"
EM_PROPS="ibm-streamsets-sdi-engine-manager-properties"
EV="/sset/engine_manager/v2/streamsets_engine_versions"
MARKER="streamsets.workaround/jetstream"

while [[ $# -gt 0 ]]; do
  case "$1" in
    on|off|status) ACTION="$1"; shift ;;
    --prefix) PREFIX="${2%/}"; shift 2 ;;
    -h|--help) sed -n '/^# x.1_/,/^# =====/p' "$0"; exit 0 ;;
    *) echo "[ERROR] unknown argument: $1" >&2; exit 1 ;;
  esac
done

if [[ -n "${OC_LOGIN:-}" ]]; then
  eval "${OC_LOGIN}" >/dev/null
elif ! oc whoami &>/dev/null; then
  echo "[ERROR] oc is not logged in and OC_LOGIN is not set (configs/cp4d_config/cpd_vars.sh)." >&2
  exit 1
fi

_cr="$(oc get sdiinstallers -A -o jsonpath='{range .items[*]}{.metadata.namespace}/{.metadata.name}{"\n"}{end}' 2>/dev/null | head -1)"
[[ -n "${_cr}" ]] || { echo "[ERROR] No SDIInstaller CR found: is StreamSets installed?" >&2; exit 1; }
NS="${_cr%%/*}"; CR="${_cr##*/}"; unset _cr

# Mode the engine manager runs in now: compat mounts a version directory.
live_mode() {
  oc get cm "${EM_PROPS}" -n "${NS}" -o jsonpath='{.data.application\.properties}' 2>/dev/null \
    | grep -q '^ *engine.version.sync.sync-directory=' && echo compat || echo oci
}
cr_mode() {
  local m; m="$(oc get sdiinstaller "${CR}" -n "${NS}" -o jsonpath='{.spec.values.engineRegistry.mode}' 2>/dev/null)"
  echo "${m:-compat}"
}

api_login() {
  for var in CPD_URL CPD_USERNAME CPD_APIKEY; do
    [[ -n "${(P)var:-}" ]] || { echo "[ERROR] ${var} is not set. Check configs/cp4d_config/cpd_instance_details.sh." >&2; exit 1; }
  done
  cpdapi_login "${CPD_URL%/}" "${CPD_USERNAME}" api_key "${CPD_APIKEY}" \
    || { echo "[ERROR] Failed to sign in to ${CPD_URL%/} as ${CPD_USERNAME}." >&2; exit 1; }
}

# "<count> <versions...>" for one engine type ("? " when the list can't be read).
versions() {
  cpdapi GET "${EV}/$1"
  [[ "${API_CODE}" == 200 ]] || { echo "? (HTTP ${API_CODE})"; return; }
  python3 -c '
import json, sys, re
vs = [v for v in json.loads(sys.argv[1]).get("streamsets_engine_versions", []) if not v.get("disabled")]
key = lambda v: [int(x) for x in re.findall(r"\d+", re.sub(r"^JDK\d+_", "", v["engine_version_id"]))]
vs.sort(key=key)
print(len(vs), " ".join(v["engine_version_id"] for v in vs), "|", vs[-1].get("image_tag", "") if vs else "")' "${API_BODY}"
}

show() {
  local dc js
  dc="$(versions data_collector)"; js="$(versions jetstream)"
  echo "[INFO]   Data Collector : ${dc%% *} version(s): ${${dc#* }%% |*}"
  [[ "${dc}" == *"| "?* ]] && echo "[INFO]                    newest image ${dc##*| }"
  echo "[INFO]   Jetstream      : ${js%% *} version(s): ${${js#* }%% |*}"
  [[ "${js}" == *"| "?* ]] && echo "[INFO]                    newest image ${js##*| }"
}

echo "[WARN] TEMPORARY WORKAROUND: Jetstream from IBM's public engine registry (Software Hub 5.4 ships none). Not supported by IBM; switch off once a refresh ships Jetstream." >&2
CURRENT="$(live_mode)"
echo "[INFO] StreamSets CR ${NS}/${CR}: engine registry mode ${CURRENT} (CR asks for $(cr_mode))."

if [[ "${ACTION}" == status ]]; then
  _m="$(oc get sdiinstaller "${CR}" -n "${NS}" -o jsonpath="{.metadata.annotations.${MARKER//./\\.}}" 2>/dev/null)"
  [[ -n "${_m}" ]] && echo "[INFO] Marker on the CR: ${_m}"
  api_login
  show
  exit 0
fi
[[ -n "${ACTION}" ]] || { [[ "${CURRENT}" == oci ]] && ACTION=off || ACTION=on; echo "[INFO] No action given: switching ${ACTION}."; }

if [[ "${ACTION}" == on ]]; then
  WANT=oci
  PATCH="{\"spec\":{\"values\":{\"engineRegistry\":{\"mode\":\"oci\",\"prefix\":\"${PREFIX}\",\"private\":false}}}}"
else
  WANT=compat
  # The chart defaults, set explicitly: dropping the keys from the CR is not
  # guaranteed to clear values the operator overlaid before.
  PATCH='{"spec":{"values":{"engineRegistry":{"mode":"compat","prefix":"","private":false}}}}'
fi

if [[ "${CURRENT}" == "${WANT}" && "$(cr_mode)" == "${WANT}" ]]; then
  echo "[INFO] Already ${ACTION}; nothing to change."
else
  T0="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
  echo "[INFO] Patching ${CR}: engineRegistry.mode=${WANT}$([[ ${WANT} == oci ]] && echo " prefix=${PREFIX}")"
  oc patch sdiinstaller "${CR}" -n "${NS}" --type merge -p "${PATCH}" >/dev/null

  # The operator re-renders every chart; wait for the engine manager's properties.
  _deadline=$(( SECONDS + TIMEOUT_MIN * 60 ))
  while [[ "$(live_mode)" != "${WANT}" ]]; do
    if (( SECONDS > _deadline )); then
      echo "[ERROR] The operator did not apply mode ${WANT} within ${TIMEOUT_MIN} min. CR status:" >&2
      oc get sdiinstaller "${CR}" -n "${NS}" -o jsonpath='{.status.status} {.status.progress} {.status.progressMessage}{"\n"}' >&2
      exit 1
    fi
    printf '\r[INFO] Waiting for the operator to reconcile: %s %s (%ss)   ' \
      "$(oc get sdiinstaller "${CR}" -n "${NS}" -o jsonpath='{.status.progress}' 2>/dev/null)" \
      "$(oc get sdiinstaller "${CR}" -n "${NS}" -o jsonpath='{.status.progressMessage}' 2>/dev/null | cut -c1-60)" "${SECONDS}"
    sleep 10
  done
  printf '\n[INFO] Engine manager properties are now in %s mode.\n' "${WANT}"

  # The properties file is read at start-up: restart pods that predate the change.
  _old="$(oc get pods -n "${NS}" -l "app=${EM_DEPLOY}" -o jsonpath='{range .items[*]}{.status.startTime}{"\n"}{end}' 2>/dev/null \
          | awk -v t="${T0}" '$1 < t' | wc -l | tr -d ' ')"
  if [[ -z "$(oc get pods -n "${NS}" -l "app=${EM_DEPLOY}" -o name 2>/dev/null)" ]] || (( _old > 0 )); then
    echo "[INFO] Restarting ${EM_DEPLOY}."
    oc rollout restart "deploy/${EM_DEPLOY}" -n "${NS}" >/dev/null
  fi
  oc rollout status "deploy/${EM_DEPLOY}" -n "${NS}" --timeout=10m
  echo "[WARN] The operator is rolling all StreamSets pods: the UI can show load errors until it reports Completed." >&2
fi

if [[ "${WANT}" == oci ]]; then
  oc annotate sdiinstaller "${CR}" -n "${NS}" --overwrite \
    "${MARKER}=temporary workaround: $(basename "$0") on $(date -u +%Y-%m-%d), undo with off" >/dev/null
else
  oc annotate sdiinstaller "${CR}" -n "${NS}" "${MARKER}-" >/dev/null 2>&1 || true
fi

api_login
# Sync now instead of waiting for the scheduled run.
cpdapi POST "${EV}/sync"
[[ "${API_CODE}" == 2* ]] || echo "[WARN] Version sync request returned HTTP ${API_CODE}; waiting for the scheduled sync." >&2

_deadline=$(( SECONDS + 600 ))
while :; do
  js="$(versions jetstream)"; dc="$(versions data_collector)"
  if [[ "${WANT}" == oci ]]; then
    [[ "${js%% *}" == <-> && "${js%% *}" -gt 0 && "${dc%% *}" == <-> && "${dc%% *}" -gt 0 ]] && break
  else
    [[ "${dc}" == *"cp.icr.io/"* ]] && break
  fi
  (( SECONDS > _deadline )) && { echo; echo "[WARN] Versions not settled after 10 min; showing what is there." >&2; break; }
  printf '\r[INFO] Waiting for the engine versions to sync: Data Collector %s, Jetstream %s (%ss)   ' "${dc%% *}" "${js%% *}" "${SECONDS}"
  sleep 10
done
echo
echo "[INFO] Engine versions offered in the UI:"
show

if [[ "${WANT}" == oci ]]; then
  echo "[INFO] Jetstream is on. In the UI: New Environment -> Jetstream -> pick the version (1.7.0 is the newest)."
  echo "[INFO] Undo with: $(basename "$0") off"
else
  echo "[INFO] Jetstream is off: back to the stock cp.icr.io version list."
  if [[ "${js%% *}" == <-> && "${js%% *}" -gt 0 ]]; then
    echo "[WARN] The engine manager still caches ${js%% *} Jetstream version(s) from the public registry; existing Jetstream environments keep working, new ones should not be created." >&2
  fi
fi
