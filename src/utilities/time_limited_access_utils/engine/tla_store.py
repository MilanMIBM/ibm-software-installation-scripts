"""Record store of the time-limited-access engine: one ConfigMap per user or group (plan §4, contract §C).

  name         tla-<u|g>-<slug>-<sha1(name)[:5]>, at most 63 characters
  labels       time-limited-access.ibm-install-scripts/record=true, /kind, /state, /expires (unix seconds | never)
  annotation   time-limited-access.ibm-install-scripts/subject = the exact name
  data         record.json

Writes replace the ConfigMap with its resourceVersion and retry 3 times on a Conflict, re-reading it and applying
the change again. In dry run nothing is written. After each local write the record is copied to
$TLA_LOCAL_MIRROR_DIR/<cm-name>.json (directory 700, files 600).

Held htpasswd lines (lock-login) live in Secret tla-held-logins (key = cm-name), never in a ConfigMap.

Python 3.9 compatible, standard library only.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
import re
from typing import Any, Callable, Dict, Iterable, List, Optional

import tla_time
from tla_kube import AlreadyExists, Conflict, KubeError, NotFound

PREFIX = "time-limited-access.ibm-install-scripts"
LABEL_RECORD = PREFIX + "/record"
LABEL_KIND = PREFIX + "/kind"
LABEL_STATE = PREFIX + "/state"
LABEL_EXPIRES = PREFIX + "/expires"
ANNOTATION_SUBJECT = PREFIX + "/subject"
RECORD_SELECTOR = LABEL_RECORD + "=true"
DATA_KEY = "record.json"
HELD_SECRET = "tla-held-logins"
DEFAULT_NAMESPACE = "time-limited-access"
HISTORY_CAP = 100
CONFLICT_RETRIES = 3
KINDS = ("user", "group")
STATES = ("active", "deactivating", "deactivated", "deleting", "deleted")
ON_EXPIRY = ("deactivate", "delete")
_NAME_MAX = 63


class RecordError(Exception):
    pass


class RecordMissing(RecordError):
    pass


# ---------------------------------------------------------------------------------------------------------------
# naming
# ---------------------------------------------------------------------------------------------------------------
def namespace(ctx: Any) -> str:
    return (ctx.env.get("TLA_NAMESPACE") or "").strip() or DEFAULT_NAMESPACE


def slug(name: str, max_len: int) -> str:
    s = re.sub(r"[^a-z0-9-]+", "-", str(name).lower())
    s = re.sub(r"-+", "-", s).strip("-")
    s = s[:max_len].strip("-")
    return s or "x"


def cm_name(kind: str, name: str) -> str:
    """ConfigMap name for a subject: tla-u-<slug>-<hash5> / tla-g-<slug>-<hash5> (<= 63 chars)."""
    if kind not in KINDS:
        raise ValueError("kind must be user or group, not %r" % kind)
    prefix = "tla-%s-" % kind[0]
    digest = hashlib.sha1(str(name).encode("utf-8")).hexdigest()[:5]
    room = _NAME_MAX - len(prefix) - 1 - len(digest)
    return "%s%s-%s" % (prefix, slug(name, room), digest)


def record_cm_name(record: Dict[str, Any]) -> str:
    return cm_name(record["subject"]["kind"], record["subject"]["name"])


# ---------------------------------------------------------------------------------------------------------------
# record shape
# ---------------------------------------------------------------------------------------------------------------
def new_record(kind: str, name: str, now: Any, actor: str, script: Optional[str] = None,
               template: Optional[str] = None) -> Dict[str, Any]:
    if kind not in KINDS:
        raise ValueError("kind must be user or group, not %r" % kind)
    return {
        "version": 1,
        "subject": {"kind": kind, "name": name},
        "expires_at": None,
        "on_expiry": "deactivate",
        "delete_after": None,
        "delete_at": None,
        "state": "active",
        "lock_login": False,
        "cascade_members": False,
        "delete_workspace": False,
        "warn_before": "3d",
        "forced": False,
        "source": {"script": script, "template": template, "created_at": tla_time.iso(now),
                   "created_by": actor},
        "access": {},
        "snapshot": None,
        "pending": [],
        "deactivated_at": None,
        "deactivated_via": None,
        "deleted_at": None,
        "last_errors": {},
        "history": [],
    }


def normalize(record: Dict[str, Any]) -> Dict[str, Any]:
    """Fills keys an older or hand-edited record may lack."""
    defaults = new_record(record.get("subject", {}).get("kind", "user"), record.get("subject", {}).get("name", ""),
                          None, "")
    for k, v in defaults.items():
        if k not in record:
            record[k] = v
    record["pending"] = list(record.get("pending") or [])
    record["history"] = list(record.get("history") or [])
    record["access"] = dict(record.get("access") or {})
    record["last_errors"] = dict(record.get("last_errors") or {})
    return record


def history_entry(ctx: Any, action: str, old: Any = None, new: Any = None, result: str = "ok",
                  detail: Any = None) -> Dict[str, Any]:
    return {"at": tla_time.iso(ctx.now), "action": action, "by": ctx.actor, "old": old, "new": new,
            "result": result, "detail": detail}


def add_history(record: Dict[str, Any], entry: Dict[str, Any]) -> None:
    hist = list(record.get("history") or [])
    hist.append(entry)
    record["history"] = hist[-HISTORY_CAP:]


def expires_label(record: Dict[str, Any]) -> str:
    exp = record.get("expires_at")
    if not exp:
        return "never"
    return str(int(tla_time.parse_iso(exp).timestamp()))


def to_configmap(record: Dict[str, Any], ns: str, resource_version: Optional[str] = None) -> Dict[str, Any]:
    subject = record["subject"]
    md = {
        "name": cm_name(subject["kind"], subject["name"]),
        "namespace": ns,
        "labels": {
            LABEL_RECORD: "true",
            LABEL_KIND: subject["kind"],
            LABEL_STATE: record.get("state") or "active",
            LABEL_EXPIRES: expires_label(record),
            "app.kubernetes.io/managed-by": "time-limited-access",
        },
        "annotations": {ANNOTATION_SUBJECT: subject["name"]},
    }
    if resource_version:
        md["resourceVersion"] = resource_version
    return {"apiVersion": "v1", "kind": "ConfigMap", "metadata": md,
            "data": {DATA_KEY: json.dumps(record, indent=2)}}


def from_configmap(cm: Dict[str, Any]) -> Dict[str, Any]:
    raw = (cm.get("data") or {}).get(DATA_KEY)
    name = (cm.get("metadata") or {}).get("name", "?")
    if not raw:
        raise RecordError("configmap %s has no %s" % (name, DATA_KEY))
    try:
        record = json.loads(raw)
    except ValueError as e:
        raise RecordError("configmap %s: %s is not JSON: %s" % (name, DATA_KEY, e))
    if not isinstance(record, dict) or "subject" not in record:
        raise RecordError("configmap %s: %s has no subject" % (name, DATA_KEY))
    return normalize(record)


# ---------------------------------------------------------------------------------------------------------------
# reads
# ---------------------------------------------------------------------------------------------------------------
# The ConfigMap this run last read or wrote, per record (ctx.cache "core:cm:<name>"). mutate() tries its replace
# with that resourceVersion first instead of reading the record again: one `oc` call per save instead of two.
# Someone else's write in between makes the replace fail with Conflict, and mutate then reads it as before.
_CM_CACHE = "core:cm:"


def _remember_cm(ctx: Any, cmn: str, cm: Optional[Dict[str, Any]]) -> None:
    cache = getattr(ctx, "cache", None)
    if cache is None:
        return
    if cm and (cm.get("metadata") or {}).get("resourceVersion") and (cm.get("data") or {}).get(DATA_KEY):
        cache[_CM_CACHE + cmn] = cm
    else:
        cache.pop(_CM_CACHE + cmn, None)


def _remembered_cm(ctx: Any, cmn: str) -> Optional[Dict[str, Any]]:
    cache = getattr(ctx, "cache", None)
    return None if cache is None else cache.get(_CM_CACHE + cmn)


def get_record(ctx: Any, kind: str, name: str) -> Optional[Dict[str, Any]]:
    cm = ctx.kube.get("configmap", cm_name(kind, name), namespace(ctx))
    if not ctx.dry_run:
        _remember_cm(ctx, cm_name(kind, name), cm)
    if cm is None:
        return None
    record = from_configmap(cm)
    if record["subject"].get("name") != name:  # hash collision on a 5-char prefix: practically never
        raise RecordError("configmap %s belongs to %r, not %r" % (cm_name(kind, name), record["subject"], name))
    return record


def find_records(ctx: Any, name: str, kind: Optional[str] = None) -> List[Dict[str, Any]]:
    """Records for `name` (one per kind, or just `kind`)."""
    out = []
    for k in ([kind] if kind else list(KINDS)):
        rec = get_record(ctx, k, name)
        if rec is not None:
            out.append(rec)
    return out


def list_records(ctx: Any, kind: Optional[str] = None, state: Optional[str] = None,
                 bad: Optional[List[Dict[str, Any]]] = None) -> List[Dict[str, Any]]:
    """Every record (of `kind`, in `state`). A record ConfigMap whose record.json can't be read is skipped with a
    [WARN]; pass a list as `bad` to get {"cm", "kind", "subject", "error"} for each one (callers that must not
    read "skipped" as "no record": the guard, the local copy)."""
    selector = RECORD_SELECTOR
    if kind:
        selector += ",%s=%s" % (LABEL_KIND, kind)
    out = []
    for cm in ctx.kube.list("configmap", namespace=namespace(ctx), selector=selector):
        try:
            rec = from_configmap(cm)
        except RecordError as e:
            ctx.log("WARN", str(e))
            if bad is not None:
                md = cm.get("metadata") or {}
                bad.append({"cm": md.get("name"), "kind": (md.get("labels") or {}).get(LABEL_KIND),
                            "subject": (md.get("annotations") or {}).get(ANNOTATION_SUBJECT), "error": str(e)})
            continue
        if state and rec.get("state") != state:
            continue
        out.append(rec)
    return out


# ---------------------------------------------------------------------------------------------------------------
# writes
# ---------------------------------------------------------------------------------------------------------------
def ensure_namespace(ctx: Any) -> None:
    """Creates the records namespace when it is missing (local only; the watcher install also creates it)."""
    ns = namespace(ctx)
    if ctx.dry_run or ctx.mode == "pod":
        return
    if ctx.kube.get("namespace", ns) is not None:
        return
    try:
        ctx.kube.create({"apiVersion": "v1", "kind": "Namespace",
                         "metadata": {"name": ns, "labels": {PREFIX + "/component": "records"}}})
        ctx.log("INFO", "created namespace %s for the access records" % ns)
    except AlreadyExists:
        pass


def create_record(ctx: Any, record: Dict[str, Any]) -> Dict[str, Any]:
    """Stores a new record. Raises AlreadyExists when one is there."""
    record = normalize(record)
    if ctx.dry_run:
        ctx.log("INFO", "[DRY-RUN] would create record %s" % record_cm_name(record))
        return record
    ensure_namespace(ctx)
    try:
        _remember_cm(ctx, record_cm_name(record), ctx.kube.create(to_configmap(record, namespace(ctx))))
    except KubeError:
        _remember_cm(ctx, record_cm_name(record), None)
        raise
    mirror_write(ctx, record)
    return record


def mutate(ctx: Any, kind: str, name: str, fn: Callable[[Dict[str, Any]], Optional[Dict[str, Any]]],
           base: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Read -> fn(record) -> replace, retrying CONFLICT_RETRIES times on Conflict. Returns the stored record.

    fn changes the record in place (or returns a new one). In dry run nothing is written: fn runs on a copy of
    `base` when given (so a chain of dry-run steps sees its own earlier changes), else on the stored record.
    """
    ns = namespace(ctx)
    cmn = cm_name(kind, name)
    if ctx.dry_run:
        current = copy.deepcopy(base) if base is not None else get_record(ctx, kind, name)
        if current is None:
            raise RecordMissing("no record for %s %s" % (kind, name))
        result = fn(current)
        return normalize(result if isinstance(result, dict) else current)
    last = None  # type: Optional[Exception]
    for _attempt in range(CONFLICT_RETRIES + 1):
        cm = _remembered_cm(ctx, cmn) if last is None else None
        if cm is None:
            cm = ctx.kube.get("configmap", cmn, ns)
        if cm is None:
            raise RecordMissing("no record for %s %s" % (kind, name))
        record = from_configmap(copy.deepcopy(cm))
        result = fn(record)
        record = normalize(result if isinstance(result, dict) else record)
        try:
            stored = ctx.kube.replace(to_configmap(record, ns, (cm.get("metadata") or {}).get("resourceVersion")))
        except Conflict as e:
            last = e
            _remember_cm(ctx, cmn, None)
            ctx.log("DEBUG", "record %s changed while writing; retrying" % cmn)
            continue
        except KubeError:
            _remember_cm(ctx, cmn, None)
            raise
        _remember_cm(ctx, cmn, stored)
        mirror_write(ctx, record)
        return record
    raise RecordError("record %s kept changing while writing (%s)" % (cmn, last))


