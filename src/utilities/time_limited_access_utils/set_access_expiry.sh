#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi
# 'sh script.sh' ignores the shebang and runs bash, which can't run this; switch to zsh
if [ -z "${ZSH_VERSION:-}" ]; then exec zsh "$0" "$@"; fi

set -euo pipefail

# Sets an exact end date, or a duration from now, for users or groups. Also
# changes what happens at the end (deactivate or delete) and the delay before a
# deactivated subject is deleted. A single name with no record gets one (its
# current access in OpenShift and each product is read first).
#
# A date alone means through the end of that day in the local time zone (or
# --tz). Every change goes into the record's history.
#
#   set_access_expiry.sh guestuser_8a3e --on 2027-01-15
#   set_access_expiry.sh guestuser_8a3e --on "2027-01-15 18:00" --tz Europe/Berlin
#   set_access_expiry.sh guestuser_8a3e --in 45d
#   set_access_expiry.sh guestuser_8a3e --on-expiry delete
#   set_access_expiry.sh guestuser_8a3e --delete-after 14d
#   set_access_expiry.sh guestuser_8a3e --delete-after none
#   set_access_expiry.sh --group guest-cp4d-editors --with-members --on 2026-12-31
#
# Options:
#   --on DATE | --in D        the new end date (D like 45d, 2w, 12h)
#   --on-expiry deactivate|delete
#   --delete-after D|none     after deactivation, delete D later (none = never)
#   --stage expiry|delete     which date --on/--in sets: the end date (default
#                             for an active subject) or the deletion date
#                             (default for a deactivated one)
#   --yes                     no questions (past dates)
#   --apply-now               a date in the past acts now
#   --force                   allow a date beyond TLA_MAX_DURATION, or a
#                             protected subject when creating a record
# Only when a record is created: --lock-login, --cascade-members,
# --delete-workspace (see manage_time_limited_access.sh set --help).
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
exec zsh "${SCRIPT_DIR}/manage_time_limited_access.sh" set-expiry "$@"
