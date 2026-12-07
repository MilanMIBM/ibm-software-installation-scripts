#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

SECONDS=0
trap '(( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
# (legacy hardcoded sourcing - replaced by universal crawl below)
# source "${SCRIPT_DIR}/../../source_env_setup.sh"
# --- Universal env load: walk up to repo root (env_bootstrap.sh), source it once ---
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; source "${_b}/env_bootstrap.sh"; unset _b
source "${_CP4D_REPO_ROOT}/scripts/operator_install_helpers.sh"
source "${_CP4D_REPO_ROOT}/src/helpers/version_resolver.sh"
source "${_CP4D_REPO_ROOT}/src/helpers/prereq_operator_versions.sh"
pov_script_args "Installs Red Hat OpenShift AI (and, for RHOAI 2.x, Service Mesh). SKIP_RHOAI_INSTALL and
RHOAI_CREATE_DSC steer it (see the comments in this script)." rhoai service-mesh -- "$@"

# --- Switches ------------------------------------------------------------------
# SKIP_RHOAI_INSTALL controls the whole script (RHOAI operator + Service Mesh):
#   auto (default from 2.2_install_prerequisite_operators.sh) - install only when
#        CPD_COMPONENTS has a service that needs RHOAI with its install options
#        (or IBM's defaults for them)
#   true / false - always skip / always install
#   Run directly, this script installs it whatever CPD_COMPONENTS holds (with a banner).
# RHOAI_CREATE_DSC controls the DataScienceCluster once the operator is installed:
#   auto  (default) - create it only when CPD_COMPONENTS needs RHOAI (so it only
#                     matters when the operator is installed regardless)
#   true / false    - always / never create it
# The rules for both live in src/helpers/cp4d_prereq_requirements.py.
RHOAI_CREATE_DSC="${RHOAI_CREATE_DSC:-auto}"

cp4d_prereq_gate rhoai SKIP_RHOAI_INSTALL "Red Hat OpenShift AI (+ Service Mesh)" || exit 0

case "${RHOAI_CREATE_DSC}" in
  true|false)
    CREATE_DSC="${RHOAI_CREATE_DSC}"
    echo "[INFO] RHOAI_CREATE_DSC=${RHOAI_CREATE_DSC} - DataScienceCluster creation set explicitly."
    ;;
  auto)
    # The install gate has already assessed CPD_COMPONENTS unless it was forced.
    [[ -n "${CP4D_PREREQ_NEEDED:-}" ]] || cp4d_prereq_assess rhoai
    CREATE_DSC="${CP4D_PREREQ_NEEDED}"
    if [[ "${CREATE_DSC}" == "false" ]]; then
      echo "[INFO] No component in CPD_COMPONENTS needs Red Hat OpenShift AI with these options -"
      echo "[INFO] installing the operator without a DataScienceCluster."
    fi
    ;;
  *)
    echo "[ERROR] RHOAI_CREATE_DSC must be auto, true or false (got '${RHOAI_CREATE_DSC}')." >&2
    exit 1
    ;;
esac

eval "${OC_LOGIN}"

NAMESPACE="redhat-ods-operator"
# Service Mesh version to install: 2 or 3. Defaults to 3 for CP4D 5.4.0+ and 2 for
# earlier releases; export SERVICE_MESH_VERSION to override.
SERVICE_MESH_VERSION="${SERVICE_MESH_VERSION:-$(cp4d_default_service_mesh_version)}"
TIMEOUT=300

# RHOAI channel and version for this Software Hub release. RHOAI_OPERATOR_CHANNEL /
# RHOAI_OPERATOR_VERSION (cpd_vars.sh, or --rhoai-operator-channel / -version) win.
# Otherwise the pins in version_catalog.json (5.4.0: stable-3.5, version 3.5.4;
# 5.3.x: stable-2.25), the channel used only when the cluster's catalog offers it,
# else the old map / the catalog's default channel (legacy_rhoai_channel in
# src/helpers/legacy_version_resolution.sh) - and a default version pin that
# channel lacks is dropped. A version pin installs exactly that CSV (startingCSV,
# Manual approval); see src/helpers/prereq_operator_versions.sh.
pov_resolve rhoai rhods-operator "$(vr_rhoai_version "${VERSION}")" -- vr_rhoai_channel "${VERSION}" || exit 1
CHANNEL_VERSION="${POV_CHANNEL}"
RHOAI_PIN_CSV="${POV_CSV}"
RHOAI_TARGET_VERSION="${POV_TARGET_VERSION}"

