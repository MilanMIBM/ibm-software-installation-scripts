#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi
# 'sh script.sh' ignores the shebang and runs bash, which can't run this; switch to zsh
if [ -z "${ZSH_VERSION:-}" ]; then exec zsh "$0" "$@"; fi

set -euo pipefail

# Lists the users and groups with a time limit: subject, kind, state, when it
# ends (local time), what happens then, the products it has access in and any
# step still pending. A deactivated row shows its deletion date.
#
#   list_access_expiry.sh
#   list_access_expiry.sh --expiring-within 7d
#   list_access_expiry.sh --state deactivated
#   list_access_expiry.sh --kind group --json
#   list_access_expiry.sh --offline              the local copy, no login
#   list_access_expiry.sh --all-clusters         every registered cluster
#
# Options:
#   --expiring-within D       only records whose next date is within D
#   --state S                 active, deactivating, deactivated, deleting, deleted
#   --kind user|group
#   --json                    the full records as JSON
#   --offline                 read configs/openshift_config/time_limited_access/
#                             instead of the cluster
#   --tz TZ                   time zone for the dates shown

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]:-$0}")" && pwd)"

# The comment header from line 9 up to the first non-comment line.
for _a in "$@"; do
    if [[ "${_a}" == (-h|--help) ]]; then
        awk 'NR >= 9 { if (!/^#/) exit; sub(/^# ?/, ""); print }' "$0"
        exit 0
    fi
done
unset _a

# Login, config, the multi-cluster confirmation and the engine call all live in
# manage_time_limited_access.sh; this script only names the command.
export TLA_SOURCE_SCRIPT="${TLA_SOURCE_SCRIPT:-${0:t}}"
exec zsh "${SCRIPT_DIR}/manage_time_limited_access.sh" list "$@"