def persist(ctx: Any, record: Dict[str, Any], fields: Iterable[str], events: Iterable[Dict[str, Any]] = ()) -> \
        Dict[str, Any]:
    """Writes the given fields of an in-memory record (plus history events) onto the stored one.

    Only these fields are copied, so a concurrent change to other fields (an extend while a sweep runs) survives.
    The events are appended to the in-memory record too.
    """
    fields = list(fields)
    events = list(events)
    for e in events:
        add_history(record, e)
    subject = record["subject"]

    def apply(r: Dict[str, Any]) -> None:
        for f in fields:
            r[f] = copy.deepcopy(record.get(f))
        for e in events:
            add_history(r, e)

    return mutate(ctx, subject["kind"], subject["name"], apply, base=record)


def delete_record(ctx: Any, kind: str, name: str, keep_mirror: bool = False) -> bool:
    """Removes the record. keep_mirror=True leaves its local copy: a purged tombstone's copy is what the shell
    hooks (tla_mirror_deleted) use to keep a deleted user from being created again."""
    cmn = cm_name(kind, name)
    if ctx.dry_run:
        ctx.log("INFO", "[DRY-RUN] would delete record %s" % cmn)
        return ctx.kube.get("configmap", cmn, namespace(ctx)) is not None
    _remember_cm(ctx, cmn, None)
    gone = ctx.kube.delete("configmap", cmn, namespace(ctx))
    if not keep_mirror:
        mirror_remove(ctx, cmn)
    return gone