echo "[INFO] CP4D VERSION=${VERSION} -> RHOAI channel=${CHANNEL_VERSION}${RHOAI_PIN_CSV:+, pinned to ${RHOAI_PIN_CSV}}"

# --- Upgrade of an older install (RHOAI_OPERATOR_UPGRADE / PREREQ_OPERATORS_UPGRADE) ---
# Off by default: an older RHOAI is then left as it is. true / force upgrade it
# through OLM to the target (the pin, else the channel's newest CSV). Within a major
# version that is pov_upgrade on the target channel. 2.x -> 3.x is Red Hat's
# one-way migration (cpd/rhoai_major_upgrade in version_catalog.json):
#   preflight  OpenShift >= min_ocp_version, cert-manager operator, the catalog offers
#              support-required-upgrade-<3.x minor>; and no workload the migration
#              breaks - ModelMesh InferenceServices, multi-model ServingRuntimes,
#              Knative Services while KServe serving is Managed (removing it deletes
#              the KnativeServing RHOAI owns). force goes ahead past those, with warnings.
#   1. below min_from_version: upgrade within from_channel first
#   2. DSCI serviceMesh, DSC kueue / kserve serving / modelmeshserving / codeflare -> Removed
#   3. upgrade on support-required-upgrade-<3.x minor> (one hop from 2.25.12+)
#   4. Subscription back to the target channel; the v2 DSCI / DSC below are applied.
# Upgrade gates that stop the DataScienceCluster afterwards are listed when it
# does not get Ready (configmap odh-upgrade-acks).
RHOAI_UPGRADED=false
rhoai_upgrade() {
  local from="${POV_INSTALLED_VERSION}" to="${RHOAI_TARGET_VERSION}" mode="${POV_UPGRADE_MODE}"
  local target="${RHOAI_PIN_CSV:+${to}}" approval_before
  approval_before="$(oc get subscriptions.operators.coreos.com -n "${NAMESPACE}" -o json 2>/dev/null \
    | jq -r 'first(.items[]? | select(.spec.name == "rhods-operator") | .spec.installPlanApproval) // empty' 2>/dev/null || true)"

  if (( ${from%%.*} >= ${to%%.*} )); then
    pov_upgrade "${NAMESPACE}" rhods-operator "${CHANNEL_VERSION}" "${target}" "${RHOAI_PIN_CSV:+true}" || return 1
    return 0
  fi

  # --- 2.x -> 3.x ---
  local from_ch min_from prefix min_ocp up_ch ocp dsc dsci serving found
  from_ch="$(vr_catalog cpd/rhoai_major_upgrade/from_channel)" || return 1
  min_from="$(vr_catalog cpd/rhoai_major_upgrade/min_from_version)" || return 1
  prefix="$(vr_catalog cpd/rhoai_major_upgrade/channel_prefix)" || return 1
  min_ocp="$(vr_catalog cpd/rhoai_major_upgrade/min_ocp_version)" || return 1
  up_ch="${prefix}${to%.*}"
  echo "[INFO] RHOAI ${from} -> ${to} is a major upgrade (one-way): checking the prerequisites..."

  if ! oc get packagemanifest rhods-operator -n openshift-marketplace -o json 2>/dev/null \
      | jq -e --arg c "${up_ch}" 'any(.status.channels[]?; .name == $c)' >/dev/null 2>&1; then
    echo "[ERROR] The catalog has no channel ${up_ch}: no supported upgrade path from RHOAI ${from} to ${to}." >&2
    return 1
  fi
  ocp="$(oc get clusterversion version -o jsonpath='{.status.desired.version}' 2>/dev/null || true)"
  if [[ -z "${ocp}" ]] || ! is-at-least "${min_ocp}" "${ocp}"; then
    echo "[ERROR] RHOAI ${to} needs OpenShift ${min_ocp} or later (this cluster: ${ocp:-unknown})." >&2
    return 1
  fi
  if ! oc get clusterserviceversions.operators.coreos.com -A --no-headers 2>/dev/null \
      | awk '$2 ~ /^cert-manager-operator/ && $NF == "Succeeded" {f = 1} END {exit !f}'; then
    echo "[ERROR] RHOAI ${to} needs the cert-manager Operator for Red Hat OpenShift (step 1.0) - not found Succeeded." >&2
    return 1
  fi

  dsc="$(oc get datascienceclusters.datasciencecluster.opendatahub.io -o name 2>/dev/null | head -1 || true)"
  dsci="$(oc get dscinitializations.dscinitialization.opendatahub.io -o name 2>/dev/null | head -1 || true)"
  serving=""
  [[ -n "${dsc}" ]] && serving="$(oc get "${dsc}" -o jsonpath='{.spec.components.kserve.serving.managementState}' 2>/dev/null || true)"
  found="$({
    oc get inferenceservices.serving.kserve.io -A -o json 2>/dev/null | jq -r '.items[]?
      | select((.metadata.annotations // {})["serving.kserve.io/deploymentMode"] == "ModelMesh")
      | "InferenceService \(.metadata.namespace)/\(.metadata.name) (ModelMesh - gone in 3.x)"' 2>/dev/null
    oc get servingruntimes.serving.kserve.io -A -o json 2>/dev/null | jq -r '.items[]?
      | select(.spec.multiModel == true)
      | "ServingRuntime \(.metadata.namespace)/\(.metadata.name) (multi-model - gone in 3.x)"' 2>/dev/null
    if [[ "${serving}" == "Managed" ]]; then
      oc get services.serving.knative.dev -A --no-headers 2>/dev/null \
        | awk '{print "Knative Service " $1 "/" $2 " (KServe serving goes to Removed, which deletes the KnativeServing RHOAI owns)"}'
    fi
  } || true)"
  if [[ -n "${found}" ]]; then
    if [[ "${mode}" == "force" ]]; then
      print -r -- "${found}" | sed 's/^/[WARN] Broken by the upgrade: /' >&2
      echo "[WARN] RHOAI_OPERATOR_UPGRADE=force - going ahead anyway." >&2
    else
      print -r -- "${found}" | sed 's/^/[ERROR] Blocks the upgrade: /' >&2
      echo "[ERROR] Move or delete these first (recreate a KnativeServing afterwards if other apps need it)," >&2
      echo "[ERROR] or set RHOAI_OPERATOR_UPGRADE=force (--rhoai-operator-upgrade=force) to go ahead anyway." >&2
      return 1
    fi
  fi

  # 1. Up to the release the major upgrade starts from.
  if _pov_ver_lt "${from}" "${min_from}"; then
    echo "[INFO] RHOAI ${from} is below ${min_from}: upgrading on ${from_ch} first."
    pov_upgrade "${NAMESPACE}" rhods-operator "${from_ch}" "" true || return 1
    from="$(oc get clusterserviceversions.operators.coreos.com -n "${NAMESPACE}" \
      "$(pov_installed_csv "${NAMESPACE}" "rhods-operator")" -o jsonpath='{.spec.version}' 2>/dev/null || true)"
    if [[ -z "${from}" ]] || _pov_ver_lt "${from}" "${min_from}"; then
      echo "[ERROR] RHOAI is at ${from:-unknown} after upgrading on ${from_ch}; ${up_ch} needs ${min_from} or later." >&2
      return 1
    fi
  fi

  # 2. What 3.x no longer has, or needs off before it starts.
  if [[ -n "${dsci}" ]]; then
    echo "[INFO] ${dsci}: serviceMesh -> Removed"
    oc patch "${dsci}" --type merge -p '{"spec":{"serviceMesh":{"managementState":"Removed"}}}' >/dev/null || return 1
  fi
  if [[ -n "${dsc}" ]]; then
    echo "[INFO] ${dsc}: kueue, kserve serving, modelmeshserving, codeflare -> Removed"
    oc patch "${dsc}" --type merge -p '{"spec":{"components":{"kueue":{"managementState":"Removed"},"kserve":{"serving":{"managementState":"Removed"}},"modelmeshserving":{"managementState":"Removed"},"codeflare":{"managementState":"Removed"}}}}' >/dev/null || return 1
  fi

  # 3. The major hop.
  pov_upgrade "${NAMESPACE}" rhods-operator "${up_ch}" "${target}" true || return 1

  # 4. Back to the channel this script installs from (the CSV is an entry of it).
  cp4d_reconcile_subscription_channel "${NAMESPACE}" "rhods-operator" "${CHANNEL_VERSION}" >/dev/null \
    || echo "[WARN] RHOAI stays on ${up_ch}: its CSV is not in ${CHANNEL_VERSION}." >&2
  if [[ -z "${RHOAI_PIN_CSV}" && "${approval_before:-Automatic}" == "Automatic" ]]; then
    oc patch subscriptions.operators.coreos.com rhods-operator -n "${NAMESPACE}" --type merge \
      -p '{"spec":{"installPlanApproval":"Automatic"}}' >/dev/null 2>&1 || true
  fi
  echo "[INFO] RHOAI operator upgraded to ${to}; the 3.x DSCInitialization / DataScienceCluster follow."
}
if pov_upgrade_check rhoai "${NAMESPACE}" "rhods-operator" "Red Hat OpenShift AI"; then
  rhoai_upgrade || { echo "[ERROR] RHOAI upgrade failed; the operator keeps running its current CSV." >&2; exit 1; }
  RHOAI_UPGRADED=true
