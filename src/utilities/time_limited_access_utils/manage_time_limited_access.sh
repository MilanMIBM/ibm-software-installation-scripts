#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi
# 'sh script.sh' ignores the shebang and runs bash, which can't run this; switch to zsh
if [ -z "${ZSH_VERSION:-}" ]; then exec zsh "$0" "$@"; fi

set -euo pipefail

# Time-limited access for OpenShift and Software Hub users and groups: give a
# user or group an end date, and at that moment either deactivate it (every
# permission is taken away, the account stays, reactivate gives it all back) or
# delete it. A small record per subject lives on the cluster (ConfigMaps in the
# time-limited-access namespace), so the in-cluster watcher (a CronJob) can act
# while this machine is off. A copy of the records is kept in
# configs/openshift_config/time_limited_access/ for offline listing.
#
# Logs in like the other scripts (OC_LOGIN from cpd_vars.sh, else the current
# session) and needs a cluster-admin. 'list --offline' reads the local copy and
# needs no login. Passwords are never printed.
#
#   manage_time_limited_access.sh set user guestuser_8a3e --expires-in 14d --on-expiry deactivate --delete-after 30d
#   manage_time_limited_access.sh set group guest-cp4d-editors --expires-on 2026-12-31 --on-expiry delete --cascade-members
#   manage_time_limited_access.sh set user alice@ibm.com --no-expiry      track access, no end date
#   manage_time_limited_access.sh list [--expiring-within 7d] [--state deactivated] [--offline]
#   manage_time_limited_access.sh show guestuser_8a3e                     record, access per product, history
#   manage_time_limited_access.sh extend guestuser_8a3e --days 30         same as extend_access.sh
#   manage_time_limited_access.sh shorten guestuser_8a3e --days 5         same as shorten_access.sh
#   manage_time_limited_access.sh set-expiry guestuser_8a3e --on 2027-01-15
#   manage_time_limited_access.sh remove-expiry guestuser_8a3e            drops the date only
#   manage_time_limited_access.sh refresh guestuser_8a3e | --all          re-read what each product gives
#   manage_time_limited_access.sh deactivate|reactivate|delete guestuser_8a3e [--now] [--dry-run]
#   manage_time_limited_access.sh reactivate guest-cp4d-editors --expires-in 14d --with-members
#                                       also brings back the members its cascade deactivated
#   manage_time_limited_access.sh forget guestuser_8a3e                   drops the record only
#   manage_time_limited_access.sh sweep --dry-run                         what the watcher would do now
#   manage_time_limited_access.sh install-watcher [--schedule '*/15 * * * *'] [--print] [--dry-run] [--no-workspace-delete]
#   manage_time_limited_access.sh uninstall-watcher [--purge-records] [--yes] [--dry-run]
#   manage_time_limited_access.sh watcher-status [--dry-sweep]
#
# '<command> --help' shows that command's options. Options work before or after
# the command ('--dry-run uninstall-watcher' is a dry run too, '--yes delete x'
# is 'delete x --yes'). A watcher command stops on an option it doesn't take
# before it logs in; it takes the engine's --namespace too (--tz and -q change
# nothing for it). Commands that change things ask first when run on several
# clusters (--all-clusters, --target-clusters a,b); --yes-all-clusters answers
# that question for a run with no terminal.
#
# Watcher commands:
#   install-watcher     creates (or updates) the namespace, the tla-sweeper
#                       ServiceAccount with removal-only permissions, a ConfigMap
#                       holding the engine and the tla-sweeper CronJob
#       --schedule <cron>   how often it runs ['*/15 * * * *']. The longest gap
#                           between runs becomes the engine's sweep interval (its
#                           'at the next sweep (within ...)' messages and checks);
#                           a schedule with a day field needs TLA_SWEEP_INTERVAL
#       --no-workspace-delete
#                           no cluster-wide namespace delete for the sweeper; a
#                           group record with --delete-workspace then waits for a
#                           local 'delete <group> --now'
#       --print             print the YAML, apply nothing
#       --dry-run           validate on the server, change nothing
#   uninstall-watcher   removes the CronJob, ServiceAccount, roles and engine
#                       ConfigMap; the namespace and the records stay
#       --purge-records     also delete the namespace with every record and held
#                           login, and the local copy of the records (asks first
#                           unless --yes). No deactivated user or group can be
#                           reactivated afterwards: their records are gone
#       --dry-run           validate on the server, change nothing
#   watcher-status      schedule, sweep interval, last run, last success, whether
#                       the engine in the cluster matches this checkout (re-run
#                       install-watcher after a git pull) and the last job's log
#       --dry-sweep         also run a one-off dry sweep job now and show its log
#
# A watcher job that ends 'Failed' with exit 3 finished what it could and kept
# some steps pending ('kept pending' in its log; watcher-status says so). The
# sweeper may not change a role binding shared with other subjects, on purpose:
# those wait for a local 'manage_time_limited_access.sh sweep' as a
# cluster-admin. Other pending steps (e.g. Software Hub not answering) are
# retried at the next run. A job stopped after 1500 s (DeadlineExceeded) hung;
# the next run carries on. The sweeper pod requests 50m CPU / 128Mi and is
# limited to 1 CPU / 512Mi (TLA_SWEEPER_CPU_LIMIT, TLA_SWEEPER_MEMORY_LIMIT when
# running install-watcher).
#
# Settings read from the environment or the cluster's config: TLA_MAX_DURATION
# (longest allowed end date, e.g. 180d), TLA_TZ, TLA_NAMESPACE,
# HTPASSWD_SECRET_NAME, PROJECT_CPD_INST_OPERANDS, TLA_SWEEP_INTERVAL (how often
# the watcher runs; unset, it is read from the installed CronJob, else 15m). A
# run can be late by up to one watcher interval.
#
# set, set-expiry, extend, shorten and reactivate install the watcher (default
# schedule) when the cluster has none, as do the user/group scripts when they
# record an end date. TLA_AUTO_WATCHER=false turns that off (end dates then only
# get a warning until install-watcher runs).

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"
ENGINE_DIR="${SCRIPT_DIR}/engine"
TLA_PYTHON="${TLA_PYTHON:-python3}"

