#!/bin/zsh
# Make this script executable if it isn't already, then re-run it
if [ ! -x "$0" ]; then chmod +x "$0" && exec "$0" "$@"; fi
# 'sh script.sh' ignores the shebang and runs bash, which can't run this; switch to zsh
if [ -z "${ZSH_VERSION:-}" ]; then exec zsh "$0" "$@"; fi

set -euo pipefail

# Takes time off the current end date of users or groups with a time limit.
#
# A new date in the past, or less than one watcher interval away, asks first
# (--yes skips the question); the subject then expires at the next watcher run,
# or now with --apply-now (runs here, as cluster-admin). For a deactivated
# subject the deletion date moves. Every change goes into the record's history.
#
#   shorten_access.sh guestuser_8a3e --days 5
#   shorten_access.sh guestuser_8a3e --by -5d          same as --by 5d
#   shorten_access.sh --group guest-cp4d-editors --with-members --weeks 1
#   shorten_access.sh guestuser_8a3e --days 30 --yes --apply-now
#   shorten_access.sh guestuser_8a3e --days 5 --dry-run
#
# How much (one of):
#   --days N | --weeks N | --hours N | --by D   D like 5d, 1w, 12h (-5d is fine)
# Options:
#   --stage expiry|delete     which date moves (default: expiry for an active
#                             subject, the deletion date for a deactivated one)
#   --from-now                count from now instead of from the current date
#   --yes                     no questions (past dates)
#   --apply-now               a date in the past acts now instead of at the next
#                             watcher run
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
exec zsh "${SCRIPT_DIR}/manage_time_limited_access.sh" shorten "$@"