fi

# --- Existing-install handling -------------------------------------------------
# Three outcomes are possible when RHOAI is already present:
#   1. already on the target channel and healthy  -> nothing to do, skip
#   2. on a different channel                     -> patch the Subscription channel
#                                                    and let OLM roll the upgrade
#   3. present but unhealthy / mid-install        -> fall through and reconcile
# Scope the CSV lookup to rhods-operator: other operators (DevWorkspace, External
# Secrets, Pipelines, Web Terminal) also live in this namespace and report
# Succeeded, so an unscoped grep reports healthy even when RHOAI has failed.
RHOAI_CSV_PHASE="$(cp4d_csv_phase "${NAMESPACE}" "rhods-operator")"

if [[ "${RHOAI_CSV_PHASE}" == "Succeeded" ]]; then
  DSCI_PHASE=$(oc get dscinitialization default-dsci -o jsonpath='{.status.phase}' 2>/dev/null || true)
  # DataScienceCluster reports readiness through its Ready condition, not .status.phase.
  DSC_READY=$(oc get datasciencecluster default-dsc \
    -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}' 2>/dev/null || true)
  # Without a DataScienceCluster to create, a Ready DSCInitialization is the finished state.
  if [[ "${CREATE_DSC}" == "true" ]]; then
    HEALTHY_DESC="DataScienceCluster is Ready"
  else
    HEALTHY_DESC="DSCInitialization is Ready (no DataScienceCluster needed)"
    DSC_READY="True"
  fi

  # Just upgraded: go on, so the DSCInitialization / DataScienceCluster get this script's spec.
  if [[ "${DSCI_PHASE}" == "Ready" && "${DSC_READY}" == "True" && -n "${RHOAI_PIN_CSV}" && "${RHOAI_UPGRADED}" != "true" ]]; then
    # A version pin: the installed CSV either is the pin, or is left as it is.
    if pov_pin_conflict "${NAMESPACE}" "rhods-operator" "Red Hat OpenShift AI"; then
      exit 0
    fi
    echo "[INFO] RHOAI already installed at ${RHOAI_PIN_CSV} and ${HEALTHY_DESC}, skipping."
    exit 0
  fi
  if [[ "${DSCI_PHASE}" == "Ready" && "${DSC_READY}" == "True" && "${RHOAI_UPGRADED}" != "true" ]]; then
    # A different channel family (stable -> fast) or major version is not an
    # in-place upgrade OLM can roll, so the helper fails. RHOAI is healthy, so
    # leave it on its channel and let the rest of the install carry on.
    CHANNEL_STATE="$(cp4d_reconcile_subscription_channel \
      "${NAMESPACE}" "rhods-operator" "${CHANNEL_VERSION}")" || {
      CURRENT_CHANNEL=$(oc get subscriptions.operators.coreos.com rhods-operator -n "${NAMESPACE}" \
        -o jsonpath='{.spec.channel}' 2>/dev/null || true)
      echo "[WARN] RHOAI is healthy but on channel ${CURRENT_CHANNEL:-unknown}, which CP4D ${VERSION} cannot move to ${CHANNEL_VERSION} in place." >&2
      echo "[WARN] Leaving it as-is and continuing; migrate it manually if CP4D needs ${CHANNEL_VERSION}." >&2
      exit 0
    }
    case "${CHANNEL_STATE}" in
      match)
        echo "[INFO] RHOAI already installed on channel ${CHANNEL_VERSION} and ${HEALTHY_DESC}, skipping."
        exit 0
        ;;
      patched)
        echo "[INFO] RHOAI Subscription channel patched to ${CHANNEL_VERSION}; OLM will roll the upgrade."
        cp4d_wait_for_csv "${NAMESPACE}" "rhods-operator" "${TIMEOUT}"
        echo "[INFO] RHOAI upgraded to channel ${CHANNEL_VERSION} successfully."
        exit 0
        ;;
      absent)
        echo "[INFO] RHOAI CSV is Succeeded but has no Subscription; reconciling."
        ;;
    esac
  fi
