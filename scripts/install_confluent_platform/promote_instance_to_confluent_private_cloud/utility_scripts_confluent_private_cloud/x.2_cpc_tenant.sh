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
[[ -f "${_CP4D_REPO_ROOT}/src/helpers/confluent_cpc_helpers.sh" ]] && source "${_CP4D_REPO_ROOT}/src/helpers/confluent_cpc_helpers.sh"
source "${SCRIPT_DIR}/../cpc_scripts_lib.sh"

# ==============================================================================
# Confluent Private Cloud (CPC) - tenants (LogicalKafkaCluster)
# ------------------------------------------------------------------------------
# Lists, creates, resizes and deletes Multi-Tenancy tenants: one
# LogicalKafkaCluster CR per tenant on the Kafka CR 'kafka', optionally with a
# TenantAdmin ConfluentRolebinding for one user.
#
# Operator mode with Multi-Tenancy only (CPC 8.4, CFK 3.4). Scripts mode has no
# Multi-Tenancy: every action stops with [BLOCKED] (exit 2).
#
#   --list                    tenants, quotas and bootstrap endpoints (status)
#   --create NAME             new tenant (rendered by src/helpers/confluent_cpc.py)
#   --resize NAME             change quotas / limits of an existing tenant (merge
#                             patch: values not given stay as they are)
#   --delete NAME             IRREVERSIBLE: the tenant's topics and ACLs are gone.
#                             Asks you to type the tenant name; --yes skips that
#                             only together with --force
#
# Usage:
#   ./x.2_cpc_tenant.sh --list
#   ./x.2_cpc_tenant.sh --create team-a --ingress 10485760 --egress 10485760 --max-partitions 100 --admin alice
#   ./x.2_cpc_tenant.sh --resize team-a --max-partitions 200
#   ./x.2_cpc_tenant.sh --delete team-a
#
# Options:
#   --ingress B          quotas.ingressByteRate (bytes/s)
#   --egress B           quotas.egressByteRate (bytes/s)
#   --max-partitions N   limits.maxPartitions
#   --admin USER         TenantAdmin role binding for USER (create only)
#   --dry-run            report, change nothing
#   --yes                with --force: no typed confirmation for --delete
#   --force              see --yes
#   -h, --help           this text
#
# Exit status: 0 ok, 1 error, 2 blocked (scripts mode / Multi-Tenancy off).
# ==============================================================================

ACTION="" NAME="" INGRESS="" EGRESS="" MAXP="" ADMIN=""
DRY_RUN=false ASSUME_YES=false FORCE=false
_action() { [[ -z "${ACTION}" ]] || { echo "[ERROR] Give one of --list, --create, --resize, --delete." >&2; exit 1; }; ACTION="$1"; }
while (( $# > 0 )); do
    case "$1" in
        --list)           _action list; shift ;;
        --create)         h_need_value "$1" "${2:-}"; _action create; NAME="$2"; shift 2 ;;
        --resize)         h_need_value "$1" "${2:-}"; _action resize; NAME="$2"; shift 2 ;;
        --delete)         h_need_value "$1" "${2:-}"; _action delete; NAME="$2"; shift 2 ;;
        --ingress)        h_need_value "$1" "${2:-}"; INGRESS="$2"; shift 2 ;;
        --egress)         h_need_value "$1" "${2:-}"; EGRESS="$2"; shift 2 ;;
        --max-partitions) h_need_value "$1" "${2:-}"; MAXP="$2"; shift 2 ;;
        --admin)          h_need_value "$1" "${2:-}"; ADMIN="$2"; shift 2 ;;
        --dry-run)        DRY_RUN=true; shift ;;
        --yes|-y)         ASSUME_YES=true; shift ;;
        --force)          FORCE=true; shift ;;
        -h|--help)        cpcl_usage "$0"; exit 0 ;;
        *) echo "[ERROR] Unknown argument '$1'. Use --help." >&2; exit 1 ;;
    esac
done
: "${ACTION:=list}"
export DRY_RUN

for _v in INGRESS EGRESS MAXP; do
    [[ -z "${(P)_v}" || "${(P)_v}" == <1-> ]] || { echo "[ERROR] --${${_v:l}/maxp/max-partitions} must be a positive whole number (got '${(P)_v}')." >&2; exit 1; }
done
if [[ -n "${NAME}" && ! "${NAME}" =~ '^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$' ]]; then
    echo "[ERROR] Tenant name '${NAME}' must be a DNS-1123 label (lower-case letters, digits, '-')." >&2
    exit 1
fi
if [[ -n "${ADMIN}" && "${ACTION}" != create ]]; then
    echo "[ERROR] --admin goes with --create (grant TenantAdmin later with a ConfluentRolebinding)." >&2
    exit 1
fi

cpcl_require_helpers
cpcl_defaults

if ! cf_is_operator_mode; then
    echo "[BLOCKED] Tenants need Multi-Tenancy, which is operator mode only (CFK 3.4); this platform runs in scripts mode." >&2
    exit 2
fi

