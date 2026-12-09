#!/usr/bin/env python3
"""tla.py - time-limited access for users and groups: records, end dates, deactivate / delete, sweep.

Usage: python3 -I tla.py <verb> [options]          (exit 0 ok, 1 error, 2 usage, 3 partial / pending)

Verbs
  set (user|group) NAME [--expires-in D | --expires-on DATE | --no-expiry] [--on-expiry deactivate|delete]
        [--delete-after D] [--lock-login] [--cascade-members] [--delete-workspace] [--warn-before D]
        [--source-script S] [--source-template T] [--force] [--yes]
  list [--expiring-within D] [--state S] [--kind user|group] [--json] [--offline]
  show NAME [--kind K] [--json] [--offline]
  extend|shorten SELECTORS (--days N | --weeks N | --hours N | --by D) [--stage expiry|delete] [--from-now]
        [--reactivate] [--yes] [--apply-now] [--force]
  set-expiry SELECTORS [--on DATE | --in D] [--stage expiry|delete] [--on-expiry A] [--delete-after D|none]
        [--yes] [--force]
  remove-expiry SELECTORS                        drops the date only; subject, access and record stay
  refresh NAME | --all                           re-reads what each product gives the subject
  deactivate NAME [--now] [--force]              without --now: due at the next sweep
  reactivate NAME [--expires-in D | --expires-on DATE | --no-expiry] [--with-members]
  delete NAME [--now] [--yes] [--force]
  forget NAME                                    drops the record only; the account and its access stay
  sweep [--mode local|pod]                       what the CronJob runs: acts on every due record
  guard --names a,b [--kind user] [--json]       for shell hooks: active|deactivated|deactivated_locked|deleted|none

SELECTORS  names (comma-separated ok), --user [NAME], --group [G] [--with-members], --template T,
           --expiring-within D, --state S, --all (alone it needs --yes)
Global     --dry-run, --now-override ISO, --namespace NS, --tz TZ, --mode local|pod, -q

Durations: 30m, 12h, 14d, 2w (combinable: 1d12h). A date alone (2026-12-31) means through the end of that day in
the local zone (or --tz). Settings from the environment: TLA_NAMESPACE, TLA_MAX_DURATION, TLA_SWEEP_INTERVAL (15m),
TLA_TOMBSTONE_DAYS (30), TLA_LOCAL_MIRROR_DIR, TLA_NOW, TLA_SOURCE_SCRIPT, TLA_OC.

Runs on Python 3.9+ with the standard library only, locally and in the sweeper pod (`python3 -I`).
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import re
import sys
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import tla_store  # noqa: E402
import tla_time  # noqa: E402
from tla_adapters import REGISTRY_ERRORS, Context, LocalOnly  # noqa: E402
from tla_adapters import _UNSET as _SWH_UNSET  # noqa: E402
from tla_kube import AlreadyExists, Kube, KubeError  # noqa: E402

EXIT_OK, EXIT_ERROR, EXIT_USAGE, EXIT_PARTIAL = 0, 1, 2, 3

TRANSITIONAL = {"deactivating": "deactivate", "deleting": "delete"}
START_STATE = {"deactivate": "deactivating", "delete": "deleting"}
FINAL_STATE = {"deactivate": "deactivated", "delete": "deleted"}
STATIC_PROTECTED = ("kubeadmin", "kube:admin", "cpadmin", "admin")
DEFAULT_SWEEP_INTERVAL = "15m"
DEFAULT_TOMBSTONE_DAYS = 30

_KEEP = object()


class UsageError(Exception):
    """Bad arguments: exit 2."""


class OpError(Exception):
    """The operation was refused or failed: exit 1."""


class Superseded(Exception):
    """The stored record changed since this run read it (another sweep, a verb run at the same time), so what this
    run planned from its copy no longer holds. Nothing was written by the write that raised it."""


def schedule_fp(rec: Dict[str, Any]) -> Tuple[Any, ...]:
    """What decides what happens to a record and when. A write planned from a read of the record checks that this
    is unchanged on the stored record (tla_store.mutate re-reads it on a Conflict), so it never acts on, or
    writes over, a change made in between: an extend, a deactivate --now, a finished sweep."""
    return (rec.get("state"), rec.get("expires_at"), rec.get("on_expiry"), rec.get("delete_at"),
            rec.get("delete_after"), rec.get("deactivated_at"), tuple(rec.get("pending") or ()))


def guarded_save(ctx: Any, rec: Dict[str, Any], apply: Any, state: Optional[str] = None,
                 fp: Optional[Tuple[Any, ...]] = None) -> Dict[str, Any]:
    """apply(stored) on the record as stored now, written with optimistic concurrency; rec then holds the stored
    result (same dict object, so adapters holding it see it). Raises Superseded, writing nothing, when the stored
    state is not `state` or its schedule_fp is not `fp`."""
    def fn(r: Dict[str, Any]) -> None:
        if state is not None and r.get("state") != state:
            raise Superseded("%s is %s now (this run expected %s)" % (label(r), r.get("state"), state))
        if fp is not None and schedule_fp(r) != fp:
            raise Superseded("%s was changed by someone else since this run read it (now %s, ends %s)" % (
                label(r), r.get("state"), r.get("expires_at") or "never"))
        apply(r)

    stored = tla_store.mutate(ctx, rec["subject"]["kind"], rec["subject"]["name"], fn, base=rec)
    if stored is not rec:
        rec.clear()
        rec.update(stored)
    return rec


# ---------------------------------------------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------------------------------------------
def emit(text: str = "") -> None:
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def progress(i: int, n: int, rec_or_label: Any, what: str) -> None:
    emit("[%d/%d] %s: %s" % (i, n, label(rec_or_label), what))


def label(rec: Any) -> str:
    if isinstance(rec, str):
        return rec
    s = rec["subject"] if "subject" in rec else rec
    return "%s %s" % (s["kind"], s["name"])


def subject_of(rec: Dict[str, Any]) -> Dict[str, str]:
    return {"kind": rec["subject"]["kind"], "name": rec["subject"]["name"]}


def split_names(values: Any) -> List[str]:
    out = []  # type: List[str]
    for v in values or []:
        for part in str(v).split(","):
            part = part.strip()
            if part and part not in out:
                out.append(part)
    return out


def env_duration(ctx: Context, key: str, default: Optional[str]) -> Optional[timedelta]:
    raw = (ctx.env.get(key) or "").strip() or default
    if not raw:
        return None
    try:
        return tla_time.parse_duration(raw, allow_negative=False)
    except ValueError as e:
        raise UsageError("%s: %s" % (key, e))


def sweep_interval(ctx: Context) -> timedelta:
    return env_duration(ctx, "TLA_SWEEP_INTERVAL", DEFAULT_SWEEP_INTERVAL) or timedelta(minutes=15)


def delete_due_at(rec: Dict[str, Any]) -> Optional[datetime]:
    """When a deactivated subject gets deleted.

    delete_at (set when the deletion date of a deactivated subject is given directly: set-expiry, extend/shorten
    --stage delete, delete without --now) wins; otherwise deactivated_at + delete_after (the relative setting).
    Records written before delete_at existed have only delete_after and read the same as before.
    """
    if rec.get("state") == "active":
        return None
    explicit = tla_time.maybe_iso(rec.get("delete_at"))
    if explicit is not None:
        return explicit
    d_at = tla_time.maybe_iso(rec.get("deactivated_at"))
    after = rec.get("delete_after")
    if not d_at or not after:
        return None
    try:
        return d_at + tla_time.parse_duration(after)
    except ValueError:
        return None


def next_event(rec: Dict[str, Any]) -> Tuple[Optional[datetime], str]:
    """(time, what) of the next thing the sweeper will do to this record."""
    st = rec.get("state")
    if st == "active":
        return tla_time.maybe_iso(rec.get("expires_at")), (rec.get("on_expiry") or "deactivate")
    if st == "deactivated":
        return delete_due_at(rec), "delete"
    if st == "deleted":
        return None, "-"
    return None, TRANSITIONAL.get(st, "-")


def due_action(rec: Dict[str, Any], now: datetime) -> Optional[str]:
    """What a sweep would do now: deactivate, delete, cascade, or None."""
    st = rec.get("state")
    if st in TRANSITIONAL:
        return TRANSITIONAL[st]
    if st == "active":
        exp = tla_time.maybe_iso(rec.get("expires_at"))
        if exp is not None and exp <= now:
            return "delete" if rec.get("on_expiry") == "delete" else "deactivate"
        return None
    if st == "deactivated":
        when = delete_due_at(rec)
        if when is not None and when <= now:
            return "delete"
    casc = rec.get("cascade") or {}
    if st in ("deactivated", "deleted") and casc.get("members") and not casc.get("done"):
        return "cascade"
    return None


def deletion_was_due(rec: Dict[str, Any], now: datetime) -> bool:
    """Whether the record's time limit had deleted the subject, or was due to, by `now` (the same rule as the hooks'
    tla_mirror_deleted): deleting / deleted; past active with its deletion date passed; or still active with its
    end date passed and on_expiry delete, or its end date plus delete_after passed."""
    st = rec.get("state")
    if st in ("deleting", "deleted"):
        return True
    try:
        if st != "active":
            when = delete_due_at(rec)
            if when is not None:
                return when <= now
        exp = tla_time.maybe_iso(rec.get("expires_at"))
        if exp is None or exp > now:
            return False
        if rec.get("on_expiry") == "delete":
            return True
        after = rec.get("delete_after")
        if after:
            base = tla_time.maybe_iso(rec.get("deactivated_at")) or exp
            return base + tla_time.parse_duration(after) <= now
    except ValueError:
        return False
    return False


def describe_action(rec: Dict[str, Any], tz: Any = None) -> str:
    """ON EXPIRY text. Active: 'delete', 'deactivate' or 'deactivate (delete +30d)'. Deactivated: what comes next,
    'delete <local date>' or 'no deletion'. tz None = the system's local zone."""
    if rec.get("state") == "deactivated":
        when = delete_due_at(rec)
        return "delete %s" % tla_time.format_local(when, tz) if when is not None else "no deletion"
    if rec.get("on_expiry") == "delete":
        return "delete"
    if rec.get("delete_after"):
        return "deactivate (delete +%s)" % tla_time.human_duration_text(rec["delete_after"])
    return "deactivate"


def human(td: timedelta, signed: bool = False) -> str:
    return tla_time.format_human(td, signed=signed)


def recorded_members(rec: Dict[str, Any]) -> List[str]:
    """Members of a group as last seen (openshift discovery, else the cascade list)."""
    ocp = (rec.get("access") or {}).get("openshift") or {}
    members = ocp.get("members")
    if members is None:
        members = (rec.get("cascade") or {}).get("members")
    return [str(m) for m in (members or [])]


NOT_LIVE_STATES = ("deactivating", "deactivated", "deleting")


def removed_members_index(ctx: Context, records: Optional[List[Dict[str, Any]]] = None) -> Dict[str, set]:
    """group -> users that a deactivation took out of it and that are still out (their record is deactivating,
    deactivated or deleting).

    A user's deactivation removes them from every group, so the live group no longer names them. Their record does:
    the openshift snapshot lists the groups they were taken out of, and deactivated_via names the group whose
    cascade deactivated them. A member someone moved out of a group on purpose is in neither, so they are not
    counted as a member any more.
    """
    idx = {}  # type: Dict[str, set]
    for r in (records if records is not None else tla_store.list_records(ctx, kind="user")):
        if r["subject"]["kind"] != "user" or r.get("state") not in NOT_LIVE_STATES:
            continue
        user = r["subject"]["name"]
        ocp = (r.get("snapshot") or {}).get("openshift")
        groups = set(str(g) for g in ((ocp.get("groups") if isinstance(ocp, dict) else None) or []))
        via = str(r.get("deactivated_via") or "")
        if via.startswith("cascade:"):
            groups.add(via[len("cascade:"):])
        for g in groups:
            idx.setdefault(g, set()).add(user)
    return idx


def group_member_union(ctx: Context, group: str, grec: Optional[Dict[str, Any]],
                       removed: Optional[Dict[str, set]] = None) -> List[str]:
    """Members of `group` for a cascade or --with-members, sorted: the live members plus the users a deactivation
    took out of this group (removed_members_index). When the group can't be read (gone, no adapter can tell), the
    members its record names (discovery and the last cascade) stand in for the live list.

    Members recorded at `set` / `refresh` that have since left the group for another reason are NOT included: a
    cascade must not act on users who are no longer in the group.
    """
    live = ctx.group_members(group)
    out = set(live) if live is not None else set(recorded_members(grec or {}))
    if live is None and grec:
        out.update(str(m) for m in ((grec.get("cascade") or {}).get("members") or []))
    if removed is None:
        removed = removed_members_index(ctx)
    out.update(removed.get(group) or ())
    return sorted(out)


def applies_safe(ctx: Context, adapter: Any, on_error: bool = True) -> bool:
    """adapter.applies(); an exception counts as `on_error` (True keeps a sweep from silently skipping it)."""
    try:
        return bool(adapter.applies(ctx))
    except Exception as e:  # noqa: BLE001
        ctx.log("WARN", "%s: could not tell whether it is installed: %s" % (adapter.name, e))
        return on_error


def acting_adapters(ctx: Context) -> List[Any]:
    return [a for a in ctx.adapters if getattr(a, "derived_from", None) is None]


def table(headers: List[str], rows: List[List[str]]) -> None:
    widths = [len(h) for h in headers]
    for r in rows:
        for i, c in enumerate(r):
            widths[i] = max(widths[i], len(str(c)))
    fmt = lambda cells: "  ".join(str(c).ljust(widths[i]) for i, c in enumerate(cells)).rstrip()  # noqa: E731
    emit(fmt(headers))
    for r in rows:
        emit(fmt(r))


def confirm(ctx: Context, args: Any, question: str) -> bool:
    if getattr(args, "yes", False):
        return True
    if ctx.mode == "pod":
        return False
    try:
        interactive = sys.stdin.isatty() and sys.stdout.isatty()
    except (AttributeError, ValueError):
        interactive = False
    if not interactive:
        return False
    try:
        answer = input("%s [y/N] " % question)
    except EOFError:
        return False
    return answer.strip().lower() in ("y", "yes")