fi

# Create the namespace
oc new-project "${NAMESPACE}" 2>/dev/null || echo "[INFO] Project ${NAMESPACE} already exists, continuing."

# Create the OperatorGroup only if the namespace has none. OLM fails any CSV in a
# namespace holding more than one OperatorGroup (TooManyOperatorGroups), and an
# existing group may carry a different name (the namespace-default "redhat-ods-operator"),
# so a blind `oc apply` of a named group would add a second one rather than update it.
cp4d_ensure_operatorgroup "${NAMESPACE}" "rhods-operator"

# Create the Subscription - unless a version is pinned and RHOAI is already
# installed at another CSV (an unhealthy install mid-way): re-pointing it could
# strand OLM (e.g. a 2.25 CSV on a 3.x channel has no upgrade path), so it is left
# as it is and the DSCInitialization / DataScienceCluster are reconciled on it.
if pov_pin_conflict "${NAMESPACE}" "rhods-operator" "Red Hat OpenShift AI"; then
  RHOAI_TARGET_VERSION="$(oc get clusterserviceversions.operators.coreos.com -n "${NAMESPACE}" \
    "$(pov_installed_csv "${NAMESPACE}" "rhods-operator")" -o jsonpath='{.spec.version}' 2>/dev/null || true)"
else
  oc apply -f - <<EOF
