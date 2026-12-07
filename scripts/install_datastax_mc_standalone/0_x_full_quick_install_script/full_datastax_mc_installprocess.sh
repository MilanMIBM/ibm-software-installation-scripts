#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

SECONDS=0
trap '(( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
# --- Config target: only configs/datastax_mc_config/datastax_mc_vars.sh is in scope ---
export ENV_TARGET="${ENV_TARGET:-datastax_mc}"
# --- Universal env load: walk up to repo root (env_bootstrap.sh), source it once ---
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; source "${_b}/env_bootstrap.sh"; unset _b
source "${_CP4D_REPO_ROOT}/src/helpers/datastax_mc_helpers.sh"
ir_dispatch "$@"
mc_require_config

# This script lives in scripts/install_datastax_mc_standalone/0_x_full_quick_install_script/,
# so the numbered step folders are one level up.
SCRIPTS_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
CP4D_ROOT="${_CP4D_REPO_ROOT}/scripts/install_cloud_pak_for_data"

h_steps_parse --strict "$@"

# ---------------------------------------------------------------------------
# Step toggles - true runs a step, false skips it. Override at runtime, e.g.:
#   DO_CERT_MANAGER=false DO_PREFLIGHT=false ./full_datastax_mc_installprocess.sh
# Or pick steps by name: --from <step> resumes there, --skip <step>[,...] leaves
# steps out, --list-steps shows the plan.
# The config itself comes first, from
#   0_initial_setup/0.0_generate_datastax_mc_config.sh --empty | --from-cpd
# ---------------------------------------------------------------------------
DO_INSTALL_OC="${DO_INSTALL_OC:-false}"              # 0.0 oc for macOS (CP4D script, reused)
DO_FETCH_HELM="${DO_FETCH_HELM:-true}"               # 0.1 helm 3.14 - 3.18
DO_CERT_MANAGER="${DO_CERT_MANAGER:-true}"           # 1.0 cert-manager operator (+ owner refs)
DO_PREFLIGHT="${DO_PREFLIGHT:-true}"                 # 1.1 preflight (read-only)
DO_NAMESPACE="${DO_NAMESPACE:-true}"                 # 1.2 namespace + pull secrets
DO_LABEL_NODES="${DO_LABEL_NODES:-true}"             # 1.3 platform node labels
DO_SCC="${DO_SCC:-true}"                             # 1.4 SCC grants
DO_INSTALL="${DO_INSTALL:-true}"                     # 2.1 render values + helm upgrade --install
DO_ROUTE="${DO_ROUTE:-true}"                         # 2.2 UI Route (control plane only)
DO_WAIT="${DO_WAIT:-true}"                           # 2.3 wait for all pods
DO_DETAILS="${DO_DETAILS:-true}"                     # 2.4 instance details file
DO_PROJECTS="${DO_PROJECTS:-true}"                   # 3.1 project auto-prepare + base project
DO_NETWORKPOLICY="${DO_NETWORKPOLICY:-false}"        # 3.0 internode NetworkPolicy (needs projects)
# Optional add-ons, off unless datastax_mc_vars.sh (0.0 --with-hcd-cluster / --with-janusgraph) or the caller turns them on.
DO_HCD_CLUSTER="${DO_HCD_CLUSTER:-${INSTALL_HCD_CLUSTER:-false}}"     # 3.4 HCD cluster in the base project
DO_JANUSGRAPH="${DO_JANUSGRAPH:-${INSTALL_JANUSGRAPH:-false}}"        # scripts/install_janusgraph on that HCD

# 3.1 arguments from datastax_mc_vars.sh; projects are a control-plane concept.
PROJECT_ARGS=()
mc_is_true "${MC_PROJECT_AUTO_PREPARE}" && PROJECT_ARGS+=(--auto)
[[ -n "${MC_BASE_PROJECT}" && "${MC_PLANE}" == control ]] \
    && PROJECT_ARGS+=(--create "${MC_BASE_PROJECT}" --name "${MC_BASE_PROJECT_NAME}")

h_step oc            "${DO_INSTALL_OC}"    "0.0 install oc (macOS, CP4D script)" \
    "${CP4D_ROOT}/0_initial_setup/0.1_install_oc-MAC-ONLY.sh"
h_step helm          "${DO_FETCH_HELM}"    "0.1 helm for Mission Control" \
    "${SCRIPTS_ROOT}/0_initial_setup/0.1_fetch_helm.sh"