ENGINE_VERBS=(set list show extend shorten set-expiry remove-expiry refresh deactivate reactivate delete forget sweep guard)
WATCHER_VERBS=(install-watcher uninstall-watcher watcher-status)

# The comment header from line 9 up to the first non-comment line. ($0 inside a
# function is the function's name, so the path is kept here.)
SCRIPT_PATH="${0:A}"
print_help() { awk 'NR >= 9 { if (!/^#/) exit; sub(/^# ?/, ""); print }' "${SCRIPT_PATH}"; }

# Options that take a value: the multi-cluster ones, the engine's (global and
# per command) and install-watcher's --schedule.
VALUE_OPTS=(--target-cluster --target-clusters --env-target --run-mode --switch-to-cluster --local-cluster
            --namespace --tz --now-override --mode --expires-in --expires-on --on-expiry --delete-after
            --warn-before --source-script --source-template --days --weeks --hours --by --stage --on --in
            --template --expiring-within --state --kind --names --schedule)

# Splits the arguments at the command: the first word that is not an option.
# Options before it that take a value are skipped with their value (--user and
# --group take one only when the next word is not an option or a command). Sets
# _before (the options before the command), verb, and pre (the command word and
# everything after it).
_split_at_command() {
    _before=() pre=("$@")
    while (( ${#pre} )) && [[ "${pre[1]}" == -* && "${pre[1]}" != (-h|--help) ]]; do
        if (( ${VALUE_OPTS[(Ie)${pre[1]}]} )) \
            || { [[ "${pre[1]}" == (--user|--group) && "${pre[2]:-}" != (|-*) ]] \
                 && (( ! ${ENGINE_VERBS[(Ie)${pre[2]}]} && ! ${WATCHER_VERBS[(Ie)${pre[2]}]} )); }; then
            _before+=("${(@)pre[1,2]}"); pre=("${(@)pre[3,-1]}")
        else
            _before+=("${pre[1]}"); pre=("${(@)pre[2,-1]}")
        fi
    done
    verb="${pre[1]:-}"
}

# The options of a watcher command <verb>, from <args...> (the ones before and
# after the command word). Leaves out the multi-cluster ones (env_bootstrap.sh
# takes them) and the engine's --tz and -q (nothing to change for a watcher
# command); --namespace goes to _wns. Sets _wargs, the options for the
# install_watcher.zsh function. An option the command doesn't take: usage error
# (2), before any login or change.
_watcher_args() {   # <verb> <args...>
    local v="$1"; shift
    _wargs=() _wns=""
    while (( $# )); do
        case "$1" in
            --target-cluster|--target-clusters|--env-target|--run-mode|--tz)
                (( $# >= 2 )) && shift 2 || shift ;;
            --target-cluster=*|--target-clusters=*|--env-target=*|--run-mode=*|--tz=*|--all-clusters|--yes-all-clusters|--local-install-fallback|--parallel|-q|--quiet)
                shift ;;
            --namespace)
                [[ -n "${2:-}" && "${2}" != -* ]] || { echo "[ERROR] --namespace needs a namespace" >&2; return 2; }
                _wns="$2"; shift 2 ;;
            --namespace=*) _wns="${1#--namespace=}"; shift ;;
            *)
                case "${v}:$1" in
                    install-watcher:--schedule)
                        [[ -n "${2:-}" ]] || { echo "[ERROR] --schedule needs a cron expression" >&2; return 2; }
                        _wargs+=("$1" "$2"); shift 2 ;;
                    install-watcher:(--schedule=*|--print|--dry-run|--no-workspace-delete)|uninstall-watcher:(--purge-records|--yes|--dry-run)|watcher-status:--dry-sweep)
                        _wargs+=("$1"); shift ;;
                    *)
                        echo "[ERROR] ${v}: unknown option $1 (see '${v} --help'); nothing was done" >&2
                        return 2 ;;
                esac ;;
        esac
    done
}
typeset -a _before pre _wargs
typeset _wns=""
_split_at_command "$@"
case "${verb}" in
    ""|-h|--help|help) print_help; exit 0 ;;