apiVersion: operators.coreos.com/v1alpha1
kind: Subscription
metadata:
  name: rhods-operator
  namespace: ${NAMESPACE}
spec:
  name: rhods-operator
  channel: "${CHANNEL_VERSION}"
$(pov_subscription_lines)
  source: redhat-operators
  sourceNamespace: openshift-marketplace
  config:
    env:
      - name: "DISABLE_DSC_CONFIG"
        value: "true"
EOF
  if [[ -n "${RHOAI_PIN_CSV}" ]]; then
    pov_approve_installplan "${NAMESPACE}" "${RHOAI_PIN_CSV}" "${TIMEOUT}"
  fi
fi

# RHOAI major version being installed: the pin / the channel's newest CSV, else
# the channel name (stable-3.5 -> 3). 3.x needs no Service Mesh from here and
# takes the v2 DSCInitialization / DataScienceCluster below.
if [[ -z "${RHOAI_TARGET_VERSION}" && "${CHANNEL_VERSION}" =~ '-v?([0-9]+)(\.|$)' ]]; then
  RHOAI_TARGET_VERSION="${match[1]}"
fi
RHOAI_MAJOR="${${RHOAI_TARGET_VERSION#v}%%.*}"
[[ "${RHOAI_MAJOR}" == <-> ]] || RHOAI_MAJOR=2


# --- Service Mesh Install (RHOAI 2.x only) ---
# RHOAI 3.x drops the DSCI serviceMesh setting; its Gateway API ingress makes the
# OpenShift ingress operator install servicemeshoperator3 itself (a Subscription
# of the same name, Manual approval), so installing it here would collide.
# 2.2.3.x_install_servicemesh_only.sh still installs it on its own if needed.
if (( RHOAI_MAJOR >= 3 )); then
  echo "[INFO] RHOAI ${RHOAI_TARGET_VERSION} (3.x) needs no Service Mesh from this script - skipping it."