# ---------------------------------------------------------------------------------------------------------------
# the watcher (CronJob tla-sweeper, install_watcher.zsh)
# ---------------------------------------------------------------------------------------------------------------
WATCHER_NAME = "tla-sweeper"


def watcher_problem(ctx: Context) -> Optional[str]:
    """Why no sweep will run on its own, or None when the watcher's CronJob is there and not suspended.

    Recording an end date is not enforcing it: only the CronJob acts on it, and `set` (or a hook) creates the
    records namespace without it. Read once per run; never in the pod (it is the watcher)."""
    if ctx.mode == "pod":
        return None
    key = "core:watcher"
    if key in ctx.cache:
        return ctx.cache[key]
    ns = tla_store.namespace(ctx)
    try:
        cj = ctx.kube.get("cronjob.batch", WATCHER_NAME, ns)
    except KubeError as e:
        problem = "could not check for the watcher (CronJob %s/%s): %s" % (ns, WATCHER_NAME, str(e)[:200])
    else:
        if cj is None:
            problem = ("no watcher is installed (no CronJob %s/%s), so nothing acts on end dates: they pass and "
                       "the access stays" % (ns, WATCHER_NAME))
        elif (cj.get("spec") or {}).get("suspend"):
            problem = ("the watcher (CronJob %s/%s) is suspended, so nothing acts on end dates: they pass and the "
                       "access stays" % (ns, WATCHER_NAME))
        else:
            problem = None
    ctx.cache[key] = problem
    return problem


def warn_watcher(ctx: Context) -> Optional[str]:
    """Logs watcher_problem() as a [WARN] with the way out (once per run). Returns the problem."""
    problem = watcher_problem(ctx)
    if problem and not ctx.cache.get("core:watcher-warned"):
        ctx.cache["core:watcher-warned"] = True
        ctx.log("WARN", "%s. Install or resume it with: manage_time_limited_access.sh install-watcher (check: "
                        "manage_time_limited_access.sh watcher-status), or act now with --now / sweep" % problem)
    return problem


# ---------------------------------------------------------------------------------------------------------------
# protected subjects (plan §5.1, contract §C)
# ---------------------------------------------------------------------------------------------------------------
CLUSTER_ADMIN_ROLE = "cluster-admin"

# ctx.cache keys of the engine itself ("core:"). Each cluster-wide list is read at most once per run: in the
# CPU-limited sweeper pod every `oc` call is a process and a cluster-wide list of a big cluster takes seconds.
CORE_CACHE = {"group.user.openshift.io": "core:list:groups",
              "clusterrolebinding.rbac.authorization.k8s.io": "core:list:clusterrolebindings"}
# The openshift adapter's per-run lists ({(namespace, name): object}), which its own writes keep current. Read here
# (never written) so the cluster-admin check needs no list of its own once the adapter has listed.
OCP_LIST_CACHE = "ocp:list:"


def _cluster_list(ctx: Context, kind: str, why: str) -> List[Dict[str, Any]]:
    """Every object of a cluster-scoped kind, listed at most once per run (see CORE_CACHE).

    With the openshift adapter loaded, its own list cache is used (and filled): the adapter keeps it current through
    its writes, so the check and the adapter share one list per kind. A list that can't be read raises KubeError and
    is NOT cached: the cluster-admin check must fail closed (an empty list would read as "not an admin").
    """
    shared = ctx.cache.get(OCP_LIST_CACHE + kind)
    if isinstance(shared, dict):
        return [o for o in shared.values() if isinstance(o, dict)]
    ocp = ctx.adapter("openshift")
    lister = getattr(ocp, "_list", None) if ocp is not None else None
    if callable(lister):
        return [o for o in lister(ctx, kind) if isinstance(o, dict)]
    key = CORE_CACHE[kind]
    items = ctx.cache.get(key)
    if items is None:
        items = list(ctx.kube.list(kind))
        ctx.cache[key] = items
    return items


def forget_cluster_lists(ctx: Context) -> None:
    """Drops the engine's cached cluster-wide lists. Called after every adapter action that can write to the
    cluster (deactivate, delete, reactivate): group members and bindings may have changed. The next read uses the
    openshift adapter's up-to-date copy when there is one, else lists again."""
    for key in CORE_CACHE.values():
        ctx.cache.pop(key, None)


def _group_index(ctx: Context) -> Dict[str, List[str]]:
    """group name -> users (from the cached group list)."""
    idx = {}  # type: Dict[str, List[str]]
    for g in _cluster_list(ctx, "group.user.openshift.io", "the cluster-admin check"):
        gname = (g.get("metadata") or {}).get("name")
        if gname:
            idx[gname] = [str(u) for u in (g.get("users") or [])]
    return idx


def user_groups(ctx: Context, user: str) -> List[str]:
    return sorted(g for g, users in _group_index(ctx).items() if user in users)


def _admin_bindings(ctx: Context) -> List[Dict[str, Any]]:
    """ClusterRoleBindings to cluster-admin (from the cached ClusterRoleBinding list)."""
    out = []
    for b in _cluster_list(ctx, "clusterrolebinding.rbac.authorization.k8s.io", "the cluster-admin check"):
        ref = b.get("roleRef") or {}
        if ref.get("kind") == "ClusterRole" and ref.get("name") == CLUSTER_ADMIN_ROLE:
            out.append(b)
    return out


def admin_by_bindings(ctx: Context, kind: str, name: str) -> bool:
    """True when a cluster-admin ClusterRoleBinding names the user (directly or through one of their groups) or
    the group. Needs only list on groups and clusterrolebindings, so it also works in the pod."""
    groups = set(user_groups(ctx, name)) if kind == "user" else {name}
    for b in _admin_bindings(ctx):
        for s in b.get("subjects") or []:
            if kind == "user" and s.get("kind") == "User" and s.get("name") == name:
                return True
            if s.get("kind") == "Group" and s.get("name") in groups:
                return True
    return False


CHECK_FAILED = "could not check for cluster-admin"


def protected_reason(ctx: Context, kind: str, name: str, full: bool = True,
                     bindings: bool = False) -> Tuple[Optional[str], bool]:
    """(reason, hard). hard reasons (system:*, yourself) can't be overridden; the others need --force.

    Fails closed: when the groups / ClusterRoleBindings can't be listed or can-i fails, the reason starts with
    CHECK_FAILED (soft, so --force still overrides; callers that retry later treat it as "try again").

    full=False (sweep, pod mode) checks the static list only: no whoami, no impersonated can-i.
    full=True in a local run adds whoami and `oc auth can-i '*' '*'` impersonating the user WITH their OpenShift
    groups (impersonation does not add Group memberships by itself, so a group-granted cluster-admin would
    otherwise answer no). bindings=True also checks the cluster-admin ClusterRoleBindings (works in the pod).
    """
    if name.startswith("system:"):
        return "system subject", True
    if kind == "user":
        if full and ctx.mode == "local":
            try:
                me = ctx.kube.whoami()
            except KubeError:
                me = ""
            if me and name == me:
                return "that is you (oc whoami)", True
        static = set(STATIC_PROTECTED)
        for key in ("CPD_USERNAME", "OCP_USERNAME", "CONCERT_ADMIN_USERNAME"):
            v = (ctx.env.get(key) or "").strip()
            if v:
                static.add(v)
        if name in static:
            return "protected admin account", False
    if full and ctx.mode == "local":
        try:
            if kind == "user":
                admin = ctx.kube.can_i("*", "*", as_user=name,
                                       as_groups=["system:authenticated"] + user_groups(ctx, name))
            else:
                admin = ctx.kube.can_i("*", "*", as_user="tla-protect-check",
                                       as_groups=["system:authenticated", name])
        except KubeError as e:
            ctx.log("WARN", "could not check whether %s %s is a cluster admin: %s" % (kind, name, e))
            return "%s (%s)" % (CHECK_FAILED, str(e)[:200]), False
        if admin:
            return "holds cluster-admin", False
    if bindings:
        try:
            if admin_by_bindings(ctx, kind, name):
                return "holds cluster-admin", False
        except KubeError as e:
            ctx.log("WARN", "could not list groups / ClusterRoleBindings to check %s %s: %s" % (kind, name, e))
            return "%s (%s)" % (CHECK_FAILED, str(e)[:200]), False
    return None, False


def check_protected(ctx: Context, kind: str, name: str, force: bool, full: bool = True) -> bool:
    """Raises OpError when refused. Returns True when --force overrode a soft protection."""
    reason, hard = protected_reason(ctx, kind, name, full=full)
    if not reason:
        return False
    if hard:
        raise OpError("%s %s is protected (%s); refused even with --force" % (kind, name, reason))
    if not force:
        raise OpError("%s %s is protected (%s); add --force if you really mean it" % (kind, name, reason))
    ctx.log("WARN", "%s %s is protected (%s); going ahead because of --force" % (kind, name, reason))
    return True


# ---------------------------------------------------------------------------------------------------------------
# discovery
# ---------------------------------------------------------------------------------------------------------------
def discover_all(ctx: Context, subject: Dict[str, str]) -> Dict[str, Any]:
    access = {}  # type: Dict[str, Any]
    for a in ctx.adapters:
        if not applies_safe(ctx, a, on_error=False):
            continue
        try:
            access[a.name] = a.discover(ctx, dict(subject))
        except Exception as e:  # noqa: BLE001
            ctx.log("WARN", "%s: could not read what %s %s has: %s" % (a.name, subject["kind"], subject["name"], e))
    return access


# ---------------------------------------------------------------------------------------------------------------
# state machine
# ---------------------------------------------------------------------------------------------------------------
def process_record(ctx: Context, kind: str, name: str, action: Optional[str] = None, force: bool = False,
                   cascade: bool = True, via: Optional[str] = None, checked: bool = False) -> str:
    """Moves one record towards deactivated / deleted. Returns done | pending | skipped | failed.

    action None = whatever is due (sweep). A record in a transitional state always finishes that first.
    via: who started a deactivation ("cascade:<group>"; default "self"), kept in deactivated_via so
    `reactivate <group> --with-members` finds the members its cascade deactivated.
    checked: the caller already ran the full protected-subject check (the cascade does, for all members at once).
    """
    for _attempt in range(SUPERSEDED_RETRIES):
        try:
            return _process_record(ctx, kind, name, action, force, cascade, via, checked)
        except Superseded as e:
            # Another run (the CronJob, deactivate --now, extend) changed the record while this one worked on it:
            # start again from the stored record instead of writing this run's stale copy over it.
            ctx.log("INFO", "%s; reading it again" % e)
        except Exception as e:  # noqa: BLE001 - one record must not stop a sweep
            ctx.log("ERROR", "%s %s: %s: %s" % (kind, name, type(e).__name__, e))
            return "failed"
    ctx.log("WARN", "%s %s kept changing while this run worked on it; left for the next sweep" % (kind, name))
    return "skipped"


SUPERSEDED_RETRIES = 3


def _process_record(ctx, kind, name, action, force, cascade, via=None, checked=False):
    rec = tla_store.get_record(ctx, kind, name)
    all_records = None
    if rec is None:
        ctx.log("ERROR", "no record for %s %s" % (kind, name))
        return "failed"
    st = rec["state"]
    resuming = st in TRANSITIONAL
    if resuming:
        target = TRANSITIONAL[st]
    else:
        target = action or due_action(rec, ctx.now)
        if target is None:
            return "skipped"
        if target == "cascade":
            failures = _cascade(ctx, rec)
            return "pending" if failures else "done"
        if target == "deactivate" and st != "active":
            ctx.log("INFO", "%s is already %s" % (label(rec), st))
            return "skipped"
        if target == "delete" and st not in ("active", "deactivated"):
            ctx.log("INFO", "%s is already %s" % (label(rec), st))
            return "skipped"
    if not checked:
        # Every path (sweep in the pod or locally, --apply-now, the verbs) gets the same check as deactivate/delete
        # --now: cluster-admin bindings always (the pod can list them), whoami and impersonated can-i locally. A
        # forced record skips only the soft part; system:* and yourself stay refused.
        forced = bool(force or rec.get("forced"))
        reason, hard = protected_reason(ctx, kind, name, full=(ctx.mode == "local"), bindings=not forced)
        if reason and reason.startswith(CHECK_FAILED) and not forced:
            ctx.log("ERROR", "%s: %s; not touched, retried at the next sweep" % (label(rec), reason))
            return "failed"
        if reason and (hard or not forced):
            ctx.log("ERROR", "%s is protected (%s); not touched. Remove the record with forget, or set it again "
                             "with --force." % (label(rec), reason))
            return "failed"

    if not resuming:
        names = [a.name for a in acting_adapters(ctx) if applies_safe(ctx, a)]
        # The checks above (protected subjects, applies) take seconds in the pod; the record may have changed
        # meanwhile. The start is written only onto the record as it was read (schedule_fp): otherwise a
        # deactivate --now finished in between would get its snapshot overwritten, or an extend in between undone.
        read_fp = schedule_fp(rec)
        cascade_info = None
        if kind == "group" and rec.get("cascade_members"):
            # Live members plus the ones a deactivation took out of the group: deactivating a member takes them
            # out of it, so at the delete stage the live list no longer names the members the deactivate stage
            # handled. One read of all records serves this and the cascade's look at the other groups.
            all_records = tla_store.list_records(ctx)
            cascade_info = {"action": target, "done": False, "members": group_member_union(
                ctx, name, rec, removed_members_index(ctx, all_records))}

        def start(r: Dict[str, Any]) -> None:
            r["state"] = START_STATE[target]
            r["pending"] = list(names)
            r["last_errors"] = {}
            if target == "deactivate":
                r["snapshot"] = r.get("snapshot") or {}
                r["deactivated_via"] = via or "self"
                if (via or "").startswith("cascade:") and r.get("on_expiry") == "delete" and r.get("expires_at") \
                        and not r.get("delete_at"):
                    # A group's cascade deactivates a member whose own record says "delete at its end date". Once
                    # deactivated, only delete_at / delete_after are read, so keep that end date as the deletion
                    # date.
                    r["delete_at"] = r["expires_at"]
            if cascade_info is not None:
                r["cascade"] = copy.deepcopy(cascade_info)
            tla_store.add_history(r, tla_store.history_entry(ctx, "start-" + target, detail={"adapters": names}))

        guarded_save(ctx, rec, start, fp=read_fp)
        ctx.log("INFO", "%s: %s via %s" % (label(rec), START_STATE[target], ", ".join(names) or "no adapters"))

    if _run_pending(ctx, rec, target):
        return "pending"

    def finish(r: Dict[str, Any]) -> None:
        r["state"] = FINAL_STATE[target]
        r["pending"] = []
        r["last_errors"] = {}
        if target == "deactivate":
            # kept when set: a reactivation taken back (reactivate_record) keeps the original date, so the
            # deletion stage (deactivated_at + delete_after) does not move
            r["deactivated_at"] = r.get("deactivated_at") or tla_time.iso(ctx.now)
        else:
            r["deleted_at"] = tla_time.iso(ctx.now)
        tla_store.add_history(r, tla_store.history_entry(ctx, target, result="ok"))

    guarded_save(ctx, rec, finish, state=START_STATE[target])
    ctx.log("INFO", "%s: %s" % (label(rec), FINAL_STATE[target]))
    if target == "delete" and rec.get("lock_login"):
        try:
            tla_store.held_login_delete(ctx, tla_store.record_cm_name(rec))
        except KubeError as e:
            ctx.log("WARN", "%s: could not drop the held login line: %s" % (label(rec), e))

    failures = 0
    if cascade and kind == "group" and (rec.get("cascade") or {}).get("members"):
        failures = _cascade(ctx, rec, all_records)
    if target == "deactivate" and (
            action == "delete" or ((action is None or (via or "").startswith("cascade:"))
                                   and due_action(rec, ctx.now) == "delete")):
        # a delete asked while a deactivation was half done (delete --now, or a scheduled delete: delete_at now),
        # or a cascade-deactivated member whose own end date (on_expiry delete) has already passed
        return _process_record(ctx, kind, name, "delete", force, cascade, via, True)
    return "pending" if failures else "done"


