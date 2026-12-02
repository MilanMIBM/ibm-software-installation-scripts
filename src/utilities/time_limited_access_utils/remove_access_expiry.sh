#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi
# 'sh script.sh' ignores the shebang and runs bash, which can't run this; switch to zsh
if [ -z "${ZSH_VERSION:-}" ]; then exec zsh "$0" "$@"; fi

set -euo pipefail

# Removes the time limit only. The user or group and all of its access stay as
# they are, and the record stays for tracking: list shows "no expiry". A
# subject that is already deactivated stays deactivated (reactivate it with
# manage_time_limited_access.sh reactivate). To drop the record itself, use
# manage_time_limited_access.sh forget.
#
#   remove_access_expiry.sh guestuser_8a3e
#   remove_access_expiry.sh guestuser_8a3e,guestuser_c3d4
#   remove_access_expiry.sh --group guest-cp4d-editors --with-members
#   remove_access_expiry.sh --template cp4d-editor --dry-run
#
# Who it applies to:
#   NAME[,NAME...]            users or groups by name (a name that is both needs
#                             --user or --group)
#   --user NAME | --group G   one user or group; --with-members with --group also
#                             changes each member's own record
#   --template T              the template's group plus every guest made from it
#   --expiring-within D       records whose next date is within D (7d, 12h)
#   --state active|deactivated
#   --all                     every record (on its own it asks first)
# Names go before the options. A subject with no record is an error: only
# set_access_expiry.sh creates records.
#
# Global: --dry-run (prints the table, changes nothing), --tz TZ, -q.
# Runs on several clusters with --target-clusters a,b or --all-clusters (asks
# first; --yes-all-clusters answers for a run with no terminal).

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
exec zsh "${SCRIPT_DIR}/manage_time_limited_access.sh" remove-expiry "$@"