eval "${OC_LOGIN:-true}"
NS="${PROJECT_CONFLUENT_SERVER:-}"
oc get namespace "${NS}" >/dev/null 2>&1 || { echo "[ERROR] Project '${NS}' does not exist." >&2; exit 1; }

if [[ "${ACTION}" == (create|resize) ]] && ! cpc_mt_enabled; then
    echo "[BLOCKED] Multi-Tenancy is not enabled (CONFLUENT_PRIVATE_CLOUD_ENABLED and CONFLUENT_CPC_MULTI_TENANCY must be true)." >&2
    echo "[BLOCKED] Turn it on with x.3_cpc_toggle_feature.sh --multi-tenancy on." >&2
    exit 2
fi

_exists() { [[ -n "$(oc get "${CPCL_LKC_RES}" "$1" -n "${NS}" -o name --ignore-not-found 2>/dev/null)" ]]; }

case "${ACTION}" in
    list)
        echo "Tenants (LogicalKafkaCluster) in ${NS}:"
        cpcl_lkc_list "${NS}"
        ;;
    create)
        if _exists "${NAME}"; then
            echo "[ERROR] Tenant ${NAME} already exists - use --resize." >&2
            exit 1
        fi
        echo "[1/2] Render and apply tenant ${NAME}"
        cpcl_tenants_apply "${NS}" "${NAME}:${INGRESS}:${EGRESS}:${MAXP}${ADMIN:+:${ADMIN}}"
        ${DRY_RUN} && { echo "[INFO] --dry-run: nothing was changed."; exit 0; }
        echo "[2/2] Waiting for its bootstrap endpoint"
        _t="$(cpcl_seconds "${CONFLUENT_ROLLOUT_TIMEOUT:-600s}")" _e=0 _n=$(( _t / CPCL_POLL_INTERVAL + 1 )) _i=0
        while true; do
            (( _i += 1 ))
            _ep="$(cpcl_lkc_endpoints "${NS}" | sed -n "s/^${NAME}=//p")"
            print -r -- "  [${_i}/${_n}] ${NAME}: endpoint=${_ep:--} [${_e}s/${_t}s]"
            [[ -n "${_ep}" && "${_ep}" != "-" ]] && break
            if (( _e >= _t )); then
                echo "[WARN] No bootstrap endpoint in the tenant's status after ${_t}s - check: oc describe ${CPCL_LKC_RES} ${NAME} -n ${NS}" >&2
                exit 1
            fi
            sleep "${CPCL_POLL_INTERVAL}"
            _e=$(( _e + CPCL_POLL_INTERVAL ))
        done
        cpcl_lkc_list "${NS}"
        ;;
    resize)
        _exists "${NAME}" || { echo "[ERROR] Tenant ${NAME} not found." >&2; exit 1; }
        [[ -n "${INGRESS}${EGRESS}${MAXP}" ]] || { echo "[ERROR] --resize needs --ingress, --egress and/or --max-partitions." >&2; exit 1; }
        _patch="$(CPCL_IN="${INGRESS}" CPCL_EG="${EGRESS}" CPCL_MP="${MAXP}" cpcl_python -c '
import json, os
spec, q = {}, {}
if os.environ["CPCL_IN"]: q["ingressByteRate"] = int(os.environ["CPCL_IN"])
if os.environ["CPCL_EG"]: q["egressByteRate"] = int(os.environ["CPCL_EG"])
if q: spec["quotas"] = q
if os.environ["CPCL_MP"]: spec["limits"] = {"maxPartitions": int(os.environ["CPCL_MP"])}
print(json.dumps({"spec": spec}))')"
        echo "[1/1] Patch tenant ${NAME}: ${_patch}"
        cf_dry_run oc patch "${CPCL_LKC_RES}" "${NAME}" -n "${NS}" --type merge -p "${_patch}"
        ${DRY_RUN} || cpcl_lkc_list "${NS}"
        ;;
    delete)
        _exists "${NAME}" || { echo "[INFO] Tenant ${NAME} not found - nothing to delete."; exit 0; }
        echo "------------------------------------------------------------------------------"
        echo " DELETING TENANT ${NAME} IS IRREVERSIBLE: its topics, data and ACLs are removed."
        echo "------------------------------------------------------------------------------"
        if ! ${DRY_RUN}; then
            if ${ASSUME_YES} && ${FORCE}; then
                echo "[INFO] --yes --force: no confirmation."
            elif ! cpcl_typed_confirm "${NAME}" "Delete tenant ${NAME}?"; then
                echo "[INFO] Aborted - nothing deleted."
                exit 0
            fi
        fi
        echo "[1/2] TenantAdmin role binding ${NAME}-tenant-admin (if any)"
        cf_dry_run --ignore-errors oc delete "${CPCL_CRB_RES}" "${NAME}-tenant-admin" -n "${NS}" --ignore-not-found
        echo "[2/2] LogicalKafkaCluster ${NAME}"
        cpcl_lkc_delete_wait "${NS}" "${NAME}"
        ${DRY_RUN} && echo "[INFO] --dry-run: nothing was changed." || echo "[INFO] Tenant ${NAME} deleted."
        ;;
esac