def _run_pending(ctx: Context, rec: Dict[str, Any], target: str) -> int:
    """Runs every adapter still in pending. Returns the number that failed (they stay pending)."""
    try:
        return _run_pending_adapters(ctx, rec, target, subject_of(rec))
    finally:
        forget_cluster_lists(ctx)  # the adapters may have changed groups and bindings


def _apply_results(ctx: Context, r: Dict[str, Any], target: str, done: Dict[str, Tuple[Any, Any]],
                   errors: Dict[str, Tuple[str, Any]], partial_entry: bool = False) -> None:
    """Merges this run's adapter results into the stored record r, per adapter.

    done: adapter -> (snapshot or _KEEP, discovered access or _KEEP), finished here. errors: adapter -> (message,
    partial snapshot or None). An adapter no longer pending on r was finished by another run first: its stored
    result stays (this run found nothing left to take away, so its own snapshot would be empty)."""
    pending = list(r.get("pending") or [])
    last = dict(r.get("last_errors") or {})
    snapshot = dict(r.get("snapshot") or {})
    snap_changed = False
    for an, (snap, found) in done.items():
        if an not in pending:
            continue
        if snap is not _KEEP:
            snapshot[an] = copy.deepcopy(snap)
            snap_changed = True
        if found is not _KEEP:
            r.setdefault("access", {})[an] = copy.deepcopy(found)
        pending.remove(an)
        last.pop(an, None)
    for an, (msg, partial) in errors.items():
        if an not in pending:
            continue
        last[an] = msg[:500]
        if partial is not None:
            snapshot[an] = copy.deepcopy(partial)
            snap_changed = True
    r["pending"] = pending
    r["last_errors"] = last
    if snap_changed:
        r["snapshot"] = snapshot
    if not partial_entry:
        return
    # One history line per run of failures, not one per sweep: while an adapter keeps failing (Software Hub down
    # for a weekend: ~200 sweeps), the last entry is updated in place, so the 100-entry cap keeps the real audit
    # trail (set, extend, who and from which script).
    hist = r.get("history") or []
    prev = hist[-1] if hist else None
    pd = (prev or {}).get("detail") or {}
    if prev and prev.get("action") == target and prev.get("result") == "partial" and isinstance(pd, dict) \
            and list(pd.get("pending") or []) == pending and sorted(pd.get("errors") or {}) == sorted(last):
        pd = dict(pd, errors=last, repeats=int(pd.get("repeats") or 1) + 1, since=pd.get("since") or prev.get("at"))
        prev.update(at=tla_time.iso(ctx.now), by=ctx.actor, detail=pd)
        r["history"] = hist
    else:
        tla_store.add_history(r, tla_store.history_entry(ctx, target, result="partial",
                                                         detail={"pending": pending, "errors": last}))


def _run_pending_adapters(ctx: Context, rec: Dict[str, Any], target: str, subject: Dict[str, str]) -> int:
    failures = 0
    trans = START_STATE[target]
    unsaved = {}  # type: Dict[str, Tuple[Any, Any]]   # finished, result not stored yet
    errors = {}  # type: Dict[str, Tuple[str, Any]]
    for an in list(rec["pending"]):
        adapter = ctx.adapter(an)
        if adapter is None:
            failures += 1
            msg = "adapter %s is not available here (module missing or broken)" % an
            errors[an] = (msg, None)
            ctx.log("ERROR", "  %s: %s" % (label(rec), msg))
            continue
        try:
            if target == "deactivate":
                found = _KEEP
                try:
                    found = adapter.discover(ctx, dict(subject))
                except Exception as e:  # noqa: BLE001
                    ctx.log("WARN", "  %s: discover failed before deactivating: %s" % (an, e))
                snap = adapter.deactivate(ctx, dict(subject), rec)
                unsaved[an] = (snap if snap is not None else {}, found)
            else:
                adapter.delete(ctx, dict(subject), rec)
                unsaved[an] = (_KEEP, _KEEP)
        except Superseded:
            raise
        except Exception as e:  # noqa: BLE001 - kept pending, retried at the next sweep
            failures += 1
            msg = "%s: %s" % (type(e).__name__, e)
            errors[an] = (msg, getattr(e, "partial_snapshot", None) if target == "deactivate" else None)
            ctx.log("ERROR", "  %s: %s failed: %s (kept pending; retried at the next sweep)" % (an, target, msg))
            continue
        try:
            guarded_save(ctx, rec, lambda r, d=dict(unsaved): _apply_results(ctx, r, target, d, {}), state=trans)
            unsaved.clear()
            ctx.log("INFO", "  %s: %s done" % (an, target))
        except Superseded:
            raise
        except Exception as e:  # noqa: BLE001 - its result is kept in memory and saved with the next write
            failures += 1
            ctx.log("ERROR", "  %s: %s done, but saving the result failed: %s: %s (saved with the next write)"
                    % (an, target, type(e).__name__, e))
    if failures:
        # The results not saved yet go too: when an adapter finished but saving its result failed, the snapshot in
        # memory is the only copy of what it took away (a retry finds nothing left to record).
        guarded_save(ctx, rec, lambda r: _apply_results(ctx, r, target, unsaved, errors, partial_entry=True),
                     state=trans)
    return failures


def reactivated_since(mrec: Optional[Dict[str, Any]], since: Optional[datetime]) -> Optional[datetime]:
    """When an active member record was last reactivated, if that was at or after `since` (the group's
    deactivation); else None."""
    if mrec is None or since is None or mrec.get("state") != "active":
        return None
    for h in reversed(mrec.get("history") or []):
        if h.get("action") == "reactivate" and h.get("result") == "ok":
            when = tla_time.maybe_iso(h.get("at"))
            return when if when is not None and when >= since else None
    return None


def _cascade(ctx: Context, grec: Dict[str, Any], records: Optional[List[Dict[str, Any]]] = None) -> int:
    """Gives each member whose only managed group is this one the group's action (contract §C).

    records: every record, read just before (saves a list); None reads them here."""
    casc = dict(grec.get("cascade") or {})
    target = casc.get("action") or ("delete" if grec.get("state") == "deleted" else "deactivate")
    members = list(casc.get("members") or [])
    gname = grec["subject"]["name"]
    group_deactivated = tla_time.maybe_iso(grec.get("deactivated_at"))
    failures = 0
    others = {}  # type: Dict[str, set]
    removed = None  # type: Optional[Dict[str, set]]
    if records is None:
        records = tla_store.list_records(ctx)
    for g in records:
        if g["subject"]["kind"] != "group":
            continue
        oname = g["subject"]["name"]
        # Only an active group still gives access. A deactivated one keeps its members but not its grants, so
        # it must not shield them (two expired groups sharing a member would otherwise each defer to the other).
        if oname == gname or g.get("state") != "active":
            continue
        live = ctx.group_members(oname)
        if removed is None:
            removed = removed_members_index(ctx, records)
        # plus the members a deactivation took out of it (their own end date, another cascade): reactivating them
        # puts them back in this still-active group, so they must not be deleted as if this were their only group
        others[oname] = set(live if live is not None else recorded_members(g)) | set(removed.get(oname) or ())
    n = len(members)
    # Members were never checked when the group got its record: full check here (yourself and cluster-admins, also
    # through a group binding). The group's --force never extends to its members. All members are checked before
    # any is touched: acting on one member changes only that member's own groups and bindings, so the answers stay
    # right, and the cluster-wide lists behind the check are read once instead of again after every member.
    reasons = {}  # type: Dict[str, Optional[str]]
    for m in members:
        if not any(m in ms for ms in others.values()):
            reasons[m] = protected_reason(ctx, "user", m, full=(ctx.mode == "local"), bindings=True)[0]
    for i, m in enumerate(members, 1):
        shared = sorted(g for g, ms in others.items() if m in ms)
        if shared:
            progress(i, n, "user " + m, "kept (also in managed group %s)" % ", ".join(shared))
            continue
        reason = reasons.get(m)
        if reason and reason.startswith(CHECK_FAILED):
            failures += 1                                   # fail closed: not touched, the cascade is retried
            progress(i, n, "user " + m, "not touched (%s); retried at the next sweep" % reason)
            continue
        if reason:
            progress(i, n, "user " + m, "skipped (protected: %s)" % reason)
            continue
        mrec = tla_store.get_record(ctx, "user", m)
        back = reactivated_since(mrec, group_deactivated) if target == "delete" else None
        if back is not None:
            # Reactivating a member the group's cascade deactivated puts them back into the (deactivated) group, so
            # the live group names them again at its delete stage. They were brought back on purpose, with their
            # own end date: the group's delete is not theirs.
            progress(i, n, "user " + m, "kept (reactivated %s, after the group was deactivated; its own end date "
                                        "applies)" % tla_time.format_local(back, ctx.tz))
            continue
        if mrec is None:
            if ctx.dry_run:
                progress(i, n, "user " + m, "would get a record and be %s" % FINAL_STATE[target])
                continue
            mrec = tla_store.new_record("user", m, ctx.now, ctx.actor, script="cascade:" + gname,
                                        template=(grec.get("source") or {}).get("template"))
            mrec["on_expiry"] = target
            tla_store.add_history(mrec, tla_store.history_entry(ctx, "set", detail={"cascade_from": gname}))
            try:
                tla_store.create_record(ctx, mrec)
            except AlreadyExists:
                pass
            except KubeError as e:
                failures += 1
                progress(i, n, "user " + m, "could not create its record: %s" % e)
                continue
        res = process_record(ctx, "user", m, action=target, cascade=False, via="cascade:" + gname, checked=True)
        progress(i, n, "user " + m, {"done": FINAL_STATE[target], "skipped": "nothing to do"}.get(res, res))
        if res in ("pending", "failed"):
            failures += 1
    if not failures:
        casc["done"] = True
        grec["cascade"] = casc
        tla_store.persist(ctx, grec, ["cascade"])
    return failures


def reactivate_record(ctx: Context, kind: str, name: str, new_expires: Any = _KEEP) -> int:
    """Replays the snapshot through each adapter (local only). Returns an exit code (0, 3)."""
    if ctx.mode == "pod":
        raise LocalOnly("reactivate runs locally only")
    rec = tla_store.get_record(ctx, kind, name)
    if rec is None:
        raise OpError("no record for %s %s" % (kind, name))
    st = rec["state"]
    if st != "deactivated":
        raise OpError("%s is %s; only a deactivated subject can be reactivated" % (label(rec), st))
    old_exp = rec.get("expires_at")
    if new_expires is _KEEP:
        exp = tla_time.maybe_iso(old_exp)
        if exp is not None and exp <= ctx.now + sweep_interval(ctx):
            raise OpError("%s: its end date %s has passed; give a new one with --expires-in D, --expires-on DATE "
                          "or --no-expiry" % (label(rec), tla_time.format_local(exp, ctx.tz)))
        new_iso = old_exp
    else:
        new_iso = tla_time.iso(new_expires)
    failures = 0
    failed = []  # type: List[str]
    restored = []  # type: List[str]
    subject = subject_of(rec)
    try:
        for a in acting_adapters(ctx):
            if a.name not in (rec.get("snapshot") or {}):
                continue
            try:
                a.reactivate(ctx, dict(subject), (rec.get("snapshot") or {})[a.name], rec)
            except Exception as e:  # noqa: BLE001
                failures += 1
                failed.append(a.name)
                ctx.log("ERROR", "  %s: reactivate failed: %s: %s" % (a.name, type(e).__name__, e))
                continue
            finally:
                forget_cluster_lists(ctx)
            restored.append(a.name)

            def drop(r: Dict[str, Any], an: str = a.name) -> None:
                snap = dict(r.get("snapshot") or {})
                snap.pop(an, None)
                r["snapshot"] = snap

            # only onto a record that is still deactivated: a sweep may have started deleting it meanwhile
            guarded_save(ctx, rec, drop, state="deactivated")
            ctx.log("INFO", "  %s: access restored" % a.name)
        left = [k for k in (rec.get("snapshot") or {}) if ctx.adapter(k) is None]
        for k in left:
            failures += 1
            failed.append(k)
            ctx.log("ERROR", "  %s: adapter not available; its part of the access can't be restored" % k)
        if failures:
            return _undo_partial_reactivate(ctx, rec, restored, failed)

        def finish(r: Dict[str, Any]) -> None:
            r.update({"state": "active", "snapshot": None, "pending": [], "deactivated_at": None, "last_errors": {},
                      "expires_at": new_iso, "delete_at": None, "deactivated_via": None})
            tla_store.add_history(r, tla_store.history_entry(ctx, "reactivate", old=old_exp, new=new_iso))

        guarded_save(ctx, rec, finish, state="deactivated")
    except Superseded as e:
        raise OpError("%s; reactivate stopped (access restored so far: %s). Check it with show %s"
                      % (e, ", ".join(restored) or "none", name))
    if rec.get("lock_login"):
        try:
            tla_store.held_login_delete(ctx, tla_store.record_cm_name(rec))
        except KubeError as e:
            ctx.log("WARN", "%s: could not drop the held login line: %s" % (label(rec), e))
    ctx.log("INFO", "%s: reactivated; ends %s" % (label(rec), _end_text(ctx, new_iso)))
    return EXIT_OK