esac
if (( ! ${ENGINE_VERBS[(Ie)${verb}]} && ! ${WATCHER_VERBS[(Ie)${verb}]} )); then
    echo "[ERROR] Unknown command: ${verb} (see --help)" >&2
    exit 2
fi
# '<command> --help' needs no login: the engine prints its own options, the watcher
# commands are in the header above.
if (( ${pre[(Ie)--help]} || ${pre[(Ie)-h]} )); then
    if (( ${ENGINE_VERBS[(Ie)${verb}]} )); then
        exec "${TLA_PYTHON}" -I "${ENGINE_DIR}/tla.py" "${verb}" --help
    fi
    print_help
    exit 0
fi
# A watcher command checks its options now, before any login, sync or change.
if (( ${WATCHER_VERBS[(Ie)${verb}]} )); then
    _watcher_args "${verb}" "${_before[@]}" "${(@)pre[2,-1]}" || exit 2
fi

# A run on several clusters: reading runs everywhere, anything that changes or
# deletes something asks first (multi_cluster_helpers.sh mcm_script_policy). The
# file-name rule can't tell the commands apart, so the policy is set per command.
case "${verb}" in
    list|show|watcher-status|guard) export MCM_SCRIPT_POLICY=allow ;;
    *)                              export MCM_SCRIPT_POLICY=confirm ;;
esac

# 'list --offline' / 'show --offline' read the local copy: no login needed.
NEEDS_LOGIN=true
if [[ "${verb}" == (list|show) ]] && (( ${pre[(Ie)--offline]} || ${_before[(Ie)--offline]} )); then
    NEEDS_LOGIN=false
fi

# The one-job scripts (extend_access.sh, ...) set this before they hand over; it
# goes into the record's history.
export TLA_SOURCE_SCRIPT="${TLA_SOURCE_SCRIPT:-${0:t}}"

# --- Universal env load: walk up to repo root (env_bootstrap.sh), source it once ---
_b="${SCRIPT_DIR}"; while [[ "${_b}" != "/" && ! -f "${_b}/env_bootstrap.sh" ]]; do _b="$(dirname "${_b}")"; done; source "${_b}/env_bootstrap.sh"; unset _b
# The policy is this script's, for this command: anything it runs has its own.
unset MCM_SCRIPT_POLICY MCM_SCRIPT_POLICY_WHY
source "${_CP4D_REPO_ROOT}/src/helpers/ocp_utils_helpers.sh"