else
  # Installs cluster-wide into openshift-operators; the global OperatorGroup already exists.
  if [[ "${SERVICE_MESH_VERSION}" == "3" ]]; then
    SM_OPERATOR="servicemeshoperator3"
  elif [[ "${SERVICE_MESH_VERSION}" == "2" ]]; then
    SM_OPERATOR="servicemeshoperator"
  else
    echo "[ERROR] Unsupported SERVICE_MESH_VERSION=${SERVICE_MESH_VERSION}. Must be 2 or 3." >&2
    exit 1
  fi
  # SERVICE_MESH_OPERATOR_CHANNEL / _VERSION win; else the catalog's default channel.
  pov_resolve service-mesh "${SM_OPERATOR}" "" -- vr_operator_channel "${SM_OPERATOR}" || exit 1
  SM_CHANNEL="${POV_CHANNEL}"
  echo "[INFO] Installing Red Hat OpenShift Service Mesh ${SERVICE_MESH_VERSION}..."

  # Match the CSV by its real name prefix. The CSV is named servicemeshoperator.v2.x
  # / servicemeshoperator3.v3.x, and "servicemeshoperator" is a strict prefix of
  # "servicemeshoperator3", so a bare prefix test for v2 also matches an installed
  # v3 and would skip the v2 install. Anchor on the version separator to keep the
  # two apart.
  SM_CSV_PHASE="$(cp4d_csv_phase openshift-operators "${SM_OPERATOR}\\.")"

  if [[ "${SM_CSV_PHASE}" == "Succeeded" ]]; then
    if pov_upgrade_check service-mesh openshift-operators "${SM_OPERATOR}\\." "Service Mesh ${SERVICE_MESH_VERSION}"; then
      pov_upgrade openshift-operators "${SM_OPERATOR}" "${SM_CHANNEL}" "${POV_VERSION}" "${POV_CSV:+true}" || exit 1
    else
      pov_pin_conflict openshift-operators "${SM_OPERATOR}\\." "Service Mesh ${SERVICE_MESH_VERSION}" || true
      echo "[INFO] Service Mesh ${SERVICE_MESH_VERSION} operator already installed, skipping."
    fi
  elif pov_pin_conflict openshift-operators "${SM_OPERATOR}\\." "Service Mesh ${SERVICE_MESH_VERSION}"; then
    :
  else
    oc apply -f - <<EOF
apiVersion: operators.coreos.com/v1alpha1
kind: Subscription
metadata:
  name: ${SM_OPERATOR}
  namespace: openshift-operators
spec:
  channel: ${SM_CHANNEL}
$(pov_subscription_lines)
  name: ${SM_OPERATOR}
  source: redhat-operators
  sourceNamespace: openshift-marketplace
EOF
    if [[ -n "${POV_CSV}" ]]; then
      pov_approve_installplan openshift-operators "${POV_CSV}" "${TIMEOUT}"
    fi

    echo "Waiting for Service Mesh ${SERVICE_MESH_VERSION} CSV to reach Succeeded (timeout: ${TIMEOUT}s)..."
    cp4d_wait_for_csv openshift-operators "${SM_OPERATOR}\\." "${TIMEOUT}"
    echo "[INFO] Service Mesh ${SERVICE_MESH_VERSION} operator installed successfully."
  fi
fi

#---

# Wait for the operator pod to be running
echo "Waiting for rhods-operator pod to become ready (timeout: ${TIMEOUT}s)..."
ELAPSED=0
until oc get pod -n "${NAMESPACE}" -l name=rhods-operator --no-headers 2>/dev/null | grep -q .; do
  sleep 10
  ELAPSED=$(( ELAPSED + 10 ))
  CSV_STATE=$(oc get csv -n "${NAMESPACE}" --no-headers 2>/dev/null | awk '{print $1, $NF}' | head -1)
  echo "  [${ELAPSED}s] pod not yet created - CSV: ${CSV_STATE:-pending}"
  if (( ELAPSED >= TIMEOUT )); then
    echo "[ERROR] rhods-operator pod never appeared in ${NAMESPACE} after ${TIMEOUT}s." >&2
    exit 1
  fi
done
REMAINING=$(( TIMEOUT - ELAPSED ))
echo "  Pod found after ${ELAPSED}s, waiting for Ready (up to ${REMAINING}s remaining)..."
oc wait pod \
  --namespace "${NAMESPACE}" \
  --for=condition=Ready \
  --selector=name=rhods-operator \
  --timeout="${REMAINING}s"

echo "rhods-operator pod is Running."
oc get pods -n "${NAMESPACE}"