def _undo_partial_reactivate(ctx: Context, rec: Dict[str, Any], restored: List[str], failed: List[str]) -> int:
    """A reactivation that only got part of the way: takes back what it restored (exit 3).

    Left as it was, the record would say deactivated while the restored access (OpenShift groups, bindings, the
    held login) is back with no end date and no snapshot: due_action ignores the end date of a deactivated record,
    deactivate answers "already deactivated", and the guard tells the hooks there is no access. So the adapters
    that restored access go back into pending under state deactivating and are run again now; what fails here
    stays pending for the sweep. Either way the record keeps telling the truth, and its original deactivation date
    (and so its deletion date) is kept. The new end date is not stored: the subject is not reactivated."""
    name = rec["subject"]["name"]
    if not restored:
        tla_store.persist(ctx, rec, [], [tla_store.history_entry(ctx, "reactivate", result="partial",
                                                                 detail={"failed": sorted(failed)})])
        ctx.log("ERROR", "%s: not reactivated (%s failed); nothing was given back. Run reactivate again when %s "
                         "works" % (label(rec), ", ".join(failed), " and ".join(failed)))
        return EXIT_PARTIAL

    def back_to_deactivating(r: Dict[str, Any]) -> None:
        r["state"] = "deactivating"
        r["pending"] = [a for a in restored]
        r["last_errors"] = {}
        tla_store.add_history(r, tla_store.history_entry(
            ctx, "reactivate", result="partial", detail={"failed": sorted(failed), "taken_back": list(restored)}))

    guarded_save(ctx, rec, back_to_deactivating, state="deactivated")
    ctx.log("WARN", "%s: %s failed, so the access given back by %s is taken away again (the record stays "
                    "deactivated and matches what the subject has)" % (label(rec), ", ".join(failed),
                                                                        ", ".join(restored)))
    res = process_record(ctx, rec["subject"]["kind"], name, action="deactivate", cascade=False, checked=True)
    if res == "done":
        ctx.log("ERROR", "%s: not reactivated; run reactivate again when %s works" % (label(rec), " and ".join(failed)))
    else:
        ctx.log("ERROR", "%s: not reactivated, and taking back %s did not finish (%s); the sweep retries it. Run "
                         "reactivate again once it is deactivated and %s works" % (
                             label(rec), ", ".join(restored), res, " and ".join(failed)))
    return EXIT_PARTIAL


def _end_text(ctx: Context, iso_value: Optional[str]) -> str:
    dt = tla_time.maybe_iso(iso_value)
    if dt is None:
        return "never (no expiry)"
    return "%s (%s, %s)" % (tla_time.format_local(dt, ctx.tz), tla_time.tz_label(ctx.tz),
                            tla_time.relative(dt, ctx.now))