# Split again: env_bootstrap.sh has taken the multi-cluster options out of $@.
_split_at_command "$@"
# --namespace (before or after the command) wins over the config's TLA_NAMESPACE,
# for the engine, the local sync and the watcher commands alike.
_ns=""
for (( _i = 1; _i <= $#; _i++ )); do
    case "${@[_i]}" in
        --namespace)   (( _i < $# )) && _ns="${@[_i+1]}" ;;
        --namespace=*) _ns="${@[_i]#--namespace=}" ;;
    esac
done
[[ -n "${_ns}" ]] && export TLA_NAMESPACE="${_ns}"
unset _ns _i

# Per cluster: multi-cluster management gives each cluster its own CONFIGS_ROOT.
export TLA_LOCAL_MIRROR_DIR="${TLA_LOCAL_MIRROR_DIR:-${CONFIGS_ROOT:-${_CP4D_REPO_ROOT}/configs}/openshift_config/time_limited_access}"

# Messages from here go to stderr, so 'list --json' and 'install-watcher --print'
# keep a clean stdout.
if [[ "${NEEDS_LOGIN}" == true ]]; then
    ocu_login >&2
    ocu_require_cluster_admin
    # How often the watcher runs, from the CronJob install-watcher stamped, when the
    # config doesn't say: the engine's 'at the next sweep' messages and checks use it.
    if [[ -z "${TLA_SWEEP_INTERVAL:-}" ]] && (( ${ENGINE_VERBS[(Ie)${verb}]} )); then
        _iv="$(oc -n "${TLA_NAMESPACE:-time-limited-access}" get cronjob tla-sweeper --ignore-not-found \
            -o jsonpath='{.metadata.annotations.time-limited-access\.ibm-install-scripts/sweep-interval}' 2>/dev/null || true)"
        [[ "${_iv}" =~ '^[0-9]+[smhdw]$' ]] && export TLA_SWEEP_INTERVAL="${_iv}"
        unset _iv
    fi
    # Users the watcher deleted while this machine was off leave the local
    # credentials files (ocp_utils_helpers.sh), so no later run recreates them.
    if (( $+functions[tla_sync_local] )); then
        _sync=()
        (( ${@[(Ie)--dry-run]} )) && _sync=(--dry-run)
        tla_sync_local "${_sync[@]}" >&2 || echo "[WARN] Could not sync the local credentials files with the records." >&2
        unset _sync
    fi
else
    echo "[INFO] Offline: reading the local copy in ${TLA_LOCAL_MIRROR_DIR}" >&2
fi

# The engine reads these from its environment (Software Hub URL and sign-in, the
# Concert Hub Keycloak settings of tla_concert.py, the protected admin names,
# limits). Exported here in case the config only set them.
for _v in CPD_URL CPD_USERNAME CPD_PASSWORD PROJECT_CPD_INST_OPERANDS OCP_USERNAME \
          TLA_MAX_DURATION TLA_TZ TLA_NAMESPACE TLA_SWEEP_INTERVAL TLA_TOMBSTONE_DAYS HTPASSWD_SECRET_NAME \
          PROJECT_CONCERT_HUB CONCERT_ADMIN_USERNAME TLA_CONCERT_NAMESPACE TLA_CONCERT_REALM TLA_CONCERT_ADMIN_REALM \
          TLA_CONCERT_KC_URL TLA_CONCERT_KC_ADMIN_USERNAME TLA_CONCERT_KC_ADMIN_PASSWORD TLA_CONCERT_VERIFY_TLS \
          TLA_CONCERT_PROTECTED; do
    [[ -n "${(P)_v:-}" ]] && export "${_v}"
done
unset _v

if (( ${WATCHER_VERBS[(Ie)${verb}]} )); then
    # Options given before the command word (--dry-run, --yes, ...) count as much
    # as the ones after it, so '--dry-run uninstall-watcher' stays a dry run
    # (tla_sync_local above already saw that --dry-run).
    _watcher_args "${verb}" "${_before[@]}" "${(@)pre[2,-1]}" || exit 2
    source "${ENGINE_DIR}/install_watcher.zsh"
    set -- "${_wargs[@]}"
    case "${verb}" in
        install-watcher)   tla_watcher_install "$@" ;;
        uninstall-watcher) tla_watcher_uninstall "$@" ;;
        watcher-status)    tla_watcher_status "$@" ;;
    esac
    exit $?
fi

# Options given before the command word go after it (before a '--', if any): the
# engine takes only its global options before the command, and a command's
# names must come before its options.
_rest=("${(@)pre[2,-1]}")
_dd=${_rest[(ie)--]}
# Commands that leave an end date to act on install the watcher when it's
# missing (tla_ensure_watcher; TLA_AUTO_WATCHER=false skips it).
if [[ "${NEEDS_LOGIN}" == true && "${verb}" == (set|set-expiry|extend|shorten|reactivate) ]] \
        && ! (( ${_before[(Ie)--dry-run]} || ${_rest[(Ie)--dry-run]} || ${_rest[(Ie)--no-expiry]} )); then
    tla_ensure_watcher
fi
exec "${TLA_PYTHON}" -I "${ENGINE_DIR}/tla.py" "${verb}" "${(@)_rest[1,_dd-1]}" "${_before[@]}" "${(@)_rest[_dd,-1]}"