h_step cert-manager  "${DO_CERT_MANAGER}"  "1.0 cert-manager operator" \
    "${SCRIPTS_ROOT}/1_prepare_cluster/1.0_install_cert_manager.sh"
h_step preflight     "${DO_PREFLIGHT}"     "1.1 preflight" \
    "${SCRIPTS_ROOT}/1_prepare_cluster/1.1_cluster_preflight.sh"
h_step namespace     "${DO_NAMESPACE}"     "1.2 namespace and pull secrets" \
    "${SCRIPTS_ROOT}/1_prepare_cluster/1.2_create_namespace_and_pull_secret.sh"
h_step label-nodes   "${DO_LABEL_NODES}"   "1.3 platform node labels" \
    "${SCRIPTS_ROOT}/1_prepare_cluster/1.3_label_platform_nodes.sh"
h_step scc           "${DO_SCC}"           "1.4 SCC (${MC_SCC_MODE})" \
    "${SCRIPTS_ROOT}/1_prepare_cluster/1.4_configure_scc.sh"

h_step install       "${DO_INSTALL}"       "2.1 install Mission Control ${MC_VERSION} (${MC_PLANE} plane)" \
    "${SCRIPTS_ROOT}/2_install_mission_control/2.1_install_mission_control.sh"
h_step route         "${DO_ROUTE}"         "2.2 UI Route" \
    "${SCRIPTS_ROOT}/2_install_mission_control/2.2_create_ui_route.sh"
h_step wait          "${DO_WAIT}"          "2.3 wait for Mission Control" \
    "${SCRIPTS_ROOT}/2_install_mission_control/2.3_mission_control_status.sh" --wait
h_step details       "${DO_DETAILS}"       "2.4 instance details" \
    "${SCRIPTS_ROOT}/2_install_mission_control/2.4_get_instance_details.sh"

h_step projects      "${DO_PROJECTS}"      "3.1 projects (auto-prepare: ${MC_PROJECT_AUTO_PREPARE}, base project: ${MC_BASE_PROJECT:-none})" \
    "${SCRIPTS_ROOT}/3_post_install/3.1_prepare_mc_projects.sh" "${PROJECT_ARGS[@]}"
h_step networkpolicy "${DO_NETWORKPOLICY}" "3.0 internode NetworkPolicy" \
    "${SCRIPTS_ROOT}/3_post_install/3.0_apply_internode_networkpolicy.sh"

# JanusGraph add-on step. Config first (0.0 --from-mc) when janusgraph_vars.sh is missing,
# then its own full chain on the MC backend. Exit 3 there means "no HCD datacenter yet":
# the chain already printed what to do, so this is a skip, not a failure.
JG_ROOT="${_CP4D_REPO_ROOT}/scripts/install_janusgraph"
JG_VARS="${JANUSGRAPH_CONFIG_DIR:-${CONFIGS_ROOT:-${_CP4D_REPO_ROOT}/configs}/janusgraph_config}/janusgraph_vars.sh"
mc_janusgraph_step() {
    local rc=0
    if [[ ! -f "${JG_VARS}" ]]; then
        zsh "${JG_ROOT}/0_initial_setup/0.0_generate_janusgraph_config.sh" --from-mc \
            "${DATASTAX_MC_CONFIG_DIR}/datastax_mc_vars.sh" ${MCM_CLUSTER:+--target-cluster "${MCM_CLUSTER}"} || return $?
    fi
    env ENV_TARGET=janusgraph "${JG_ROOT}/0_x_full_quick_install_script/full_janusgraph_installprocess.sh" --backend mc || rc=$?
    if (( rc == 3 )); then
        echo "[INFO] JanusGraph skipped: no HCD datacenter yet (see the message above)."
        return 0
    fi
    return "${rc}"
}

h_step --warn hcd-cluster "${DO_HCD_CLUSTER}" "3.4 HCD cluster in project ${MC_BASE_PROJECT:-none}" \
    "${SCRIPTS_ROOT}/3_post_install/3.4_create_hcd_cluster.sh" --project "${MC_BASE_PROJECT:-}" --wait
h_step --warn janusgraph  "${DO_JANUSGRAPH}"  "JanusGraph on the HCD" \
    mc_janusgraph_step

h_steps_plan
h_steps_run
