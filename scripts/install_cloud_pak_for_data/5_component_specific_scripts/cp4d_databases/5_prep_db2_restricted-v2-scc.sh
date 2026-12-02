#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

SECONDS=0
trap '(( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
# (legacy hardcoded sourcing - replaced by universal crawl below)
# source "${SCRIPT_DIR}/../source_env_setup.sh"
# --- Universal env load: walk up to repo root (env_bootstrap.sh), source it once ---
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; source "${_b}/env_bootstrap.sh"; unset _b

# ---

for var in OC_LOGIN PREP_DB2; do
    if [[ -z "${(P)var:-}" ]]; then
        echo "Error: ${var} is not set. Set it in ./cpd_vars.sh before running this script."
        exit 1
    fi
done

eval "${OC_LOGIN}"

# Values from IBM's "Deploying Db2 with non-root access in a restricted-v2 SCC"
uidGidRange='1001000000/10000'
sccMcs='s0:c27,c512'
pvBinderRole='system:controller:persistent-volume-binder'
dbSA="system:serviceaccount:${PROJECT_CPD_INST_OPERANDS}:zen-databases-sa"

# Detect current state from the configmap's VALUE, not its existence: an empty
# db2u-product-cm can exist without this script ever having run (seen on
# itz-ds5ios), and treating that as "applied" sends the script down the reverse path.
limitedPrivs="$(oc get configmap db2u-product-cm -n ${PROJECT_CPD_INST_OPERATORS} \
    -o jsonpath='{.data.DB2U_RUN_WITH_LIMITED_PRIVS}' 2>/dev/null || true)"

# True when zen-databases-sa is a subject of any binding to the PV-binder cluster role
_sa_has_pv_binder() {
    oc get clusterrolebinding -o json | jq -e --arg role "${pvBinderRole}" \
        --arg ns "${PROJECT_CPD_INST_OPERANDS}" \
        '[.items[] | select(.roleRef.name == $role) | .subjects[]?
          | select(.kind == "ServiceAccount" and .namespace == $ns and .name == "zen-databases-sa")]
         | length > 0' >/dev/null
}

# The namespace UID/GID range and MCS label only change pods created AFTER the
# change. In a namespace that already runs pods, every recreated restricted-v2 pod
# would come back with a new UID, fsGroup and SELinux label that no longer own its
# existing PVC data (EDB Postgres refuses to start on a data dir owned by another
# UID). So the namespace annotations are only touched while the namespace has no pods.
nsPodCount="$(oc get pods -n ${PROJECT_CPD_INST_OPERANDS} --no-headers 2>/dev/null | wc -l | tr -d ' ')"
currentUidRange="$(oc get namespace ${PROJECT_CPD_INST_OPERANDS} \
    -o jsonpath='{.metadata.annotations.openshift\.io/sa\.scc\.uid-range}')"

if [[ "${limitedPrivs}" == "false" ]]; then
    echo "[INFO] restricted-v2 SCC config is currently APPLIED - reversing..."

    # Each step tolerates a partially applied / partially reversed state
    if _sa_has_pv_binder; then
        oc adm policy remove-cluster-role-from-user "${pvBinderRole}" "${dbSA}"
    else
        echo "[INFO] ${dbSA} has no ${pvBinderRole} binding - skipping"
    fi

    # Removing the annotations makes OpenShift allocate a NEW range, so only do it
    # when this script set them (IBM range) and nothing runs on the namespace yet
    if [[ "${currentUidRange}" != "${uidGidRange}" ]]; then
        echo "[INFO] ${PROJECT_CPD_INST_OPERANDS} UID range is ${currentUidRange} (not set by this script) - leaving namespace annotations as they are"
    elif (( nsPodCount > 0 )); then
        echo "[WARN] ${PROJECT_CPD_INST_OPERANDS} has ${nsPodCount} pods running in UID range ${currentUidRange} - leaving namespace annotations as they are"
    else
        oc annotate namespace ${PROJECT_CPD_INST_OPERANDS} --overwrite \
            openshift.io/sa.scc.supplemental-groups- \
            openshift.io/sa.scc.uid-range- \
            openshift.io/sa.scc.mcs-
    fi

    oc delete configmap db2u-product-cm -n ${PROJECT_CPD_INST_OPERATORS} --ignore-not-found

    echo "[INFO] restricted-v2 SCC config has been removed."
else
    echo "[INFO] restricted-v2 SCC config is NOT applied - applying..."

    oc adm policy add-cluster-role-to-user "${pvBinderRole}" "${dbSA}"

    if [[ "${currentUidRange}" == "${uidGidRange}" ]]; then
        echo "[INFO] ${PROJECT_CPD_INST_OPERANDS} already uses UID range ${uidGidRange}"
    elif (( nsPodCount > 0 )); then
        echo "[WARN] ${PROJECT_CPD_INST_OPERANDS} has ${nsPodCount} pods running in UID range ${currentUidRange}."
        echo "[WARN] Keeping that range: moving it to ${uidGidRange} would make recreated pods run as a UID"
        echo "[WARN] that does not own their existing PVC data. Namespace annotations left unchanged."
    else
        oc annotate namespace ${PROJECT_CPD_INST_OPERANDS} --overwrite \
            openshift.io/sa.scc.supplemental-groups=${uidGidRange} \
            openshift.io/sa.scc.uid-range=${uidGidRange} \
            openshift.io/sa.scc.mcs=${sccMcs}
    fi

    oc apply -f - <<EOF
apiVersion: v1
data:
  DB2U_RUN_WITH_LIMITED_PRIVS: "false"
kind: ConfigMap
metadata:
  name: db2u-product-cm
  namespace: ${PROJECT_CPD_INST_OPERATORS}
EOF

    echo "[INFO] restricted-v2 SCC config has been applied."
fi