def purge_tombstones(ctx: Context, records: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Removes deleted records older than TLA_TOMBSTONE_DAYS. Returns the records removed.

    Kept while unfinished work hangs on one: a group whose member cascade is not done (only its record knows which
    members are left) or anything still pending. The local copy stays (the hooks' block on re-creating the user)."""
    try:
        days = int((ctx.env.get("TLA_TOMBSTONE_DAYS") or "").strip() or DEFAULT_TOMBSTONE_DAYS)
    except ValueError:
        days = DEFAULT_TOMBSTONE_DAYS
    purged = []  # type: List[Dict[str, Any]]
    for r in records:
        if r.get("state") != "deleted":
            continue
        at = tla_time.maybe_iso(r.get("deleted_at"))
        if at is None or ctx.now - at < timedelta(days=days):
            continue
        casc = r.get("cascade") or {}
        if (casc.get("members") and not casc.get("done")) or r.get("pending"):
            ctx.log("WARN", "%s: deleted %d+ days ago, but its record is kept: %s" % (
                label(r), days, "its member cascade is not finished" if casc.get("members") and not casc.get("done")
                else "pending: " + ", ".join(r.get("pending") or [])))
            continue
        tla_store.delete_record(ctx, r["subject"]["kind"], r["subject"]["name"], keep_mirror=True)
        if r.get("lock_login"):
            try:
                tla_store.held_login_delete(ctx, tla_store.record_cm_name(r))
            except KubeError:
                pass
        purged.append(r)
        ctx.log("INFO", "%s: deleted %d+ days ago; record removed" % (label(r), days))
    return purged


def sweep(ctx: Context) -> int:
    ctx.adapters  # loads the registry, which fills REGISTRY_ERRORS
    if REGISTRY_ERRORS and ctx._adapters is None:
        for mod, err in sorted(REGISTRY_ERRORS.items()):
            ctx.log("ERROR", "adapter module %s failed to load: %s" % (mod, err))
        ctx.log("ERROR", "sweep refused: it would skip that product and mark subjects done without it")
        return EXIT_ERROR
    records = tla_store.list_records(ctx)
    gone = set((r["subject"]["kind"], r["subject"]["name"]) for r in purge_tombstones(ctx, records))
    records = [r for r in records if (r["subject"]["kind"], r["subject"]["name"]) not in gone]
    due = [(r, due_action(r, ctx.now)) for r in records]
    due = [(r, a) for r, a in due if a]
    due.sort(key=lambda ra: (ra[0]["subject"]["kind"] != "group", ra[0]["subject"]["name"]))
    if not due:
        ctx.log("INFO", "sweep: nothing due (%d record(s), now %s)" % (len(records), tla_time.iso(ctx.now)))
        return EXIT_OK
    ctx.log("INFO", "sweep: %d of %d record(s) due%s" % (len(due), len(records),
                                                         " (dry run: nothing is changed)" if ctx.dry_run else ""))
    results = {}  # type: Dict[str, int]
    for i, (r, act) in enumerate(due, 1):
        progress(i, len(due), r, act)
        res = process_record(ctx, r["subject"]["kind"], r["subject"]["name"])
        results[res] = results.get(res, 0) + 1
    ctx.log("INFO", "sweep: " + ", ".join("%s %d" % kv for kv in sorted(results.items())))
    return EXIT_PARTIAL if results.get("pending") or results.get("failed") else EXIT_OK


# ---------------------------------------------------------------------------------------------------------------
# selectors (plan §7.1)
# ---------------------------------------------------------------------------------------------------------------
def _has_selector(args: Any) -> bool:
    return bool(args.names or isinstance(args.user, str) or isinstance(args.group, str) or args.template)


def resolve_selection(ctx: Context, args: Any) -> Tuple[List[Dict[str, Any]], List[Tuple[Optional[str], str]]]:
    """Returns (records, missing [(kind or None, name)]). Raises UsageError / OpError for bad selections."""
    if args.user is True and args.group is True:
        raise UsageError("--user and --group without names can't be combined")
    forced_kind = "user" if args.user is True else ("group" if args.group is True else None)
    names = split_names(args.names)
    user_names = split_names([args.user]) if isinstance(args.user, str) else []
    group_names = split_names([args.group]) if isinstance(args.group, str) else []
    if args.with_members and not (group_names or (forced_kind == "group" and names)):
        raise UsageError("--with-members needs --group G")
    picked = []  # type: List[Dict[str, Any]]
    seen = set()
    missing = []  # type: List[Tuple[Optional[str], str]]

    def add(r: Dict[str, Any]) -> None:
        key = (r["subject"]["kind"], r["subject"]["name"])
        if key not in seen:
            seen.add(key)
            picked.append(r)

    for n in names:
        found = tla_store.find_records(ctx, n, forced_kind)
        if not found:
            missing.append((forced_kind, n))
        elif len(found) > 1:
            raise UsageError("%s is both a user and a group; add --user or --group" % n)
        else:
            add(found[0])
    for n in user_names:
        r = tla_store.get_record(ctx, "user", n)
        add(r) if r else missing.append(("user", n))
    groups = group_names + ([n for n in names if forced_kind == "group"] if args.with_members else [])
    for g in group_names:
        r = tla_store.get_record(ctx, "group", g)
        add(r) if r else missing.append(("group", g))
    if args.with_members:
        removed = removed_members_index(ctx)
        for g in groups:
            grec = tla_store.get_record(ctx, "group", g)
            # live members plus the ones a deactivation took out of the group (no longer in the live group)
            for m in group_member_union(ctx, g, grec, removed):
                r = tla_store.get_record(ctx, "user", m)
                if r is None:
                    ctx.log("WARN", "member %s of group %s has no record; skipped (give it one with "
                                    "set_access_expiry.sh %s --in D)" % (m, g, m))
                    continue
                add(r)
    all_records = None
    if args.template:
        all_records = tla_store.list_records(ctx)
        hits = [r for r in all_records if (r.get("source") or {}).get("template") == args.template]
        if not hits:
            raise OpError("no records come from template %s" % args.template)
        hits.sort(key=lambda r: (r["subject"]["kind"] != "group", r["subject"]["name"]))
        for r in hits:
            add(r)
    within = tla_time.parse_duration(args.expiring_within, allow_negative=False) if args.expiring_within else None
    if not _has_selector(args):
        if not (within or args.state or args.all):
            raise UsageError("say who: names, --user, --group, --template, --expiring-within, --state or --all")
        picked = list(all_records if all_records is not None else tla_store.list_records(ctx))
        picked.sort(key=lambda r: (r["subject"]["kind"] != "group", r["subject"]["name"]))
    if args.state:
        picked = [r for r in picked if r.get("state") == args.state]
    if within is not None:
        limit = ctx.now + within
        picked = [r for r in picked if (next_event(r)[0] is not None and next_event(r)[0] <= limit)]
    return picked, missing


def _missing_error(missing: List[Tuple[Optional[str], str]]) -> str:
    names = ", ".join(n for _k, n in missing)
    return ("no record for %s; only set creates records: set_access_expiry.sh %s --in 14d "
            "(or manage_time_limited_access.sh set user|group NAME ...)" % (names, missing[0][1]))


def _only_all(args: Any) -> bool:
    return bool(args.all and not _has_selector(args) and not args.expiring_within and not args.state)


# ---------------------------------------------------------------------------------------------------------------
# duration verbs: extend, shorten, set-expiry, remove-expiry
# ---------------------------------------------------------------------------------------------------------------
def _amount(args: Any, verb: str) -> Tuple[timedelta, int]:
    """(amount, calendar days in it). The days and weeks move a date by calendar days (shift_end), the rest
    (hours, minutes) by a fixed span."""
    given = [("days", args.days), ("weeks", args.weeks), ("hours", args.hours), ("by", args.by)]
    given = [(k, v) for k, v in given if v is not None]
    if len(given) != 1:
        raise UsageError("give exactly one of --days N, --weeks N, --hours N or --by D")
    k, v = given[0]
    if k == "by":
        try:
            amount = tla_time.parse_duration(v, allow_negative=True)
        except ValueError as e:
            raise UsageError(str(e))
        cal = tla_time.calendar_days(v)
    else:
        amount = timedelta(**{k: int(v)})
        cal = {"days": 1, "weeks": 7}.get(k, 0) * int(v)
    if amount.total_seconds() == 0:
        raise UsageError("the amount is zero; nothing to change")
    if verb == "extend" and amount.total_seconds() < 0:
        raise UsageError("extend takes a positive amount (got %s); to take time off use shorten"
                         % human(amount, signed=True))
    if verb == "shorten":
        amount, cal = -abs(amount), -abs(cal)
    return amount, cal


def shift_end(ctx: Context, base: datetime, amount: timedelta, cal_days: int = 0) -> datetime:
    """base + amount, with the amount's whole days counted on the calendar of the display zone (--tz, else local):
    an end of day (23:59 local, from a date-only --expires-on) stays at 23:59 across a DST change (plan D6)."""
    return tla_time.add_days_local(base, cal_days, ctx.tz) + (amount - timedelta(days=cal_days))


def _new_change(rec: Dict[str, Any]) -> Dict[str, Any]:
    return {"rec": rec, "stage": "expiry", "old": None, "new": None, "fields": {}, "error": None,
            "confirm": False, "reactivate": False, "change": "-", "warn": None}


def _blocked(rec: Dict[str, Any]) -> Optional[str]:
    st = rec.get("state")
    if st in TRANSITIONAL or rec.get("pending"):
        return "a %s is in progress (pending: %s); let the sweep finish it first" % (
            TRANSITIONAL.get(st, "change"), ", ".join(rec.get("pending") or []) or "-")
    if st == "deleted":
        return "is deleted"
    return None


def _check_limits(ctx: Context, ch: Dict[str, Any], force: bool) -> None:
    new = ch["new"]
    if new is None:
        return
    if new <= ctx.now + sweep_interval(ctx):
        ch["confirm"] = True
    old = ch.get("old")
    if ch["stage"] == "expiry" and not (old is not None and new <= old):  # moving an end date closer is always ok
        cap = env_duration(ctx, "TLA_MAX_DURATION", None)
        if cap is not None and new - ctx.now > cap and not force:
            ch["error"] = ("the new end %s is more than TLA_MAX_DURATION (%s) from now; add --force to allow it"
                           % (tla_time.format_local(new, ctx.tz), human(cap)))


def plan_shift(ctx: Context, rec: Dict[str, Any], amount: timedelta, verb: str, stage: Optional[str],
               from_now: bool, reactivate: bool, force: bool, cal_days: int = 0) -> Dict[str, Any]:
    ch = _new_change(rec)
    ch["change"] = human(amount, signed=True)
    blocked = _blocked(rec)
    if blocked:
        ch["error"] = blocked
        return ch
    st = rec["state"]
    now = ctx.now
    stage = stage or ("expiry" if st == "active" or (st == "deactivated" and reactivate) else "delete")
    ch["stage"] = stage
    if stage == "expiry":
        if st == "deactivated" and not reactivate:
            ch["error"] = ("is deactivated, so its end date is behind it. Add --reactivate to give access back, or "
                           "--stage delete to move the deletion date")
            return ch
        old = tla_time.maybe_iso(rec.get("expires_at"))
        if from_now or st == "deactivated":
            base = now
        elif old is None:
            ch["error"] = "has no end date (no expiry); set one with set_access_expiry.sh or add --from-now"
            return ch
        elif old < now and amount.total_seconds() > 0:
            base = now
            ch["warn"] = "its end date %s has already passed (the sweep has not run yet); counting from now" % (
                tla_time.format_local(old, ctx.tz))
        else:
            base = old
        new = shift_end(ctx, base, amount, cal_days)
        ch.update(old=old, new=new, fields={"expires_at": tla_time.iso(new)}, reactivate=(st == "deactivated"))
    else:
        if st == "active":
            exp = tla_time.maybe_iso(rec.get("expires_at"))
            if rec.get("on_expiry") == "delete" or not rec.get("delete_after") or exp is None:
                ch["error"] = ("has no deletion stage to move (on expiry: %s); set one with "
                               "set_access_expiry.sh --delete-after D" % describe_action(rec, ctx.tz))
                return ch
            old = exp + tla_time.parse_duration(rec["delete_after"])
            new = shift_end(ctx, now if from_now else old, amount, cal_days)
            if new < exp:
                ch["error"] = "the deletion date would fall before the end date %s" % tla_time.format_local(exp, ctx.tz)
                return ch
            ch.update(old=old, new=new, fields={"delete_after": tla_time.format_duration(new - exp)})
        else:
            old = delete_due_at(rec)
            if old is None and not from_now:
                ch["error"] = ("is deactivated with no deletion date; set one with set_access_expiry.sh %s "
                               "--delete-after D" % rec["subject"]["name"])
                return ch
            base = now if (from_now or old is None) else old
            if base < now and amount.total_seconds() > 0:
                ch["warn"] = "its deletion date has already passed (the sweep has not run yet); counting from now"
                base = now
            new = shift_end(ctx, base, amount, cal_days)
            # the date itself (delete_at), not a delay recomputed from deactivated_at (contract §C sweep)
            ch.update(old=old, new=new, fields={"delete_at": tla_time.iso(new)})
    _check_limits(ctx, ch, force)
    return ch


def plan_set_expiry(ctx: Context, rec: Dict[str, Any], new_end: Optional[datetime], on_expiry: Optional[str],
                    delete_after: Any, force: bool, stage: Optional[str] = None) -> Dict[str, Any]:
    """stage None: an active subject gets a new end date, a deactivated one a new deletion date. stage "expiry" /
    "delete" forces the choice, as for extend/shorten: the deletion date of an active subject is kept relative to
    its end date (delete_after); a deactivated subject has no end date ahead of it (reactivate gives one)."""
    ch = _new_change(rec)
    blocked = _blocked(rec)
    if blocked:
        ch["error"] = blocked
        return ch
    st = rec["state"]
    if new_end is not None:
        stage = stage or ("expiry" if st == "active" else "delete")
        if stage == "expiry":
            if st != "active":
                ch["error"] = ("is deactivated, so its end date is behind it. Give access back with reactivate %s "
                               "--expires-on DATE (or extend --reactivate), or use --stage delete to set the "
                               "deletion date" % rec["subject"]["name"])
                return ch
            old = tla_time.maybe_iso(rec.get("expires_at"))
            ch.update(stage="expiry", old=old, new=new_end, fields={"expires_at": tla_time.iso(new_end)})
        elif st == "active":
            if delete_after is not _KEEP:
                ch["error"] = "--stage delete with a date sets the deletion delay itself; leave out --delete-after"
                return ch
            exp = tla_time.maybe_iso(rec.get("expires_at"))
            if (on_expiry or rec.get("on_expiry")) == "delete":
                ch["error"] = ("is deleted at its end date (on expiry: delete), so there is no separate deletion "
                               "date; add --on-expiry deactivate to have one")
                return ch
            if exp is None:
                ch["error"] = "has no end date (no expiry), so no deletion date can follow it; set the end date first"
                return ch
            if new_end < exp:
                ch["error"] = "the deletion date would fall before the end date %s" % tla_time.format_local(
                    exp, ctx.tz)
                return ch
            old = None
            if rec.get("delete_after") and rec.get("on_expiry") != "delete":
                try:
                    old = exp + tla_time.parse_duration(rec["delete_after"])
                except ValueError:
                    old = None
            # relative to the end date, so moving the end date later moves the deletion with it
            ch.update(stage="delete", old=old, new=new_end,
                      fields={"delete_after": tla_time.format_duration(new_end - exp), "delete_at": None})
        else:
            if delete_after is not _KEEP:
                ch["error"] = "is deactivated: give either a date (its deletion date) or --delete-after, not both"
                return ch
            ch.update(stage="delete", old=delete_due_at(rec), new=new_end,
                      fields={"delete_at": tla_time.iso(new_end)})
        if ch["old"] is not None:
            ch["change"] = human(new_end - ch["old"], signed=True)
        else:
            ch["change"] = "set"
        _check_limits(ctx, ch, force)
    elif st == "active":
        current = tla_time.maybe_iso(rec.get("expires_at"))
        ch.update(old=current, new=current)
    if on_expiry:
        ch["fields"]["on_expiry"] = on_expiry
    if delete_after is not _KEEP:
        # the relative setting: it replaces a deletion date set directly
        ch["fields"]["delete_after"] = delete_after
        ch["fields"]["delete_at"] = None
        if st == "deactivated":
            ch["stage"] = "delete"
            ch["old"] = delete_due_at(rec)
            probe = dict(rec, delete_after=delete_after, delete_at=None)
            ch["new"] = delete_due_at(probe)
            if ch["new"] is not None and ch["new"] <= ctx.now + sweep_interval(ctx):
                ch["confirm"] = True
        if ch["change"] == "-":
            ch["change"] = ("delete +%s" % tla_time.human_duration_text(delete_after)) if delete_after \
                else "no deletion"
    if on_expiry and ch["change"] == "-":
        ch["change"] = "on expiry: %s" % on_expiry
    if not ch["fields"]:
        ch["error"] = "nothing to change"
    return ch


def plan_remove_expiry(ctx: Context, rec: Dict[str, Any]) -> Dict[str, Any]:
    ch = _new_change(rec)
    blocked = _blocked(rec)
    if blocked:
        ch["error"] = blocked
        return ch
    if rec["state"] == "active":
        ch.update(old=tla_time.maybe_iso(rec.get("expires_at")), fields={"expires_at": None}, change="no expiry")
    else:
        ch.update(stage="delete", old=delete_due_at(rec), fields={"delete_after": None, "delete_at": None},
                  change="no deletion")
    return ch


def print_change_table(ctx: Context, changes: List[Dict[str, Any]]) -> None:
    zone = tla_time.tz_label(ctx.tz)
    rows = []
    for ch in changes:
        rec = ch["rec"]
        after = dict(rec, **ch["fields"])
        if ch["reactivate"]:
            after["state"] = "active"
        none_text = "no expiry" if ch["stage"] == "expiry" else "no deletion"
        change = ch["change"] + (" (deletion)" if ch["stage"] == "delete" and ch["change"][:1] in "+-" else "")
        rows.append([rec["subject"]["name"], rec["subject"]["kind"], rec["state"],
                     tla_time.format_local(ch["old"], ctx.tz, none_text),
                     tla_time.format_local(ch["new"], ctx.tz, none_text), change,
                     describe_action(after, ctx.tz) + (" + reactivate" if ch["reactivate"] else "")])
    table(["SUBJECT", "KIND", "STATE", "OLD END (%s)" % zone, "NEW END (%s)" % zone, "CHANGE", "ON EXPIRY"], rows)


def run_changes(ctx: Context, args: Any, verb: str, changes: List[Dict[str, Any]], extra_errors: int = 0) -> int:
    """Prints the table, asks where needed, applies, and optionally runs due actions now."""
    errors = extra_errors
    for ch in changes:
        if ch["error"]:
            errors += 1
            ctx.log("ERROR", "%s: %s" % (label(ch["rec"]), ch["error"]))
    valid = [ch for ch in changes if not ch["error"]]
    if not valid:
        return EXIT_ERROR if errors or changes else EXIT_OK
    for ch in valid:
        if ch["warn"]:
            ctx.log("WARN", "%s: %s" % (label(ch["rec"]), ch["warn"]))
    print_change_table(ctx, valid)
    if ctx.dry_run:
        ctx.log("INFO", "[DRY-RUN] nothing changed")
        return EXIT_ERROR if errors else EXIT_OK
    if _only_all(args) and not confirm(ctx, args, "Change all %d selected record(s)?" % len(valid)):
        ctx.log("ERROR", "--all on its own needs confirmation; add --yes")
        return EXIT_ERROR
    soon = [ch for ch in valid if ch["confirm"]]
    if soon and not confirm(ctx, args, "%d new date(s) are in the past or before the next sweep (%s); they act at "
                                       "the next sweep%s. Continue?" % (
                                           len(soon), human(sweep_interval(ctx)),
                                           " (or now, with --apply-now)" if not getattr(args, "apply_now", False)
                                           else "")):
        ctx.log("ERROR", "%s would end in the past or within one sweep interval; add --yes to confirm"
                % ", ".join(label(ch["rec"]) for ch in soon))
        return EXIT_ERROR
    script = ctx.env.get("TLA_SOURCE_SCRIPT") or None
    partial = False
    n = len(valid)
    for i, ch in enumerate(valid, 1):
        rec = ch["rec"]
        kind, name = rec["subject"]["kind"], rec["subject"]["name"]
        try:
            if ch["reactivate"]:
                rc = reactivate_record(ctx, kind, name, new_expires=ch["new"])
                partial = partial or rc == EXIT_PARTIAL
                progress(i, n, rec, "reactivated, ends %s" % tla_time.format_local(ch["new"], ctx.tz)
                         if rc == EXIT_OK else "reactivation incomplete; dates unchanged")
                continue
            old_iso, new_iso = tla_time.iso(ch["old"]), tla_time.iso(ch["new"])
            detail = {"change": ch["change"], "stage": ch["stage"], "script": script}
            entry = tla_store.history_entry(ctx, verb, old=old_iso, new=new_iso, detail=detail)

            def fn(r, fields=ch["fields"], entry=entry, expect=schedule_fp(rec)):
                # Planned from the record as read (maybe before a confirmation prompt): written only onto that.
                # A sweep that deactivated it meanwhile, or another change, makes this change wrong.
                if schedule_fp(r) != expect:
                    raise Superseded("changed since it was read (now %s, ends %s, deletion %s)" % (
                        r.get("state"), r.get("expires_at") or "never", r.get("delete_at") or "-"))
                r.update(copy.deepcopy(fields))
                tla_store.add_history(r, entry)

            tla_store.mutate(ctx, kind, name, fn)
            what = "%s end %s -> %s (%s)" % ("deletion" if ch["stage"] == "delete" else "access",
                                             tla_time.format_local(ch["old"], ctx.tz, "none"),
                                             tla_time.format_local(ch["new"], ctx.tz, "none"), ch["change"])
            progress(i, n, rec, what)
        except Superseded as e:
            errors += 1
            progress(i, n, rec, "not changed: %s; look at it again (show %s) and repeat if still wanted"
                     % (e, name))
        except (KubeError, tla_store.RecordError, OpError) as e:
            errors += 1
            progress(i, n, rec, "failed: %s" % e)
    if any(ch["new"] is not None and not ch["reactivate"] for ch in valid):
        warn_watcher(ctx)
    if getattr(args, "apply_now", False):
        for ch in valid:
            if ch["new"] is not None and ch["new"] <= ctx.now:
                s = ch["rec"]["subject"]
                res = process_record(ctx, s["kind"], s["name"])
                partial = partial or res in ("pending", "failed")
    if errors:
        return EXIT_ERROR
    return EXIT_PARTIAL if partial else EXIT_OK


def cmd_shift(ctx: Context, args: Any) -> int:
    verb = args.verb
    amount, cal_days = _amount(args, verb)
    if args.reactivate and verb != "extend":
        raise UsageError("--reactivate goes with extend")
    records, missing = resolve_selection(ctx, args)
    if missing:
        ctx.log("ERROR", _missing_error(missing))
    if not records:
        if not missing:
            ctx.log("ERROR", "nothing selected")
        return EXIT_ERROR
    changes = [plan_shift(ctx, r, amount, verb, args.stage, args.from_now, args.reactivate, args.force,
                          cal_days=cal_days) for r in records]
    return run_changes(ctx, args, verb, changes, extra_errors=len(missing))


def cmd_set_expiry(ctx: Context, args: Any) -> int:
    if args.on and args.in_:
        raise UsageError("give --on DATE or --in D, not both")
    new_end = None
    try:
        if args.on:
            new_end = tla_time.parse_end(args.on, ctx.tz)
        elif args.in_:
            new_end = ctx.now + tla_time.parse_duration(args.in_, allow_negative=False)
        delete_after = _KEEP if args.delete_after is None else _parse_delete_after(args.delete_after)
    except ValueError as e:
        raise UsageError(str(e))
    if new_end is None and not args.on_expiry and delete_after is _KEEP:
        raise UsageError("give --on DATE, --in D, --on-expiry or --delete-after")
    if args.stage and new_end is None:
        raise UsageError("--stage goes with a date: --on DATE or --in D")
    if args.stage == "delete" and delete_after is not _KEEP:
        raise UsageError("--stage delete with a date sets the deletion date; leave out --delete-after")
    records, missing = resolve_selection(ctx, args)
    if missing:
        if len(missing) == 1 and not records and not args.template and not args.with_members:
            kind, name = missing[0]
            if args.stage == "delete":
                ctx.log("ERROR", "no record for %s; --stage delete moves the deletion date of an existing record "
                                 "(set its end date first)" % name)
                return EXIT_ERROR
            return do_set(ctx, args, kind or _kind_of_new_subject(ctx, name), name,
                          new_end if new_end is not None else _KEEP, args.on_expiry, delete_after)
        ctx.log("ERROR", "no record for %s; set-expiry creates a record only for a single name"
                % ", ".join(n for _k, n in missing))
        return EXIT_ERROR
    if not records:
        ctx.log("ERROR", "nothing selected")
        return EXIT_ERROR
    changes = [plan_set_expiry(ctx, r, new_end, args.on_expiry, delete_after, args.force, stage=args.stage)
               for r in records]
    return run_changes(ctx, args, "set-expiry", changes)


def _kind_of_new_subject(ctx: Context, name: str) -> str:
    """user or group for a name given without --user / --group that has no record yet: what OpenShift has.

    A group name taken for a user would get a user record: the sweep would then 'deactivate' a user that does not
    exist and leave the group's bindings in place. Both or neither: user, except that both is refused (ambiguous).
    """
    try:
        is_group = ctx.kube.get("group.user.openshift.io", name) is not None
        is_user = ctx.kube.get("user.user.openshift.io", name) is not None
    except KubeError as e:
        raise OpError("could not tell whether %s is a user or a group (%s); add --user or --group" % (name, e))
    if is_group and is_user:
        raise UsageError("%s is both a user and a group in OpenShift; add --user or --group" % name)
    if is_group:
        ctx.log("INFO", "%s is an OpenShift group; tracking it as a group (add --user if you meant a user)" % name)
        return "group"
    return "user"


def cmd_remove_expiry(ctx: Context, args: Any) -> int:
    records, missing = resolve_selection(ctx, args)
    if missing:
        ctx.log("ERROR", _missing_error(missing))
    if not records:
        return EXIT_ERROR
    return run_changes(ctx, args, "remove-expiry", [plan_remove_expiry(ctx, r) for r in records],
                       extra_errors=len(missing))


def _parse_delete_after(value: str) -> Optional[str]:
    if str(value).strip().lower() in ("none", "never", "off", "0", ""):
        return None
    return tla_time.format_duration(tla_time.parse_duration(value, allow_negative=False))


# ---------------------------------------------------------------------------------------------------------------
# set
# ---------------------------------------------------------------------------------------------------------------
def _expiry_from_args(ctx: Context, args: Any) -> Any:
    given = [x for x in (args.expires_in, args.expires_on) if x] + (["no"] if args.no_expiry else [])
    if len(given) > 1:
        raise UsageError("give one of --expires-in, --expires-on, --no-expiry")
    try:
        if args.expires_in:
            return ctx.now + tla_time.parse_duration(args.expires_in, allow_negative=False)
        if args.expires_on:
            return tla_time.parse_end(args.expires_on, ctx.tz)
    except ValueError as e:
        raise UsageError(str(e))
    if args.no_expiry:
        return None
    return _KEEP


def do_set(ctx: Context, args: Any, kind: str, name: str, expires: Any, on_expiry: Optional[str],
           delete_after: Any) -> int:
    force = bool(getattr(args, "force", False))
    forced = check_protected(ctx, kind, name, force, full=True)
    if kind == "group" and getattr(args, "cascade_members", False):
        for m in ctx.group_members(name) or []:
            reason, _hard = protected_reason(ctx, "user", m, full=True, bindings=True)
            if reason:
                ctx.log("WARN", "member %s of group %s is protected (%s); the cascade will leave it alone"
                        % (m, name, reason))
    if expires is not _KEEP and expires is not None:
        probe = _new_change({"subject": {"kind": kind, "name": name}})
        probe.update(new=expires)
        _check_limits(ctx, probe, force)
        if probe["error"]:
            raise OpError("%s %s: %s" % (kind, name, probe["error"]))
        if probe["confirm"] and not ctx.dry_run and not confirm(
                ctx, args, "%s %s would end %s, in the past or before the next sweep. Continue?" % (
                    kind, name, tla_time.format_local(expires, ctx.tz))):
            raise OpError("%s %s would end in the past or within one sweep interval; add --yes" % (kind, name))
    warn_before = getattr(args, "warn_before", None)
    if warn_before:
        try:
            warn_before = tla_time.format_duration(tla_time.parse_duration(warn_before, allow_negative=False))
        except ValueError as e:
            raise UsageError(str(e))
    subject = {"kind": kind, "name": name}
    access = discover_all(ctx, subject)
    if access and not any(v for v in access.values()):
        ctx.log("WARN", "%s %s was not found in OpenShift or any product; tracking it anyway" % (kind, name))
    script = getattr(args, "source_script", None) or ctx.env.get("TLA_SOURCE_SCRIPT") or None
    template = getattr(args, "source_template", None)

    def apply_settings(r: Dict[str, Any]) -> None:
        if expires is not _KEEP:
            r["expires_at"] = tla_time.iso(expires)
        if on_expiry:
            r["on_expiry"] = on_expiry
        if delete_after is not _KEEP:
            r["delete_after"] = delete_after
            r["delete_at"] = None  # the relative setting replaces a deletion date set directly
        for flag in ("lock_login", "cascade_members", "delete_workspace"):
            if getattr(args, flag, False):
                r[flag] = True
        if warn_before:
            r["warn_before"] = warn_before
        if forced:
            r["forced"] = True
        if template and not (r.get("source") or {}).get("template"):
            r.setdefault("source", {})["template"] = template
        for k, v in access.items():
            r["access"][k] = v

    existing = tla_store.get_record(ctx, kind, name)
    if existing is not None and existing.get("state") in TRANSITIONAL:
        raise OpError("%s %s: a %s is in progress (pending: %s); let the sweep finish it first, then set it again"
                      % (kind, name, TRANSITIONAL[existing["state"]], ", ".join(existing.get("pending") or []) or "-"))
    if existing is not None and existing.get("state") == "deleted" and not force:
        raise OpError("%s %s has a 'deleted' record (tombstone); run forget first, or add --force to start a new "
                      "record" % (kind, name))
    if existing is None or existing.get("state") == "deleted":
        rec = tla_store.new_record(kind, name, ctx.now, ctx.actor, script=script, template=template)
        if existing is not None:
            rec["history"] = list(existing.get("history") or [])
        apply_settings(rec)
        tla_store.add_history(rec, tla_store.history_entry(ctx, "set", new=rec["expires_at"],
                                                           detail={"script": script, "template": template}))
        if existing is None:
            try:
                tla_store.create_record(ctx, rec)
            except AlreadyExists:
                existing = tla_store.get_record(ctx, kind, name)
        else:
            def restart(r: Dict[str, Any]) -> Dict[str, Any]:
                if r.get("state") != "deleted":
                    raise Superseded("%s %s is %s now" % (kind, name, r.get("state")))
                return copy.deepcopy(rec)
            try:
                tla_store.mutate(ctx, kind, name, restart)
            except Superseded as e:
                raise OpError("%s; changed while this ran, nothing set. Look at it (show %s) and run set again"
                              % (e, name))
        if existing is None or existing.get("state") == "deleted":
            ctx.log("INFO", "%s %s: tracked; ends %s, then %s" % (kind, name, _end_text(ctx, rec["expires_at"]),
                                                                    describe_action(rec, ctx.tz)))
            if next_event(rec)[0] is not None:
                warn_watcher(ctx)
            return EXIT_OK
    old = existing.get("expires_at")
    expect_state = existing.get("state")

    def update(r: Dict[str, Any]) -> None:
        # only onto the state it was read in: a sweep that started (or finished) a deactivation meanwhile would
        # otherwise get an end date written onto a record that no longer reads it
        if r.get("state") != expect_state:
            raise Superseded("%s %s is %s now (it was %s when this run read it)" % (kind, name, r.get("state"),
                                                                                    expect_state))
        apply_settings(r)
        tla_store.add_history(r, tla_store.history_entry(ctx, "set", old=old, new=r.get("expires_at"),
                                                         detail={"script": script}))

    try:
        rec = tla_store.mutate(ctx, kind, name, update, base=existing)
    except Superseded as e:
        raise OpError("%s; nothing set. Look at it (show %s) and run set again if still wanted" % (e, name))
    if rec.get("state") == "deactivated":
        ctx.log("WARN", "%s %s is deactivated; the settings changed but access stays off (use reactivate)"
                % (kind, name))
    ctx.log("INFO", "%s %s: updated; ends %s, then %s" % (kind, name, _end_text(ctx, rec.get("expires_at")),
                                                          describe_action(rec, ctx.tz)))
    if next_event(rec)[0] is not None:
        warn_watcher(ctx)
    return EXIT_OK


def cmd_set(ctx: Context, args: Any) -> int:
    expires = _expiry_from_args(ctx, args)
    try:
        delete_after = _KEEP if args.delete_after is None else _parse_delete_after(args.delete_after)
    except ValueError as e:
        raise UsageError(str(e))
    return do_set(ctx, args, args.kind, args.name, expires, args.on_expiry, delete_after)


# ---------------------------------------------------------------------------------------------------------------
# list, show, refresh, guard
# ---------------------------------------------------------------------------------------------------------------
def _in_text(ctx: Context, rec: Dict[str, Any]) -> str:
    when, what = next_event(rec)
    if when is None:
        return "-"
    text = tla_time.relative(when, ctx.now)
    if rec.get("state") == "active":
        try:
            warn = tla_time.parse_duration(rec.get("warn_before") or "3d")
        except ValueError:
            warn = timedelta(days=3)
        if ctx.now < when <= ctx.now + warn:
            text += " (soon)"
    elif rec.get("state") == "deactivated":
        text = "deletes " + text
    return text


def _ends_text(ctx: Context, rec: Dict[str, Any]) -> str:
    st = rec.get("state")
    if st == "deleted":
        return "deleted " + tla_time.format_local(tla_time.maybe_iso(rec.get("deleted_at")), ctx.tz)
    when, _what = next_event(rec)
    if st == "active":
        return tla_time.format_local(when, ctx.tz, "no expiry")
    if st == "deactivated":
        return tla_time.format_local(when, ctx.tz, "no deletion")
    return "-"


def cmd_list(ctx: Context, args: Any) -> int:
    if args.offline:
        records = tla_store.mirror_read(ctx)
        ctx.log("INFO", "offline: local copy in %s" % ctx.env.get("TLA_LOCAL_MIRROR_DIR"))
    else:
        bad = []  # type: List[Dict[str, Any]]
        records = tla_store.list_records(ctx, bad=bad)
        # Copies kept: those of records that exist but can't be read (the copy is the only readable one), and the
        # tombstones of purged records (the hooks' block on creating a deleted user again).
        tla_store.mirror_refresh(ctx, records, keep_names=[b.get("cm") for b in bad],
                                 keep_if=lambda r: deletion_was_due(r, ctx.now))
    if args.kind:
        records = [r for r in records if r["subject"]["kind"] == args.kind]
    if args.state:
        records = [r for r in records if r.get("state") == args.state]
    if args.expiring_within:
        limit = ctx.now + tla_time.parse_duration(args.expiring_within, allow_negative=False)
        records = [r for r in records if next_event(r)[0] is not None and next_event(r)[0] <= limit]
    far = datetime.max.replace(tzinfo=ctx.now.tzinfo)
    records.sort(key=lambda r: (next_event(r)[0] or far, r["subject"]["kind"], r["subject"]["name"]))
    if args.json:
        emit(json.dumps(records, indent=2))
        return EXIT_OK
    if not records:
        ctx.log("INFO", "no records")
        return EXIT_OK
    rows = []
    for r in records:
        products = ",".join(k for k, v in sorted((r.get("access") or {}).items()) if v) or "-"
        rows.append([r["subject"]["name"], r["subject"]["kind"], r.get("state", "?"), _ends_text(ctx, r),
                     _in_text(ctx, r), describe_action(r, ctx.tz) if r.get("state") in ("active", "deactivated")
                     else "-", products, ",".join(r.get("pending") or []) or "-"])
    table(["SUBJECT", "KIND", "STATE", "ENDS (%s)" % tla_time.tz_label(ctx.tz), "IN", "ON EXPIRY", "PRODUCTS",
           "PENDING"], rows)
    return EXIT_OK


def _one_record(ctx: Context, name: str, kind: Optional[str]) -> Dict[str, Any]:
    found = tla_store.find_records(ctx, name, kind)
    if not found:
        raise OpError("no record for %s%s" % ((kind + " ") if kind else "", name))
    if len(found) > 1:
        raise UsageError("%s is both a user and a group; add --kind user or --kind group" % name)
    return found[0]


def _one_offline_record(ctx: Context, name: str, kind: Optional[str]) -> Dict[str, Any]:
    found = [r for r in tla_store.mirror_read(ctx)
             if r["subject"]["name"] == name and (kind is None or r["subject"]["kind"] == kind)]
    ctx.log("INFO", "offline: local copy in %s" % ctx.env.get("TLA_LOCAL_MIRROR_DIR"))
    if not found:
        raise OpError("no record for %s%s in the local copy" % ((kind + " ") if kind else "", name))
    if len(found) > 1:
        raise UsageError("%s is both a user and a group; add --kind user or --kind group" % name)
    return found[0]


def cmd_show(ctx: Context, args: Any) -> int:
    if getattr(args, "offline", False):
        rec = _one_offline_record(ctx, args.name, args.kind)
    else:
        rec = _one_record(ctx, args.name, args.kind)
    if args.json:
        emit(json.dumps(rec, indent=2))
        return EXIT_OK
    zone = tla_time.tz_label(ctx.tz)
    src = rec.get("source") or {}
    emit("Subject:      %s" % label(rec))
    emit("State:        %s" % rec.get("state"))
    if rec.get("state") == "deactivated":
        emit("Deletes:      %s" % _ends_text(ctx, rec))
    else:
        emit("Ends:         %s" % (_end_text(ctx, rec.get("expires_at")) if rec.get("state") == "active"
                                   else _ends_text(ctx, rec)))
    if rec.get("state") == "deactivated":
        emit("Deactivated:  %s" % tla_time.format_local(tla_time.maybe_iso(rec.get("deactivated_at")), ctx.tz))
    emit("On expiry:    %s" % (describe_action(rec, ctx.tz) if rec.get("state") in ("active", "deactivated")
                               else "-"))
    emit("Options:      lock-login %s, cascade-members %s, delete-workspace %s, warn-before %s%s" % (
        "yes" if rec.get("lock_login") else "no", "yes" if rec.get("cascade_members") else "no",
        "yes" if rec.get("delete_workspace") else "no", rec.get("warn_before") or "-",
        ", forced (protected subject)" if rec.get("forced") else ""))
    emit("Source:       %s%s, %s by %s" % (src.get("script") or "-",
                                          " (template %s)" % src["template"] if src.get("template") else "",
                                          tla_time.format_local(tla_time.maybe_iso(src.get("created_at")), ctx.tz),
                                          src.get("created_by") or "-"))
    emit("Pending:      %s" % (", ".join(rec.get("pending") or []) or "-"))
    for k, v in sorted((rec.get("last_errors") or {}).items()):
        emit("  error %s: %s" % (k, v))
    emit("Access:")
    access = rec.get("access") or {}
    if not access:
        emit("  (not discovered yet; run refresh)")
    for k in sorted(access):
        v = access[k]
        text = "not present" if not v else json.dumps(v, sort_keys=True)
        emit("  %-13s %s" % (k + ":", text if len(text) <= 300 else text[:297] + "..."))
    if rec.get("snapshot"):
        emit("Snapshot:     %s (what reactivate gives back)" % ", ".join(sorted(rec["snapshot"])))
    hist = rec.get("history") or []
    emit("History (%s, last %d of %d):" % (zone, min(20, len(hist)), len(hist)))
    for h in hist[-20:]:
        old = tla_time.format_local(tla_time.maybe_iso(h.get("old")), ctx.tz, "") if h.get("old") else ""
        new = tla_time.format_local(tla_time.maybe_iso(h.get("new")), ctx.tz, "") if h.get("new") else ""
        arrow = (" %s -> %s" % (old or "none", new or "none")) if (old or new) else ""
        emit("  %s  %-16s %-8s %s%s" % (tla_time.format_local(tla_time.maybe_iso(h.get("at")), ctx.tz),
                                         h.get("action"), h.get("result"), h.get("by"), arrow))
    emit("Record:       configmap %s/%s" % (tla_store.namespace(ctx), tla_store.record_cm_name(rec)))
    return EXIT_OK


def cmd_refresh(ctx: Context, args: Any) -> int:
    if args.all:
        records = tla_store.list_records(ctx)
        records = [r for r in records if r.get("state") != "deleted"]
    elif args.name:
        records = [_one_record(ctx, args.name, args.kind)]
    else:
        raise UsageError("refresh NAME or refresh --all")
    errors = 0
    n = len(records)
    for i, r in enumerate(records, 1):
        access = discover_all(ctx, subject_of(r))

        def fn(x, access=access):
            for k, v in access.items():
                x["access"][k] = v
            tla_store.add_history(x, tla_store.history_entry(ctx, "refresh", detail={"products": sorted(access)}))

        try:
            tla_store.mutate(ctx, r["subject"]["kind"], r["subject"]["name"], fn, base=r)
            present = [k for k, v in sorted(access.items()) if v]
            progress(i, n, r, "found in %s" % (", ".join(present) or "nothing"))
        except (KubeError, tla_store.RecordError) as e:
            errors += 1
            progress(i, n, r, "failed: %s" % e)
    if not records:
        ctx.log("INFO", "no records")
    return EXIT_ERROR if errors else EXIT_OK


GUARD_STATES = {"active": "active", "deactivating": "deactivated", "deactivated": "deactivated",
                "deleting": "deleted", "deleted": "deleted"}


def guard_states(ctx: Context, names: List[str], kind: str = "user") -> Dict[str, str]:
    """name -> active | deactivated | deactivated_locked | deleted | none (unknown when the cluster can't be read).

    A user being deleted reads as deleted (hooks skip it). A group being deleted reads as deactivated, so hooks
    refuse to recreate it before the sweep has finished the delete.
    """
    bad = []  # type: List[Dict[str, Any]]
    try:
        records = {r["subject"]["name"]: r for r in tla_store.list_records(ctx, kind=kind, bad=bad)}
    except (KubeError, tla_store.RecordError) as e:
        ctx.log("WARN", "could not read access records: %s" % e)
        return {n: "unknown" for n in names}
    # A record ConfigMap that exists but can't be read (a hand edit broke its JSON) is not "no record": its subject
    # may be deactivated with a held login, and "none" would let a hook give the access back.
    unreadable = set(b.get("cm") for b in bad)
    out = {}
    for n in names:
        r = records.get(n)
        if r is None:
            out[n] = "unknown" if tla_store.cm_name(kind, n) in unreadable else "none"
            continue
        state = GUARD_STATES.get(r.get("state"), "active")
        exp = tla_time.maybe_iso(r.get("expires_at")) if r.get("state") == "active" else None
        if exp is not None and exp <= ctx.now:
            # Past its end date, not swept yet: the next sweep (within minutes) takes the access away. A hook that
            # went on would re-apply bindings while (or after) the sweep removes them, and the record would then say
            # deactivated over full access. Never "deactivated_locked": the login is not held yet.
            state = "deactivated"
            ctx.log("WARN", "%s %s passed its end date %s and the next sweep %ss it, so it counts as deactivated; "
                            "to keep it, extend it first (extend_access.sh %s --days N)" % (
                                kind, n, tla_time.format_local(exp, ctx.tz), r.get("on_expiry") or "deactivate", n))
            out[n] = state
            continue
        if kind == "group" and r.get("state") == "deleting":
            # The delete is not finished: the next sweep resumes it and would remove a group a hook recreates now.
            # Hooks take "deleted" as "safe to create again" but refuse "deactivated", so report that.
            state = "deactivated"
        if state == "deactivated" and r.get("lock_login"):
            state = "deactivated_locked"
        out[n] = state
    return out


def cmd_guard(ctx: Context, args: Any) -> int:
    names = split_names(args.names)
    if not names:
        raise UsageError("guard needs --names a,b")
    states = guard_states(ctx, names, args.kind or "user")
    if args.json:
        emit(json.dumps(states, sort_keys=True))
    else:
        for n in names:
            emit("%s %s" % (n, states[n]))
    return EXIT_OK


# ---------------------------------------------------------------------------------------------------------------
# deactivate, reactivate, delete, forget, sweep
# ---------------------------------------------------------------------------------------------------------------
def cmd_deactivate(ctx: Context, args: Any) -> int:
    rec = _one_record(ctx, args.name, args.kind)
    kind, name = rec["subject"]["kind"], rec["subject"]["name"]
    forced = check_protected(ctx, kind, name, args.force, full=True)
    if rec["state"] == "deleting":
        # A delete can't be turned back into a deactivation: the next sweep (or delete --now) finishes it.
        raise OpError("%s is being deleted (pending: %s); deactivate can't stop a delete. The next sweep finishes "
                      "it, or run delete %s --now" % (label(rec), ", ".join(rec.get("pending") or []) or "-", name))
    if rec["state"] not in ("active", "deactivating"):
        ctx.log("INFO", "%s is already %s" % (label(rec), rec["state"]))
        return EXIT_OK
    if not args.now:
        def fn(r):
            r["expires_at"] = tla_time.iso(ctx.now)
            r["on_expiry"] = "deactivate"
            r["forced"] = bool(r.get("forced") or forced)
            tla_store.add_history(r, tla_store.history_entry(ctx, "deactivate-scheduled", new=r["expires_at"]))
        tla_store.mutate(ctx, kind, name, fn, base=rec)
        if watcher_problem(ctx):
            ctx.log("INFO", "%s: due now; it deactivates at the next sweep. Add --now to do it now." % label(rec))
            warn_watcher(ctx)
        else:
            ctx.log("INFO", "%s: deactivates at the next sweep (within %s). Add --now to do it now." % (
                label(rec), human(sweep_interval(ctx))))
        return EXIT_OK
    res = process_record(ctx, kind, name, action="deactivate", force=forced)
    return {"done": EXIT_OK, "skipped": EXIT_OK, "pending": EXIT_PARTIAL}.get(res, EXIT_ERROR)


def cmd_delete(ctx: Context, args: Any) -> int:
    rec = _one_record(ctx, args.name, args.kind)
    kind, name = rec["subject"]["kind"], rec["subject"]["name"]
    forced = check_protected(ctx, kind, name, args.force, full=True)
    if rec["state"] == "deleted":
        ctx.log("INFO", "%s is already deleted" % label(rec))
        return EXIT_OK
    if not ctx.dry_run and not confirm(ctx, args, "Delete %s%s?" % (label(rec), " now" if args.now else "")):
        ctx.log("ERROR", "delete needs confirmation; add --yes")
        return EXIT_ERROR
    if rec["state"] == "deleting" and not args.now:
        ctx.log("INFO", "%s: a delete is already in progress (pending: %s); the next sweep finishes it" % (
            label(rec), ", ".join(rec.get("pending") or []) or "-"))
        return EXIT_OK
    if not args.now:
        def fn(r):
            # deactivating: the sweep finishes the deactivation first, so the delete has to ride on the deletion
            # date (expires_at / on_expiry are only read while the record is active).
            if r.get("state") in ("deactivated", "deactivating"):
                r["delete_at"] = tla_time.iso(ctx.now)
            else:
                r["expires_at"] = tla_time.iso(ctx.now)
                r["on_expiry"] = "delete"
            r["forced"] = bool(r.get("forced") or forced)
            tla_store.add_history(r, tla_store.history_entry(ctx, "delete-scheduled", new=tla_time.iso(ctx.now)))
        tla_store.mutate(ctx, kind, name, fn, base=rec)
        if watcher_problem(ctx):
            ctx.log("INFO", "%s: due now; it is deleted at the next sweep. Add --now to do it now." % label(rec))
            warn_watcher(ctx)
        else:
            ctx.log("INFO", "%s: deleted at the next sweep (within %s). Add --now to do it now." % (
                label(rec), human(sweep_interval(ctx))))
        return EXIT_OK
    res = process_record(ctx, kind, name, action="delete", force=forced)
    return {"done": EXIT_OK, "skipped": EXIT_OK, "pending": EXIT_PARTIAL}.get(res, EXIT_ERROR)


def cascade_deactivated_members(ctx: Context, group: str) -> List[Dict[str, Any]]:
    """User records the group's cascade deactivated and that are still deactivated.

    deactivated_via names who started a deactivation ("cascade:<group>" or "self"). Records deactivated before that
    field existed fall back to source.script "cascade:<group>" (a record the cascade created).
    """
    tag = "cascade:" + group
    out = []
    for r in tla_store.list_records(ctx, kind="user"):
        if r.get("state") != "deactivated":
            continue
        via = r.get("deactivated_via")
        if via == tag or (via is None and (r.get("source") or {}).get("script") == tag):
            out.append(r)
    out.sort(key=lambda r: r["subject"]["name"])
    return out


def _reactivate_members(ctx: Context, group_end: Optional[datetime],
                        members: List[Dict[str, Any]]) -> int:
    """Reactivates the members a group's cascade deactivated. Each keeps its own end date while that is still ahead
    (beyond the next sweep); otherwise it gets the group's end date (None = no expiry). Returns an exit code."""
    n = len(members)
    partial = False
    limit = ctx.now + sweep_interval(ctx)
    for i, m in enumerate(members, 1):
        name = m["subject"]["name"]
        own = tla_time.maybe_iso(m.get("expires_at"))
        new = _KEEP if (own is not None and own > limit) else group_end
        if ctx.dry_run:
            progress(i, n, m, "would be reactivated, ends %s" % (
                tla_time.format_local(own if new is _KEEP else new, ctx.tz, "never (no expiry)")))
            continue
        try:
            rc = reactivate_record(ctx, "user", name, new_expires=new)
        except (OpError, LocalOnly, KubeError, tla_store.RecordError) as e:
            partial = True
            progress(i, n, m, "failed: %s" % e)
            continue
        if rc == EXIT_OK:
            progress(i, n, m, "reactivated, ends %s" % (
                tla_time.format_local(own if new is _KEEP else new, ctx.tz, "never (no expiry)")))
        else:
            partial = True
            progress(i, n, m, "reactivation incomplete")
    return EXIT_PARTIAL if partial else EXIT_OK


def cmd_reactivate(ctx: Context, args: Any) -> int:
    rec = _one_record(ctx, args.name, args.kind)
    kind, name = rec["subject"]["kind"], rec["subject"]["name"]
    with_members = bool(getattr(args, "with_members", False))
    if with_members and kind != "group":
        raise UsageError("--with-members goes with a group")
    expires = _expiry_from_args(ctx, args)
    if expires is not _KEEP and expires is not None:
        probe = _new_change(rec)
        probe.update(new=expires)
        _check_limits(ctx, probe, args.force)
        if probe["error"]:
            raise OpError("%s: %s" % (label(rec), probe["error"]))
    # --with-members on a group that is already active (reactivated earlier without it): only the members
    group_done = with_members and rec["state"] == "active"
    if ctx.dry_run:
        if group_done:
            ctx.log("INFO", "[DRY-RUN] %s is already active" % label(rec))
        else:
            ctx.log("INFO", "[DRY-RUN] would reactivate %s via %s" % (
                label(rec), ", ".join(sorted(rec.get("snapshot") or {})) or "nothing recorded"))
        if with_members:
            end = rec.get("expires_at") if expires is _KEEP else tla_time.iso(expires)
            members = cascade_deactivated_members(ctx, name)
            if not members:
                ctx.log("INFO", "[DRY-RUN] no member of %s is deactivated by its cascade" % label(rec))
            _reactivate_members(ctx, tla_time.maybe_iso(end), members)
        return EXIT_OK
    if group_done:
        ctx.log("INFO", "%s is already active; reactivating the members its cascade deactivated" % label(rec))
        if expires is not _KEEP:
            ctx.log("WARN", "%s: the group's end date is not changed (it is active); the date given goes to the "
                            "members only" % label(rec))
        rc = EXIT_OK
    else:
        rc = reactivate_record(ctx, kind, name, new_expires=expires)
    if kind != "group":
        return rc
    members = cascade_deactivated_members(ctx, name)
    if not with_members:
        if members and rc == EXIT_OK:
            ctx.log("INFO", "%s: %d member(s) are still deactivated by its cascade: %s. Bring them back with: "
                            "manage_time_limited_access.sh reactivate %s --kind group --with-members" % (
                                label(rec), len(members), ", ".join(m["subject"]["name"] for m in members), name))
        return rc
    if rc != EXIT_OK:
        ctx.log("ERROR", "%s is not fully reactivated; its members stay deactivated (run this again when it is)"
                % label(rec))
        return rc
    if not members:
        ctx.log("INFO", "%s: no member is deactivated by its cascade" % label(rec))
        return rc
    if group_done and expires is not _KEEP:
        group_end = expires
    else:
        grec = tla_store.get_record(ctx, "group", name) or rec
        group_end = tla_time.maybe_iso(grec.get("expires_at"))
    return _reactivate_members(ctx, group_end, members)


def cmd_forget(ctx: Context, args: Any) -> int:
    rec = _one_record(ctx, args.name, args.kind)
    if rec.get("lock_login") and rec.get("state") in ("deactivated", "deactivating") and not args.force:
        raise OpError("%s is deactivated with its login held in secret %s; forgetting it would lose the way back. "
                      "Reactivate first, or add --force" % (label(rec), tla_store.HELD_SECRET))
    tla_store.delete_record(ctx, rec["subject"]["kind"], rec["subject"]["name"])
    ctx.log("INFO", "%s: record removed; the account and its access are unchanged" % label(rec))
    if rec.get("lock_login"):
        # The held line is keyed by the record name: left behind, a later record for the same name would pick up
        # this stale password hash. Drop it with the record.
        if rec.get("state") in ("deactivated", "deactivating"):
            ctx.log("WARN", "%s: dropping its held htpasswd line from secret %s (--force); the login stays locked "
                            "until a new password is set" % (label(rec), tla_store.HELD_SECRET))
        try:
            tla_store.held_login_delete(ctx, tla_store.record_cm_name(rec))
        except KubeError as e:
            ctx.log("WARN", "%s: could not drop the held login line: %s" % (label(rec), e))
    return EXIT_OK


def cmd_sweep(ctx: Context, args: Any) -> int:
    return sweep(ctx)


# ---------------------------------------------------------------------------------------------------------------
# argument parsing
# ---------------------------------------------------------------------------------------------------------------
_VALUE_FLAGS = ("--by", "--days", "--weeks", "--hours", "--in", "--expires-in", "--delete-after", "--warn-before")


def _join_negative_values(argv: List[str]) -> List[str]:
    """'--by -5d' -> '--by=-5d' so argparse does not read -5d as an option."""
    out = []  # type: List[str]
    i = 0
    while i < len(argv):
        a = argv[i]
        if a in _VALUE_FLAGS and i + 1 < len(argv) and re.match(r"^-\d", argv[i + 1]):
            out.append("%s=%s" % (a, argv[i + 1]))
            i += 2
            continue
        out.append(a)
        i += 1
    return out


def _globals(p: argparse.ArgumentParser, suppress: bool) -> None:
    d = (lambda v: argparse.SUPPRESS) if suppress else (lambda v: v)  # noqa: E731
    p.add_argument("--dry-run", action="store_true", default=d(False), help="show what would happen; change nothing")
    p.add_argument("--now-override", default=d(None), metavar="ISO", help="pretend it is this time (tests)")
    p.add_argument("--namespace", default=d(None), metavar="NS", help="records namespace (time-limited-access)")
    p.add_argument("--tz", default=d(None), help="time zone for dates shown and given (default: local)")
    p.add_argument("--mode", choices=("local", "pod"), default=d(None), help="local (default) or pod (CronJob)")
    p.add_argument("-q", "--quiet", action="store_true", default=d(False), help="drop [INFO] lines")


def _selectors(p: argparse.ArgumentParser) -> None:
    p.add_argument("names", nargs="*", help="user or group names (comma-separated ok)")
    p.add_argument("--user", nargs="?", const=True, default=None, metavar="NAME",
                   help="these names are users (or: --user NAME)")
    p.add_argument("--group", nargs="?", const=True, default=None, metavar="G",
                   help="these names are groups (or: --group G)")
    p.add_argument("--with-members", action="store_true", help="with --group: each member's record too")
    p.add_argument("--template", metavar="T", help="every record made from guest template T")
    p.add_argument("--expiring-within", metavar="D", help="only records whose next date is within D")
    p.add_argument("--state", choices=tla_store.STATES, help="only records in this state")
    p.add_argument("--all", action="store_true", help="every record (alone it needs --yes)")
    p.add_argument("--yes", action="store_true", help="skip confirmation questions")
    p.add_argument("--force", action="store_true", help="allow beyond TLA_MAX_DURATION / protected subjects")


def _expiry_args(p: argparse.ArgumentParser) -> None:
    p.add_argument("--expires-in", metavar="D", help="end after D from now (14d, 12h, 2w)")
    p.add_argument("--expires-on", metavar="DATE", help="end on DATE (through that day) or DATE HH:MM")
    p.add_argument("--no-expiry", action="store_true", help="track without an end date")


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    _globals(common, suppress=True)
    root = argparse.ArgumentParser(prog="tla.py", description=__doc__.split("\n")[0],
                                   formatter_class=argparse.RawDescriptionHelpFormatter,
                                   epilog="\n".join(__doc__.split("\n")[2:]))
    _globals(root, suppress=False)
    sub = root.add_subparsers(dest="verb", metavar="VERB")
    sub.required = True

    p = sub.add_parser("set", parents=[common], help="create or update a record")
    p.add_argument("kind", choices=("user", "group"))
    p.add_argument("name")
    _expiry_args(p)
    p.add_argument("--on-expiry", choices=tla_store.ON_EXPIRY)
    p.add_argument("--delete-after", metavar="D", help="after deactivation, delete D later (none = never)")
    p.add_argument("--lock-login", action="store_true")
    p.add_argument("--cascade-members", action="store_true")
    p.add_argument("--delete-workspace", action="store_true")
    p.add_argument("--warn-before", metavar="D")
    p.add_argument("--source-script", metavar="S")
    p.add_argument("--source-template", metavar="T")
    p.add_argument("--force", action="store_true")
    p.add_argument("--yes", action="store_true")

    p = sub.add_parser("list", parents=[common], help="list records")
    p.add_argument("--expiring-within", metavar="D")
    p.add_argument("--state", choices=tla_store.STATES)
    p.add_argument("--kind", choices=("user", "group"))
    p.add_argument("--json", action="store_true")
    p.add_argument("--offline", action="store_true", help="read the local copy instead of the cluster")

    p = sub.add_parser("show", parents=[common], help="one record in full")
    p.add_argument("name")
    p.add_argument("--kind", choices=("user", "group"))
    p.add_argument("--json", action="store_true")
    p.add_argument("--offline", action="store_true", help="read the local copy instead of the cluster")

    for verb in ("extend", "shorten"):
        p = sub.add_parser(verb, parents=[common], help="%s the end date" % verb)
        _selectors(p)
        p.add_argument("--days", type=int)
        p.add_argument("--weeks", type=int)
        p.add_argument("--hours", type=int)
        p.add_argument("--by", metavar="D")
        p.add_argument("--stage", choices=("expiry", "delete"))
        p.add_argument("--from-now", action="store_true")
        p.add_argument("--reactivate", action="store_true")
        p.add_argument("--apply-now", action="store_true")

    p = sub.add_parser("set-expiry", parents=[common], help="set an exact end date or a duration from now")
    _selectors(p)
    p.add_argument("--on", metavar="DATE")
    p.add_argument("--in", dest="in_", metavar="D")
    p.add_argument("--stage", choices=("expiry", "delete"),
                   help="which date the new date is: the end date or the deletion date (default: end date for an "
                        "active subject, deletion date for a deactivated one)")
    p.add_argument("--on-expiry", choices=tla_store.ON_EXPIRY)
    p.add_argument("--delete-after", metavar="D")
    p.add_argument("--apply-now", action="store_true")
    # set creates a record when missing; these settings then apply
    p.add_argument("--lock-login", action="store_true")
    p.add_argument("--cascade-members", action="store_true")
    p.add_argument("--delete-workspace", action="store_true")

    p = sub.add_parser("remove-expiry", parents=[common], help="drop the end date only")
    _selectors(p)

    p = sub.add_parser("refresh", parents=[common], help="re-read what each product gives the subject")
    p.add_argument("name", nargs="?")
    p.add_argument("--kind", choices=("user", "group"))
    p.add_argument("--all", action="store_true")

    for verb in ("deactivate", "delete"):
        p = sub.add_parser(verb, parents=[common])
        p.add_argument("name")
        p.add_argument("--kind", choices=("user", "group"))
        p.add_argument("--now", action="store_true", help="act now instead of at the next sweep")
        p.add_argument("--yes", action="store_true")
        p.add_argument("--force", action="store_true")

    p = sub.add_parser("reactivate", parents=[common], help="give the recorded access back (local only)")
    p.add_argument("name")
    p.add_argument("--kind", choices=("user", "group"))
    p.add_argument("--with-members", action="store_true",
                   help="a group: also the members its cascade deactivated (each keeps its own end date while that "
                        "is ahead, else gets the group's)")
    _expiry_args(p)
    p.add_argument("--force", action="store_true")

    p = sub.add_parser("forget", parents=[common], help="drop the record only")
    p.add_argument("name")
    p.add_argument("--kind", choices=("user", "group"))
    p.add_argument("--force", action="store_true")

    sub.add_parser("sweep", parents=[common], help="act on every due record (what the CronJob runs)")

    p = sub.add_parser("guard", parents=[common], help="record states for shell hooks")
    p.add_argument("--names", action="append", default=[])
    p.add_argument("--kind", choices=("user", "group"))
    p.add_argument("--json", action="store_true")
    return root


COMMANDS = {
    "set": cmd_set, "list": cmd_list, "show": cmd_show, "extend": cmd_shift, "shorten": cmd_shift,
    "set-expiry": cmd_set_expiry, "remove-expiry": cmd_remove_expiry, "refresh": cmd_refresh,
    "deactivate": cmd_deactivate, "reactivate": cmd_reactivate, "delete": cmd_delete, "forget": cmd_forget,
    "sweep": cmd_sweep, "guard": cmd_guard,
}


def build_context(args: Any, kube: Any = None, env: Optional[Dict[str, str]] = None, adapters: Any = None,
                  swh: Any = _SWH_UNSET) -> Context:
    env = dict(os.environ) if env is None else dict(env)
    if args.namespace:
        env["TLA_NAMESPACE"] = args.namespace
    mode = args.mode or (env.get("TLA_MODE") or "").strip() or "local"
    if kube is None:
        kube = Kube(dry_run=args.dry_run)
    else:
        kube.dry_run = bool(args.dry_run)
    try:
        now = tla_time.now(args.now_override, env)
        tz = tla_time.resolve_tz(args.tz or env.get("TLA_TZ"))
    except ValueError as e:
        raise UsageError(str(e))
    to_stderr = bool(getattr(args, "json", False)) or args.verb == "guard"
    return Context(kube, mode=mode, dry_run=args.dry_run, now=now, env=env, swh=swh, adapters=adapters, tz=tz,
                   quiet=args.quiet, out=sys.stderr if to_stderr else None)


def main(argv: Optional[List[str]] = None, kube: Any = None, env: Optional[Dict[str, str]] = None,
         adapters: Any = None, swh: Any = _SWH_UNSET) -> int:
    """CLI entry. Tests pass kube=FakeKube(...), env={...}, adapters=[...] (and swh=...)."""
    argv = list(sys.argv[1:] if argv is None else argv)
    parser = build_parser()
    try:
        args = parser.parse_args(_join_negative_values(argv))
    except SystemExit as e:
        return int(e.code or 0) if isinstance(e.code, int) else EXIT_USAGE
    ctx = None
    try:
        ctx = build_context(args, kube=kube, env=env, adapters=adapters, swh=swh)
        new_run = getattr(swh, "new_run", None)
        if callable(new_run):
            new_run()  # a client handed in (tests) is reused across runs; "unreachable" lasts one run only
        if ctx.mode == "pod" and args.verb != "sweep":
            ctx.log("ERROR", "in pod mode only sweep runs (it never grants or reactivates)")
            return EXIT_USAGE
        if adapters is None and args.verb not in ("sweep", "guard", "list", "show"):
            ctx.adapters  # loads the registry, which fills REGISTRY_ERRORS
        if REGISTRY_ERRORS and adapters is None and args.verb != "sweep":
            for mod, err in sorted(REGISTRY_ERRORS.items()):
                ctx.log("WARN", "adapter module %s failed to load: %s" % (mod, err))
        return COMMANDS[args.verb](ctx, args)
    except UsageError as e:
        _report(ctx, "ERROR", str(e))
        return EXIT_USAGE
    except (OpError, LocalOnly, tla_store.RecordError) as e:
        _report(ctx, "ERROR", str(e))
        return EXIT_ERROR
    except ValueError as e:
        _report(ctx, "ERROR", str(e))
        return EXIT_USAGE
    except KubeError as e:
        _report(ctx, "ERROR", "cluster call failed: %s" % e)
        return EXIT_ERROR


def _report(ctx: Optional[Context], level: str, msg: str) -> None:
    if ctx is not None:
        ctx.log(level, msg)
    else:
        sys.stderr.write("[%s] %s\n" % (level, msg))


if __name__ == "__main__":
    sys.exit(main())