# ---------------------------------------------------------------------------------------------------------------
# local mirror ($TLA_LOCAL_MIRROR_DIR)
# ---------------------------------------------------------------------------------------------------------------
def mirror_dir(ctx: Any) -> Optional[str]:
    d = (ctx.env.get("TLA_LOCAL_MIRROR_DIR") or "").strip()
    if not d or ctx.mode == "pod":
        return None
    return d


def _ensure_dir(d: str) -> None:
    os.makedirs(d, mode=0o700, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass


def mirror_write(ctx: Any, record: Dict[str, Any]) -> None:
    d = mirror_dir(ctx)
    if not d or ctx.dry_run:
        return
    try:
        _ensure_dir(d)
        path = os.path.join(d, record_cm_name(record) + ".json")
        tmp = path + ".tmp"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump(record, fh, indent=2)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError as e:
        ctx.log("WARN", "could not write the local record copy in %s: %s" % (d, e))


def mirror_remove(ctx: Any, cmn: str) -> None:
    d = mirror_dir(ctx)
    if not d or ctx.dry_run:
        return
    try:
        os.remove(os.path.join(d, cmn + ".json"))
    except OSError:
        pass


def mirror_refresh(ctx: Any, records: List[Dict[str, Any]], keep_names: Iterable[str] = (),
                   keep_if: Optional[Callable[[Dict[str, Any]], bool]] = None) -> None:
    """Rewrites the mirror from a full listing and removes copies of records that are gone.

    Never removed: the copies named in keep_names (cm names of records that exist but could not be read: the copy
    is the only readable one), and copies for which keep_if(copy) is True (tombstones: once the watcher purges a
    deleted user's record, the copy is what keeps the shell hooks from creating the user again). A copy that can't
    be read is left alone too."""
    d = mirror_dir(ctx)
    if not d or ctx.dry_run:
        return
    keep = set(n + ".json" for n in keep_names if n)
    for r in records:
        mirror_write(ctx, r)
        keep.add(record_cm_name(r) + ".json")
    try:
        for f in os.listdir(d):
            if not (f.startswith("tla-") and f.endswith(".json")) or f in keep:
                continue
            path = os.path.join(d, f)
            if keep_if is not None:
                try:
                    with open(path) as fh:
                        copy_rec = normalize(json.load(fh))
                except (OSError, ValueError, AttributeError, TypeError):
                    continue
                if keep_if(copy_rec):
                    continue
            os.remove(path)
    except OSError:
        pass


def mirror_read(ctx: Any) -> List[Dict[str, Any]]:
    d = (ctx.env.get("TLA_LOCAL_MIRROR_DIR") or "").strip()
    if not d:
        raise RecordError("no local copy: TLA_LOCAL_MIRROR_DIR is not set")
    if not os.path.isdir(d):
        return []
    out = []
    for f in sorted(os.listdir(d)):
        if not (f.startswith("tla-") and f.endswith(".json")):
            continue
        try:
            with open(os.path.join(d, f)) as fh:
                out.append(normalize(json.load(fh)))
        except (OSError, ValueError) as e:
            ctx.log("WARN", "skipping local copy %s: %s" % (f, e))
    return out


# ---------------------------------------------------------------------------------------------------------------
# held logins (Secret tla-held-logins, key = cm-name, value = the htpasswd bcrypt line)
# ---------------------------------------------------------------------------------------------------------------
def held_login_get(ctx: Any, key: str) -> Optional[str]:
    data = ctx.kube.secret_data(HELD_SECRET, namespace(ctx)) or {}
    return data.get(key) or None


def held_login_put(ctx: Any, key: str, line: str) -> None:
    """Stores one held htpasswd line. Never logs the line."""
    if ctx.dry_run:
        ctx.log("INFO", "[DRY-RUN] would keep the htpasswd line of %s in secret %s" % (key, HELD_SECRET))
        return
    ns = namespace(ctx)
    value = base64.b64encode(line.encode("utf-8")).decode("ascii")
    if ctx.kube.get("secret", HELD_SECRET, ns) is None:
        ensure_namespace(ctx)
        try:
            ctx.kube.create({"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
                             "metadata": {"name": HELD_SECRET, "namespace": ns,
                                          "labels": {PREFIX + "/component": "held-logins"}},
                             "data": {key: value}})
            return
        except AlreadyExists:
            pass
    # get + replace, never patch: `oc patch -p <body>` would put the line on oc's command line (visible in ps);
    # replace sends the object on stdin. Conflict: someone else wrote in between, so read it again.
    for attempt in range(CONFLICT_RETRIES + 1):
        cur = ctx.kube.get("secret", HELD_SECRET, ns)
        if cur is None:
            raise NotFound("secret %s/%s disappeared while storing a held login" % (ns, HELD_SECRET))
        cur["data"] = dict(cur.get("data") or {})
        cur["data"][key] = value
        try:
            ctx.kube.replace(cur)
            return
        except Conflict:
            if attempt >= CONFLICT_RETRIES:
                raise


def held_login_delete(ctx: Any, key: str) -> None:
    if ctx.dry_run:
        ctx.log("INFO", "[DRY-RUN] would drop the held htpasswd line of %s" % key)
        return
    try:
        ctx.kube.patch("secret", HELD_SECRET, {"data": {key: None}}, namespace=namespace(ctx))
    except NotFound:
        pass
    except KubeError as e:
        if "not found" not in str(e).lower():
            raise