# The version the operator actually runs decides the API shape below.
RHOAI_RUNNING_VERSION="$(oc get clusterserviceversions.operators.coreos.com -n "${NAMESPACE}" -o json 2>/dev/null \
  | jq -r 'first(.items[] | select(.metadata.name | startswith("rhods-operator.")) | select(.status.phase == "Succeeded") | .spec.version) // empty' 2>/dev/null || true)"
if [[ -n "${RHOAI_RUNNING_VERSION}" ]]; then
  RHOAI_MAJOR="${${RHOAI_RUNNING_VERSION#v}%%.*}"
  echo "[INFO] RHOAI operator ${RHOAI_RUNNING_VERSION} is running."
fi

# Create DSCInitialization. RHOAI 3.x: v2 API, no serviceMesh (Service Mesh is gone
# from the DSCI; KServe runs RawDeployment / "Standard" without Istio).
echo "Creating DSCInitialization..."
if (( RHOAI_MAJOR >= 3 )); then
  oc apply -f - <<EOF
apiVersion: dscinitialization.opendatahub.io/v2
kind: DSCInitialization
metadata:
  name: default-dsci
spec:
  applicationsNamespace: redhat-ods-applications
  monitoring:
    managementState: Managed
    namespace: redhat-ods-monitoring
  trustedCABundle:
    managementState: Managed
    customCABundle: ""
EOF
else
  oc apply -f - <<EOF
apiVersion: dscinitialization.opendatahub.io/v1
kind: DSCInitialization
metadata:
  name: default-dsci
spec:
  applicationsNamespace: redhat-ods-applications
  monitoring:
    managementState: Managed
    namespace: redhat-ods-monitoring
  serviceMesh:
    managementState: Managed
  trustedCABundle:
    managementState: Managed
    customCABundle: ""
EOF
fi

# Wait for DSCInitialization to be Ready
echo "Waiting for DSCInitialization to reach Ready phase..."
for i in $(seq 1 30); do
  PHASE=$(oc get dscinitialization default-dsci -o jsonpath='{.status.phase}' 2>/dev/null || true)
  [[ "${PHASE}" == "Ready" ]] && break
  echo "  phase=${PHASE:-unknown}, retrying in 10s..."
  sleep 10
done

if [[ "${PHASE:-}" != "Ready" ]]; then
  echo "[ERROR] DSCInitialization did not reach Ready phase." >&2
  oc get dscinitialization
  exit 1
fi
echo "DSCInitialization is Ready."

if [[ "${CREATE_DSC}" != "true" ]]; then
  # An existing DataScienceCluster may carry user workloads, so it is never removed here.
  if oc get datasciencecluster default-dsc &>/dev/null; then
    echo "[INFO] DataScienceCluster default-dsc already exists - leaving it in place."
  fi
  echo "[INFO] Skipping the DataScienceCluster. To create it later: RHOAI_CREATE_DSC=true $0"
  echo "Red Hat OpenShift AI Operator installation complete."
  exit 0
fi

# Create DataScienceCluster. RHOAI 3.x (v2 API): datasciencepipelines is now
# aipipelines; CodeFlare, ModelMesh and KServe serverless (Knative) are gone, and
# KServe always runs RawDeployment - the service type is rawDeploymentServiceConfig
# (Headless, as 2.x created it; IBM's IFM reaches <name>-predictor either way).
echo "Creating DataScienceCluster..."
if (( RHOAI_MAJOR >= 3 )); then
  oc apply -f - <<EOF
apiVersion: datasciencecluster.opendatahub.io/v2
kind: DataScienceCluster
metadata:
  name: default-dsc
spec:
  components:
    aipipelines:
      managementState: Managed
    dashboard:
      managementState: Managed
    kserve:
      managementState: Managed
      rawDeploymentServiceConfig: Headless
    kueue:
      managementState: Removed
    ray:
      managementState: Removed
    trainingoperator:
      managementState: Managed
    trustyai:
      managementState: Removed
    workbenches:
      managementState: Managed
EOF
else
oc apply -f - <<EOF
apiVersion: datasciencecluster.opendatahub.io/v1
kind: DataScienceCluster
metadata:
  name: default-dsc
