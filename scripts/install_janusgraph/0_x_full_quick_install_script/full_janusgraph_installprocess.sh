#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi

set -euo pipefail

SECONDS=0
trap '(( SECONDS >= 60 )) && echo "[TIMER] $(basename $0) completed in $((SECONDS/60))m $((SECONDS%60))s" || echo "[TIMER] $(basename $0) completed in ${SECONDS}s"' EXIT

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
# --- Config target: only configs/janusgraph_config/janusgraph_vars.sh is in scope ---
export ENV_TARGET="${ENV_TARGET:-janusgraph}"
# --- Universal env load: walk up to repo root (env_bootstrap.sh), source it once ---
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; source "${_b}/env_bootstrap.sh"; unset _b
source "${_CP4D_REPO_ROOT}/src/helpers/janusgraph_helpers.sh"
jg_require_config
# JanusGraph has no in-cluster runner module: it always runs from this machine, whatever INSTALL_RUN_MODE says.
ir_run_mode 2>/dev/null || true
[[ "${REPLY:-local}" == cluster ]] && print -r -- "[INFO] JanusGraph has no in-cluster runner module: running it on this machine (INSTALL_RUN_MODE=cluster applies to the CP4D install only)."

# =============================================================================
# JanusGraph on DataStax HCD: full install chain. Idempotent; safe to re-run.
#
#   full_janusgraph_installprocess.sh [--backend wxd|mc|external] [--dry-run]
#                                     [--from <step>] [--skip <step>[,...]] [--list-steps]
#
# The config comes first, from
#   0_initial_setup/0.0_generate_janusgraph_config.sh --from-cpd | --from-mc | --empty
#
# Exit 3: no HCD datacenter exists yet. 1.0 prints what to do next, the chain stops
# there and exits 3 (the CP4D and MC chains treat that as "skipped").
# =============================================================================
SCRIPTS_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"

# --backend and --dry-run go to every step; the rest is the chain's own (--from, --skip, ...).
PASS=()
_rest=()
while (( $# )); do
    case "$1" in
        --dry-run) PASS+=(--dry-run); shift ;;
        --backend) PASS+=(--backend "${2:?--backend needs wxd, mc or external}"); export JANUSGRAPH_BACKEND="$2"; shift 2 ;;
        *) _rest+=("$1"); shift ;;
    esac
done
h_steps_parse --strict "${_rest[@]}"

# Step toggles - true runs a step, false skips it. Override at runtime, e.g.:
#   DO_VERIFY_CQL=false DO_SMOKE=false ./full_janusgraph_installprocess.sh
DO_RESOLVE="${DO_RESOLVE:-true}"          # 1.0 resolve the HCD backend (exit 3 = no datacenter)
DO_ROLE="${DO_ROLE:-true}"                # 1.1 CQL role + Secret
DO_VERIFY_CQL="${DO_VERIFY_CQL:-true}"    # 1.2 CQL login + probe keyspace (+ gateway bundle)
DO_NAMESPACE="${DO_NAMESPACE:-true}"      # 2.0 namespace, Gremlin Secret, NetworkPolicy
DO_RENDER="${DO_RENDER:-true}"            # 2.1 render config and manifests
DO_DEPLOY="${DO_DEPLOY:-true}"            # 2.2 apply and wait
DO_EXPOSE="${DO_EXPOSE:-true}"            # 2.3 Route per JANUSGRAPH_ENDPOINT_MODE
DO_DETAILS="${DO_DETAILS:-true}"          # 2.4 instance details
DO_INIT_GRAPHS="${DO_INIT_GRAPHS:-true}"  # 3.0 template + graphs
DO_SMOKE="${DO_SMOKE:-true}"              # 3.1 smoke test

h_step resolve     "${DO_RESOLVE}"     "1.0 resolve HCD backend" \
    "${SCRIPTS_ROOT}/1_prepare_backend/1.0_resolve_hcd_backend.sh" "${PASS[@]}"
h_step role        "${DO_ROLE}"        "1.1 CQL role" \
    "${SCRIPTS_ROOT}/1_prepare_backend/1.1_prepare_hcd_role.sh" "${PASS[@]}"
h_step verify-cql  "${DO_VERIFY_CQL}"  "1.2 verify CQL" \
    "${SCRIPTS_ROOT}/1_prepare_backend/1.2_verify_cql_connectivity.sh" "${PASS[@]}"
h_step namespace   "${DO_NAMESPACE}"   "2.0 namespace and Secrets" \
    "${SCRIPTS_ROOT}/2_deploy_janusgraph/2.0_prepare_namespace.sh" "${PASS[@]}"
h_step render      "${DO_RENDER}"      "2.1 render manifests" \
    "${SCRIPTS_ROOT}/2_deploy_janusgraph/2.1_render_manifests.sh" "${PASS[@]}"
h_step deploy      "${DO_DEPLOY}"      "2.2 deploy JanusGraph ${JANUSGRAPH_VERSION:-}" \
    "${SCRIPTS_ROOT}/2_deploy_janusgraph/2.2_deploy_janusgraph.sh" "${PASS[@]}"
h_step expose      "${DO_EXPOSE}"      "2.3 endpoints (${JANUSGRAPH_ENDPOINT_MODE:-local})" \
    "${SCRIPTS_ROOT}/2_deploy_janusgraph/2.3_expose_gremlin.sh" "${PASS[@]}"
h_step details     "${DO_DETAILS}"     "2.4 instance details" \
    "${SCRIPTS_ROOT}/2_deploy_janusgraph/2.4_get_instance_details.sh" "${PASS[@]}"
h_step init-graphs "${DO_INIT_GRAPHS}" "3.0 graphs (${JANUSGRAPH_GRAPHS:-graph})" \
    "${SCRIPTS_ROOT}/3_post_install/3.0_init_graphs.sh" "${PASS[@]}"
h_step smoke       "${DO_SMOKE}"       "3.1 smoke test" \
    "${SCRIPTS_ROOT}/3_post_install/3.1_smoke_test.sh" "${PASS[@]}"

h_steps_plan
h_steps_run