spec:
  components:
    codeflare:
      managementState: Removed
    dashboard:
      managementState: Managed
    datasciencepipelines:
      managementState: Managed
    kserve:
      managementState: Managed
      defaultDeploymentMode: RawDeployment
      serving:
        managementState: Removed
        name: knative-serving
    kueue:
      managementState: Removed
    modelmeshserving:
      managementState: Removed
    ray:
      managementState: Removed
    trainingoperator:
      managementState: Managed
    trustyai:
      managementState: Removed
    workbenches:
      managementState: Managed
EOF
fi

# Wait for DataScienceCluster to be Ready
echo "Waiting for DataScienceCluster default-dsc to reach Ready phase..."
for i in $(seq 1 36); do
  DSC_PHASE=$(oc get datasciencecluster default-dsc -o jsonpath='{.status.phase}' 2>/dev/null || true)
  [[ "${DSC_PHASE}" == "Ready" ]] && break
  echo "  phase=${DSC_PHASE:-unknown}, retrying in 10s..."
  sleep 10
done

if [[ "${DSC_PHASE:-}" != "Ready" ]]; then
  echo "[ERROR] DataScienceCluster did not reach Ready phase." >&2
  oc get datasciencecluster default-dsc
  # RHOAI 3.x holds the DSC (reason AdminAckRequired) until every upgrade gate is acknowledged.
  GATES="$(oc get configmap odh-upgrade-acks -n "${NAMESPACE}" -o json 2>/dev/null \
    | jq -r '(.data // {}) | to_entries[] | select(.value != "true") | "  \(.key): \(.value)"' 2>/dev/null || true)"
  if [[ -n "${GATES}" ]]; then
    echo "[ERROR] Upgrade gates not acknowledged (configmap ${NAMESPACE}/odh-upgrade-acks):" >&2
    print -r -- "${GATES}" >&2
    echo "[ERROR] Remove what each names (or set its key to \"true\" to accept it), then let the DSC re-check:" >&2
    echo "[ERROR]   oc annotate datasciencecluster default-dsc reconcile.trigger/at=\$(date +%s) --overwrite" >&2
  fi
  exit 1
fi
echo "DataScienceCluster is Ready."

# Verify expected pods in redhat-ods-applications are Running
echo "Verifying pods in redhat-ods-applications..."
KSERVE_STATE=$(oc get datasciencecluster default-dsc \
  -o jsonpath='{.spec.components.kserve.managementState}' 2>/dev/null || true)

SELECTORS=("control-plane=kubeflow-training-operator" "app=odh-model-controller")
[[ "${KSERVE_STATE}" != "Removed" ]] && SELECTORS+=("control-plane=kserve-controller-manager")

for selector in "${SELECTORS[@]}"; do
  ELAPSED=0
  until oc get pod -n redhat-ods-applications -l "${selector}" --no-headers 2>/dev/null | grep -q .; do
    sleep 10
    ELAPSED=$(( ELAPSED + 10 ))
    echo "  [${ELAPSED}s] waiting for pod with selector ${selector}..."
    if (( ELAPSED >= TIMEOUT )); then
      echo "[ERROR] Pod with selector ${selector} never appeared after ${TIMEOUT}s." >&2
      exit 1
    fi
  done
  REMAINING=$(( TIMEOUT - ELAPSED ))
  oc wait pod \
    --namespace redhat-ods-applications \
    --for=condition=Ready \
    --selector="${selector}" \
    --timeout="${REMAINING}s"
done
oc get pods -n redhat-ods-applications

# Patch inferenceservice-config: disable managed mode and set domainTemplate to example.com
echo "Patching inferenceservice-config ConfigMap..."
oc annotate configmap inferenceservice-config \
  -n redhat-ods-applications \
  opendatahub.io/managed=false \
  --overwrite

# Patch the domainTemplate value in the ConfigMap data
CURRENT_DATA=$(oc get configmap inferenceservice-config \
  -n redhat-ods-applications \
  -o jsonpath='{.data.ingress}')

PATCHED_DATA=$(echo "${CURRENT_DATA}" | \
  sed 's|"domainTemplate": "[^"]*"|"domainTemplate": "example.com"|')

oc patch configmap inferenceservice-config \
  -n redhat-ods-applications \
  --type merge \
  --patch "{\"data\":{\"ingress\":$(echo "${PATCHED_DATA}" | jq -Rs .)}}"

echo "inferenceservice-config patched."
echo "Red Hat OpenShift AI Operator installation complete."
