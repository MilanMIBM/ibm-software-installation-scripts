"""OpenShift adapter of the time-limited-access engine (plan §5.1, contract §A).

User
  discover    groups (IdP-synced ones flagged), RoleBindings / ClusterRoleBindings naming the user directly,
              identities, whether an htpasswd line exists, how many OAuth access tokens are live
  deactivate  remove the user from every group, take the user out of every binding that names them (a binding
              that names only them is deleted; one shared with other subjects loses just this subject), delete
              their OAuth access tokens. With lock_login, also move their htpasswd line into Secret
              tla-held-logins. The account and (without lock_login) the password stay.
  reactivate  local only: re-add the groups that still exist, recreate the bindings, put the held line back
  delete      remove the htpasswd line, delete the identities and the User (by name, even if .identities is
              stale), delete tokens, remove from groups, take the user out of every binding

Group
  discover    members, bindings labelled guest-admin/group=<g> plus any binding with the group as a subject,
              the guest admission policy <g>-no-secret-workloads, the workspace namespace (RoleBinding <g>-admin)
  deactivate  take the group out of those bindings (snapshot kept), delete the members' tokens; the group, its
              members and the admission policy stay
  reactivate  replay the snapshot; for a guest template group, print how to re-apply the template
  delete      bindings, the group, the admission policy and its binding; the workspace namespace only when the
              record has delete_workspace

Guest workspace (the template gives the group `admin` in WORKSPACE_NAMESPACE, so guests can bind roles there to
any subject, ServiceAccounts included)
  group deactivate / delete (workspace kept)
              every RoleBinding in the workspace the template did not make is removed (snapshot kept on deactivate);
              OpenShift's default ones (system:image-pullers, -builders, -deployers) only lose subjects a guest added.
              ServiceAccount tokens made there keep authenticating but lose those rights.
  user deactivate / delete
              in the workspaces of the user's guest groups (still granted to the group), subjects that hold every
              logged-in user (system:authenticated, system:authenticated:oauth, system:unauthenticated) are taken
              out; grants to ServiceAccounts are reported (they can't be traced to one guest)

Snapshot entries are merged into the snapshot as each binding changes, so a later step that raises still leaves
them in the partial snapshot that _keep_partial stores.

Every step is idempotent: something already gone counts as done. In dry run nothing is written; each change is
logged as "[DRY-RUN] would ...". Group and Secret changes use replace (the sweeper's RBAC has update, not patch)
with a resourceVersion and retry on Conflict. Nothing here prints an htpasswd line or any secret value.

Per-run cache (ctx.cache, keys "ocp:..."): every `oc` call is a process, and in the CPU-limited sweeper pod the
cluster-wide lists (RoleBindings in every namespace, ClusterRoleBindings, Groups, OAuth access tokens, Identities)
dominate the run. Each is listed once per run; Users and the OAuth config are read once per name. This adapter's own
writes update the cached copies, so later steps of the same run (a group, then its members) see them. A replace
starts from the cached object (it carries a resourceVersion); a Conflict re-reads the object as before. Secrets are
not cached. Two writes never trust the cache, because a sweep can run for many minutes: OAuth access tokens are
listed again right before they are deleted (a login during the run must end too), and a binding is read again right
before it is deleted for naming only this subject (`oc delete` has no resourceVersion precondition).

Python 3.9 compatible, standard library only.
"""
from __future__ import annotations

import base64
import copy
from typing import Any, Callable, Dict, List, Optional, Tuple

from tla_adapters import Adapter, AdapterError
from tla_kube import CLUSTER_SCOPED, AlreadyExists, Conflict, KubeError, NotFound, normalize_kind, resource_of
import tla_store
import tla_time

GROUP_LABEL = "guest-admin/group"
POLICY_SUFFIX = "-no-secret-workloads"
OCP_CONFIG_NS = "openshift-config"
HTPASSWD_KEY = "htpasswd"
DEFAULT_HTPASSWD_SECRET = "local-users-htpasswd"
SELF_PROVISIONERS = "self-provisioners"
IDP_GENERATED_ANNOTATION = "oauth.openshift.io/generated"
IDP_LABEL_PREFIX = "oauth.openshift.io/idp."
RETRIES = 3

# Server-set metadata dropped from snapshotted objects so they can be created again.
_SERVER_METADATA = ("uid", "resourceVersion", "creationTimestamp", "managedFields", "generation", "selfLink",
                    "deletionTimestamp", "deletionGracePeriodSeconds")

BINDING_KINDS = ("rolebinding", "clusterrolebinding")

# RoleBindings OpenShift puts in every namespace: name -> (ClusterRole, subjects it gives them as (kind, name), where
# "{ns}" is the namespace). The workspace sweep keeps them, minus any subject a guest added.
DEFAULT_NS_BINDINGS = {
    "system:image-pullers": ("system:image-puller", (("Group", "system:serviceaccounts:{ns}"),)),
    "system:image-builders": ("system:image-builder", (("ServiceAccount", "builder"),)),
    "system:deployers": ("system:deployer", (("ServiceAccount", "deployer"),)),
}
# Virtual groups that hold every logged-in user (or anyone): a grant to one of them in a guest workspace reaches a
# deactivated guest as soon as they log in again.
BROAD_GROUPS = ("system:authenticated", "system:authenticated:oauth", "system:unauthenticated")
# Never treated as a guest workspace, whatever a record says.
_NEVER_WORKSPACE_PREFIXES = ("openshift", "kube-")

# ctx.cache keys (contract: adapters prefix their keys; "ocp:" is this adapter's)
CACHE_LIST = "ocp:list:"            # + resource name -> {(namespace or "", name): object}, from one full list
CACHE_USERS = "ocp:users"           # user name -> User object or None
CACHE_OAUTH = "ocp:oauth"           # (OAuth CR "cluster" or None, error text or None)
CACHE_HT_SOURCES = "ocp:htpasswd_sources"
_MISSING = object()

# Same list as tla.STATIC_PROTECTED (not imported: tla.py is the entry script). Group deactivation never ends the
# sessions of these accounts, nor of $CPD_USERNAME / $OCP_USERNAME, nor of system:* users.
PROTECTED_USERS = ("kubeadmin", "kube:admin", "cpadmin", "admin")


# ---------------------------------------------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------------------------------------------
def _md(obj: Dict[str, Any]) -> Dict[str, Any]:
    return obj.get("metadata") or {}


def clean_object(obj: Dict[str, Any]) -> Dict[str, Any]:
    """A copy of obj without server metadata and status, ready to be created again."""
    out = copy.deepcopy(obj)
    md = out.setdefault("metadata", {})
    for k in _SERVER_METADATA:
        md.pop(k, None)
    out.pop("status", None)
    return out


def binding_ref(obj: Dict[str, Any]) -> str:
    """'ClusterRoleBinding/name' or 'RoleBinding/ns/name', for logs and summaries."""
    md = _md(obj)
    ns = md.get("namespace")
    return "%s/%s%s" % (obj.get("kind") or "Binding", (ns + "/") if ns else "", md.get("name", "?"))


def _binding_summary(obj: Dict[str, Any]) -> Dict[str, Any]:
    md = _md(obj)
    rr = obj.get("roleRef") or {}
    return {"kind": obj.get("kind"), "namespace": md.get("namespace"), "name": md.get("name"),
            "role": "%s/%s" % (rr.get("kind", "ClusterRole"), rr.get("name", "?"))}


def _subject_is(kind: str, name: str) -> Callable[[Dict[str, Any]], bool]:
    def match(s: Dict[str, Any]) -> bool:
        return (s or {}).get("kind") == kind and (s or {}).get("name") == name
    return match


def _is_idp_synced(group: Dict[str, Any]) -> bool:
    md = _md(group)
    if str((md.get("annotations") or {}).get(IDP_GENERATED_ANNOTATION, "")).lower() == "true":
        return True
    return any(k.startswith(IDP_LABEL_PREFIX) for k in (md.get("labels") or {}))


def _idp_of(group: Dict[str, Any]) -> str:
    for k in (_md(group).get("labels") or {}):
        if k.startswith(IDP_LABEL_PREFIX):
            return k[len(IDP_LABEL_PREFIX):]
    return "an identity provider"


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _unb64(value: Optional[str]) -> str:
    try:
        return base64.b64decode(value or "").decode("utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        return ""


def _line_user(line: str) -> str:
    return line.split(":", 1)[0]


def _cache_key(res: str, name: str, namespace: Optional[str]) -> Tuple[str, str]:
    return ("" if res in CLUSTER_SCOPED else (namespace or "")), name or ""


# ---------------------------------------------------------------------------------------------------------------
# the adapter
# ---------------------------------------------------------------------------------------------------------------
class OpenShiftAdapter(Adapter):
    name = "openshift"
    derived_from = None

    def applies(self, ctx: Any) -> bool:
        return True  # this engine only runs on OpenShift

    # ===========================================================================================================
    # dispatch
    # ===========================================================================================================
    def discover(self, ctx: Any, subject: Dict[str, str]) -> Optional[Dict[str, Any]]:
        if subject["kind"] == "group":
            return self._discover_group(ctx, subject["name"])
        return self._discover_user(ctx, subject["name"])

    def deactivate(self, ctx: Any, subject: Dict[str, str], record: Dict[str, Any]) -> Dict[str, Any]:
        if subject["kind"] == "group":
            return self._deactivate_group(ctx, subject["name"], record)
        return self._deactivate_user(ctx, subject["name"], record)

    def reactivate(self, ctx: Any, subject: Dict[str, str], snapshot: Any, record: Dict[str, Any]) -> None:
        Adapter.reactivate(self, ctx, subject, snapshot, record)  # raises LocalOnly in pod mode
        snapshot = snapshot or {}
        if subject["kind"] == "group":
            self._reactivate_group(ctx, subject["name"], snapshot, record)
        else:
            self._reactivate_user(ctx, subject["name"], snapshot, record)

    def delete(self, ctx: Any, subject: Dict[str, str], record: Dict[str, Any]) -> None:
        if subject["kind"] == "group":
            self._delete_group(ctx, subject["name"], record)
        else:
            self._delete_user(ctx, subject["name"], record)

    def group_members(self, ctx: Any, group: str) -> Optional[List[str]]:
        g = self._get(ctx, "group", group, via_list=True)
        if g is None:
            return None  # the engine then uses the members recorded at the last discovery
        return [str(u) for u in (g.get("users") or [])]

    # ===========================================================================================================
    # shared reads
    # ===========================================================================================================
    # -- per-run cache (see the module docstring). Cached objects are shared: callers read them, never change them.
    @staticmethod
    def _list(ctx: Any, kind: str) -> List[Dict[str, Any]]:
        """Every object of a kind (all namespaces for a namespaced kind), listed once per run."""
        res = normalize_kind(kind)
        idx = ctx.cache.get(CACHE_LIST + res)
        if idx is None:
            items = ctx.kube.list(kind) if res in CLUSTER_SCOPED else ctx.kube.list(kind, all_namespaces=True)
            idx = {}
            for o in items:
                md = _md(o)
                idx[_cache_key(res, md.get("name", ""), md.get("namespace"))] = o
            ctx.cache[CACHE_LIST + res] = idx
        return [idx[k] for k in sorted(idx)]

    @staticmethod
    def _cached(ctx: Any, kind: str, name: str, namespace: Optional[str] = None) -> Any:
        """The cached object, None when the cache knows it is absent, _MISSING when the cache doesn't know."""
        res = normalize_kind(kind)
        if res == normalize_kind("user"):
            return (ctx.cache.get(CACHE_USERS) or {}).get(name, _MISSING)
        idx = ctx.cache.get(CACHE_LIST + res)
        if idx is None:
            return _MISSING
        return idx.get(_cache_key(res, name, namespace))

    @staticmethod
    def _note(ctx: Any, kind: str, name: str, namespace: Optional[str], obj: Optional[Dict[str, Any]]) -> None:
        """Records what the cluster now holds for one object (None: gone) in whatever cache covers its kind."""
        res = normalize_kind(kind)
        if res == normalize_kind("user"):
            ctx.cache.setdefault(CACHE_USERS, {})[name] = copy.deepcopy(obj)
            return
        idx = ctx.cache.get(CACHE_LIST + res)
        if idx is None:
            return
        key = _cache_key(res, name, namespace)
        if obj is None:
            idx.pop(key, None)
        else:
            idx[key] = copy.deepcopy(obj)

    @staticmethod
    def _forget(ctx: Any, kind: str) -> None:
        """Drops a kind's cached list (the next read lists it again)."""
        ctx.cache.pop(CACHE_LIST + normalize_kind(kind), None)

    def _get(self, ctx: Any, kind: str, name: str, namespace: Optional[str] = None,
             via_list: bool = False) -> Optional[Dict[str, Any]]:
        """One object, from the cache when it knows; via_list fills the kind's list cache instead of a get."""
        hit = self._cached(ctx, kind, name, namespace)
        if hit is _MISSING and via_list:
            self._list(ctx, kind)
            hit = self._cached(ctx, kind, name, namespace)
        if hit is not _MISSING:
            return hit
        obj = ctx.kube.get(kind, name, namespace)
        self._note(ctx, kind, name, namespace, obj)
        return obj

    def _bindings(self, ctx: Any) -> List[Dict[str, Any]]:
        return self._list(ctx, "rolebinding") + self._list(ctx, "clusterrolebinding")

    def _user_groups(self, ctx: Any, user: str) -> List[Dict[str, Any]]:
        return [g for g in self._list(ctx, "group") if user in (g.get("users") or [])]

    @staticmethod
    def _me(ctx: Any) -> str:
        """The logged-in user in a local run ("" in the pod or when unknown). The pod runs as a ServiceAccount,
        whose credentials are not OAuth access tokens, so only a local run can end its own session."""
        if ctx.mode != "local":
            return ""
        try:
            return ctx.kube.whoami() or ""
        except KubeError:
            return ""

    def _refuse_self(self, ctx: Any, user: str, action: str) -> None:
        """Contract §C: the current whoami is never acted on, even with --force. The engine checks this in set and
        deactivate; this also covers the paths that skip that check (cascade, sweep)."""
        me = self._me(ctx)
        if me and user == me:
            raise AdapterError("openshift: refusing to %s %s: that is you (oc whoami); it would end this run's own "
                               "session halfway. Run it as another cluster admin." % (action, user))

    def _spared_members(self, ctx: Any, members: List[str]) -> List[str]:
        """Members whose sessions a group action leaves alone: you (local run) and the protected admin accounts."""
        keep = set(PROTECTED_USERS)
        for key in ("CPD_USERNAME", "OCP_USERNAME"):
            v = (ctx.env.get(key) or "").strip()
            if v:
                keep.add(v)
        me = self._me(ctx)
        if me:
            keep.add(me)
        return sorted(m for m in set(members) if m in keep or m.startswith("system:"))

    def _user_tokens(self, ctx: Any, users: List[str]) -> List[Dict[str, Any]]:
        wanted = set(users)
        if not wanted:
            return []
        return [t for t in self._list(ctx, "oauthaccesstoken") if t.get("userName") in wanted]

    def _identities(self, ctx: Any, user: str, user_obj: Optional[Dict[str, Any]]) -> List[str]:
        names = [str(i) for i in ((user_obj or {}).get("identities") or [])]
        for ident in self._list(ctx, "identity"):
            if ((ident.get("user") or {}).get("name")) == user:
                n = _md(ident).get("name")
                if n and n not in names:
                    names.append(n)
        return names

    @staticmethod
    def _oauth(ctx: Any) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
        """(the OAuth CR "cluster" or None, why it could not be read or None), read once per run."""
        got = ctx.cache.get(CACHE_OAUTH)
        if got is None:
            try:
                got = (ctx.kube.get("oauth", "cluster"), None)
            except KubeError as e:  # the sweeper may not be allowed to read it
                got = (None, str(e))
            ctx.cache[CACHE_OAUTH] = got
        return got

    @staticmethod
    def _htpasswd_idps(oauth: Optional[Dict[str, Any]]) -> List[Tuple[Optional[str], str]]:
        found = []  # type: List[Tuple[Optional[str], str]]
        for idp in ((oauth or {}).get("spec") or {}).get("identityProviders") or []:
            if idp.get("type") != "HTPasswd":
                continue
            sec = (((idp.get("htpasswd") or {}).get("fileData")) or {}).get("name")
            if sec and all(sec != s for _, s in found):
                found.append((idp.get("name"), sec))
        return found

    def _htpasswd_sources(self, ctx: Any) -> List[Tuple[Optional[str], str]]:
        """(identity provider name or None, secret name) for each htpasswd secret in openshift-config (contract §A):
        the HTPasswd providers of the OAuth CR, else $HTPASSWD_SECRET_NAME (default local-users-htpasswd) when that
        secret exists, else nothing. Worked out once per run."""
        oauth, err = self._oauth(ctx)
        if err is not None:  # fall back to the named secret
            ctx.log("DEBUG", "openshift: could not read the OAuth config (%s); using HTPASSWD_SECRET_NAME" % err)
        cached = ctx.cache.get(CACHE_HT_SOURCES)
        if cached is not None:
            return list(cached)
        found = self._htpasswd_idps(oauth)
        if not found:
            name = ctx.env.get("HTPASSWD_SECRET_NAME") or DEFAULT_HTPASSWD_SECRET
            if ctx.kube.get("secret", name, OCP_CONFIG_NS) is not None:
                found = [(None, name)]
        ctx.cache[CACHE_HT_SOURCES] = list(found)
        return found

    def _rollout_note(self, ctx: Any, secrets: List[str]) -> str:
        """When a changed htpasswd secret takes effect: only a secret an HTPasswd identity provider of the OAuth
        config names is rolled out (by the authentication operator, in a few minutes); any other is not used for
        logins at all yet."""
        refs = ", ".join("%s/%s" % (OCP_CONFIG_NS, s) for s in secrets)
        oauth, err = self._oauth(ctx)
        if err is not None:
            return ("the OAuth config could not be read; if an HTPasswd identity provider uses %s, the authentication "
                    "operator takes a few minutes to roll this out" % refs)
        used = set(s for _, s in self._htpasswd_idps(oauth))
        inuse = [s for s in secrets if s in used]
        unused = [s for s in secrets if s not in used]
        parts = []
        if inuse:
            parts.append("the authentication operator takes a few minutes to roll this out" + (
                " for %s" % ", ".join("%s/%s" % (OCP_CONFIG_NS, s) for s in inuse) if unused else ""))
        if unused:
            parts.append("the login provider does not use secret %s yet (no HTPasswd identity provider in the OAuth "
                         "config names it)" % ", ".join("%s/%s" % (OCP_CONFIG_NS, s) for s in unused))
        return "; ".join(parts)

    def _htpasswd_line(self, ctx: Any, secret: str, user: str) -> Optional[str]:
        obj = ctx.kube.get("secret", secret, OCP_CONFIG_NS)
        if obj is None:
            return None
        for line in _unb64((obj.get("data") or {}).get(HTPASSWD_KEY)).splitlines():
            if line and _line_user(line) == user:
                return line
        return None

    # ===========================================================================================================
    # shared writes (all skip in dry run)
    # ===========================================================================================================
    def _would(self, ctx: Any, what: str) -> bool:
        """True (and logs) when this is a dry run, so the caller skips the write."""
        if ctx.dry_run:
            ctx.log("INFO", "[DRY-RUN] would %s" % what)
            return True
        return False

    def _update(self, ctx: Any, kind: str, name: str, namespace: Optional[str],
                change: Callable[[Dict[str, Any]], bool], what: str) -> bool:
        """get -> change(obj) -> replace, retried on Conflict. change returns False when nothing needs doing.

        Returns True when the object was (or, in dry run, would be) changed; False when absent or unchanged."""
        last = None  # type: Optional[Exception]
        hit = self._cached(ctx, kind, name, namespace)
        for attempt in range(RETRIES + 1):
            if attempt == 0 and hit is not _MISSING and hit is not None:
                obj = copy.deepcopy(hit)  # carries its resourceVersion; a stale one ends in Conflict and a re-read
            else:
                obj = ctx.kube.get(kind, name, namespace)
                self._note(ctx, kind, name, namespace, obj)
            if obj is None or not change(obj):
                return False
            if self._would(ctx, what):
                return True
            try:
                self._note(ctx, kind, name, namespace, ctx.kube.replace(obj) or obj)
                return True
            except Conflict as e:
                last = e
                continue
            except NotFound:
                self._note(ctx, kind, name, namespace, None)
                return False
        raise AdapterError("openshift: %s: kept changing while writing (%s)" % (what, last))

    def _remove_from_group(self, ctx: Any, group: str, user: str) -> bool:
        def change(g: Dict[str, Any]) -> bool:
            users = list(g.get("users") or [])
            if user not in users:
                return False
            g["users"] = [u for u in users if u != user]
            return True
        return self._update(ctx, "group", group, None, change, "remove %s from group %s" % (user, group))

    def _add_to_group(self, ctx: Any, group: str, user: str) -> bool:
        def change(g: Dict[str, Any]) -> bool:
            users = list(g.get("users") or [])
            if user in users:
                return False
            g["users"] = users + [user]
            return True
        return self._update(ctx, "group", group, None, change, "add %s to group %s" % (user, group))

    def _delete(self, ctx: Any, kind: str, name: str, namespace: Optional[str], what: str) -> bool:
        if self._would(ctx, "delete %s" % what):
            return True
        try:
            gone = ctx.kube.delete(kind, name, namespace)
        except NotFound:
            gone = False
        self._note(ctx, kind, name, namespace, None)
        return gone

    def _delete_tokens(self, ctx: Any, users: List[str]) -> int:
        # Listed again here, not taken from the run's cache: a sweep can run for many minutes, and a session started
        # after the first list (a login while earlier records were worked on) must end too. A deactivated record is
        # not swept again, so a token missed now would outlive the deactivation.
        if users:
            self._forget(ctx, "oauthaccesstoken")
        tokens = self._user_tokens(ctx, users)
        if not tokens:
            return 0
        # Token object names are hashes of the token; still, only the count is logged.
        if self._would(ctx, "delete %d OAuth access token(s) of %s" % (len(tokens), ", ".join(sorted(set(users))))):
            return len(tokens)
        n = 0
        for t in tokens:
            tname = _md(t).get("name", "")
            try:
                if ctx.kube.delete("oauthaccesstoken", tname):
                    n += 1
            except NotFound:
                pass
            self._note(ctx, "oauthaccesstoken", tname, None, None)
        if n:
            ctx.log("INFO", "openshift: ended %d session(s) of %s" % (n, ", ".join(sorted(set(users)))))
        return n

    def _take_out_of_binding(self, ctx: Any, obj: Dict[str, Any], match: Callable[[Dict[str, Any]], bool],
                             whole: bool = False, deferred: Optional[List[str]] = None) -> Optional[Dict[str, Any]]:
        """Removes the matching subject from one binding. A binding left with no other subject (or whole=True,
        for bindings that belong to the subject) is deleted. Returns the snapshot entry, None if nothing changed.

        Taking one subject out of a shared binding is an update, which needs bind/escalate on its role; the
        sweeper has neither on purpose. When that is refused and `deferred` is a list, the binding is left as it is
        with a WARN and its ref appended, so the caller can finish the other steps and then fail (adapter stays
        pending until a local run). Without `deferred` the refusal raises AdapterError at once.

        Entry: {"action": "deleted"|"subject_removed", "object": <full binding minus server metadata>,
                "subjects": [the removed subjects]}"""
        md = _md(obj)
        kind = resource_of(obj)
        name, ns = md.get("name", ""), md.get("namespace")
        subjects = list(obj.get("subjects") or [])
        keep = [s for s in subjects if not match(s)]
        if not whole and not keep:
            # About to delete the binding because the (per-run cached) copy names only this subject. The cache can
            # be many minutes old, and `oc delete` has no resourceVersion precondition, so read it again: a subject
            # added since (oc adm policy add-role-to-user ...) must keep its access, and the snapshot must hold the
            # binding as it is now.
            fresh = ctx.kube.get(kind, name, ns)
            self._note(ctx, kind, name, ns, fresh)
            if fresh is None:
                return None
            obj = fresh
            subjects = list(obj.get("subjects") or [])
            keep = [s for s in subjects if not match(s)]
        removed = [s for s in subjects if match(s)]
        if not removed and not whole:
            return None
        ref = binding_ref(obj)
        entry = {"object": clean_object(obj), "subjects": removed}
        if whole or not keep:
            entry["action"] = "deleted"
            if self._delete(ctx, kind, name, ns, ref):
                ctx.log("INFO", "openshift: deleted %s" % ref)
                return entry
            return None
        entry["action"] = "subject_removed"

        def change(o: Dict[str, Any]) -> bool:
            cur = list(o.get("subjects") or [])
            if not any(match(s) for s in cur):
                return False
            o["subjects"] = [s for s in cur if not match(s)]
            return True
        try:
            changed = self._update(ctx, kind, name, ns, change, "remove %s from %s" % (
                ", ".join("%s %s" % (s.get("kind"), s.get("name")) for s in removed), ref))
        except KubeError as e:
            # Changing a binding needs bind/escalate on its role; the sweeper has neither on purpose.
            if deferred is not None:
                ctx.log("WARN", "openshift: %s also names other subjects, and taking only %s out of it was refused "
                                "(%s); left for a local run" % (ref, ", ".join(str(s.get("name")) for s in removed), e))
                deferred.append(ref)
                return None
            raise AdapterError("openshift: %s also names other subjects, so only this one can be taken out, and that "
                               "was refused (%s). Run the action locally as cluster-admin." % (ref, e))
        if changed:
            ctx.log("INFO", "openshift: took %s out of %s (its other subjects keep it)" % (
                ", ".join(str(s.get("name")) for s in removed), ref))
            return entry
        return None

    @staticmethod
    def _raise_deferred(what: str, deferred: List[str]) -> None:
        if deferred:
            raise AdapterError("openshift: %s is still named in %d shared binding(s) (%s): taking only this subject "
                               "out of them was refused. Run manage_time_limited_access.sh sweep locally as "
                               "cluster-admin to finish." % (what, len(deferred), ", ".join(sorted(deferred))))

    @staticmethod
    def _role_of(obj: Dict[str, Any]) -> Tuple[str, str]:
        rr = obj.get("roleRef") or {}
        return rr.get("kind") or "ClusterRole", rr.get("name") or ""

    def _add_subjects_back(self, ctx: Any, live: Dict[str, Any], stored: Dict[str, Any],
                           subjects: List[Dict[str, Any]], ref: str) -> None:
        """Puts the snapshotted subjects back into a binding that exists now (whatever recreated it: an earlier
        reactivation of a co-subject, an admin, a template). Its other subjects stay as they are."""
        names = ", ".join("%s %s" % (s.get("kind"), s.get("name")) for s in subjects) or "nothing"
        if self._role_of(live) != self._role_of(stored):
            # roleRef can't change, so this is another binding under the same name; adding the subject to it would
            # grant a role it never had through this binding.
            ctx.log("WARN", "openshift: %s exists again but grants %s/%s, not %s/%s as before; %s not added back "
                            "(grant it yourself if still wanted)" % (ref, self._role_of(live)[0],
                                                                      self._role_of(live)[1],
                                                                      self._role_of(stored)[0],
                                                                      self._role_of(stored)[1], names))
            return
        md = _md(live)
        kind, name, ns = resource_of(live), md.get("name", ""), md.get("namespace")

        def change(o: Dict[str, Any]) -> bool:
            cur = list(o.get("subjects") or [])
            add = [copy.deepcopy(s) for s in subjects
                   if not any(_subject_is(s.get("kind", ""), s.get("name", ""))(x) for x in cur)]
            if not add:
                return False
            o["subjects"] = cur + add
            return True
        if self._update(ctx, kind, name, ns, change, "add %s back to %s" % (names, ref)):
            ctx.log("INFO", "openshift: %s %s back in %s" % (names, "is" if len(subjects) == 1 else "are", ref))

    def _restore_binding(self, ctx: Any, entry: Dict[str, Any]) -> None:
        """Gives one snapshotted binding back. A binding that exists now (shared, or recreated since by another
        subject's reactivation) gets the recorded subjects added back; a gone one is created again. A RoleBinding
        whose namespace is gone is skipped with a WARN: it can't come back, and failing on it would leave the
        record half-reactivated on every retry."""
        obj = clean_object(entry.get("object") or {})
        md = _md(obj)
        kind = resource_of(obj)
        name, ns = md.get("name", ""), md.get("namespace")
        ref = binding_ref(obj)
        subjects = [copy.deepcopy(s) for s in (entry.get("subjects") or [])]
        live = ctx.kube.get(kind, name, ns)
        self._note(ctx, kind, name, ns, live)
        if live is not None:
            self._add_subjects_back(ctx, live, obj, subjects, ref)
            return
        others = 0
        if entry.get("action") == "subject_removed":
            # The binding was shared and has been deleted since (e.g. its last other subject was deactivated).
            # Recreate it for this subject only: the stored copy still lists the other subjects it had then, and
            # giving it back to them would re-grant subjects whose own records say deactivated.
            others = len(obj.get("subjects") or []) - len(subjects)
            obj["subjects"] = subjects
        if self._would(ctx, "recreate %s" % ref):
            return
        try:
            self._note(ctx, kind, name, ns, ctx.kube.create(obj) or obj)
            ctx.log("INFO", "openshift: recreated %s%s" % (ref, (" for %s only (the %d other subject(s) it had are "
                                                              "not given back)" % (", ".join(
                                                                  str(s.get("name")) for s in obj["subjects"]), others))
                                                             if others > 0 else ""))
        except AlreadyExists:
            # created by someone else between the read and the create: add the subjects to that one instead
            live = ctx.kube.get(kind, name, ns)
            self._note(ctx, kind, name, ns, live)
            if live is None:
                raise AdapterError("openshift: %s kept changing while it was being given back; run reactivate "
                                   "again" % ref)
            self._add_subjects_back(ctx, live, obj, subjects, ref)
        except NotFound:
            if ns and ctx.kube.get("namespace", ns) is None:
                ctx.log("WARN", "openshift: %s is not given back: its namespace %s is gone" % (ref, ns))
                return
            raise

    @staticmethod
    def _merge_entries(old: List[Dict[str, Any]], new: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Snapshot binding entries of an earlier (partial) attempt plus this one, one per binding."""
        out = {}  # type: Dict[str, Dict[str, Any]]
        for e in list(old or []) + list(new or []):
            out.setdefault(binding_ref(e.get("object") or {}), e)
        return [out[k] for k in sorted(out)]

    def _add_entry(self, snap: Dict[str, Any], entry: Optional[Dict[str, Any]]) -> bool:
        """Merges one binding entry into the snapshot as soon as the binding is changed, so a later step of the same
        run that raises still leaves it in the partial snapshot (_keep_partial). True when entry was not None."""
        if entry is None:
            return False
        snap["bindings"] = self._merge_entries(snap.get("bindings") or [], [entry])
        return True

    # -- guest workspaces ----------------------------------------------------------------------------------------
    # A guest template gives its group `admin` in WORKSPACE_NAMESPACE. With that role a guest can bind any role they
    # hold there to any subject (another group, system:authenticated:oauth, a ServiceAccount whose token they keep).
    # Those bindings don't name the guest or the group, so the steps above miss them; these helpers find them.
    @staticmethod
    def _usable_workspace(ctx: Any, ws: Optional[str]) -> Optional[str]:
        if not ws or ws == "default" or ws.startswith(_NEVER_WORKSPACE_PREFIXES) or ws == tla_store.namespace(ctx):
            return None
        return ws

    def _group_workspace(self, ctx: Any, group: str, record: Optional[Dict[str, Any]] = None) -> Optional[str]:
        ws = self._workspace_of(group, self._group_bindings(ctx, group))
        if not ws and record is not None:
            ws = self._recorded_workspace(record, group)
        return self._usable_workspace(ctx, ws)

    @staticmethod
    def _default_binding_extra(obj: Dict[str, Any], ws: str) -> Optional[Callable[[Dict[str, Any]], bool]]:
        """For an OpenShift default RoleBinding (DEFAULT_NS_BINDINGS) that still grants its own role: a match for
        the subjects OpenShift did not put there. None when the binding is not such a default."""
        spec = DEFAULT_NS_BINDINGS.get(_md(obj).get("name", ""))
        if spec is None or (obj.get("roleRef") or {}).get("name") != spec[0]:
            return None
        expected = set((k, n.format(ns=ws)) for k, n in spec[1])

        def extra(s: Dict[str, Any]) -> bool:
            s = s or {}
            if s.get("kind") == "ServiceAccount" and (s.get("namespace") or ws) != ws:
                return True
            return (s.get("kind"), s.get("name")) not in expected
        return extra

    def _workspace_grants(self, ctx: Any, ws: str, group: str) -> List[Tuple[Dict[str, Any], Callable, bool]]:
        """(binding, subject match, whole) for every RoleBinding in workspace ws that the template did not make:
        deleted whole, except OpenShift's defaults, which only lose the subjects a guest added. The template's own
        bindings for this group are left to _group_bindings; a binding labelled for another guest group that names
        only that group is that group's."""
        out = []  # type: List[Tuple[Dict[str, Any], Callable, bool]]
        for b in self._list(ctx, "rolebinding"):
            md = _md(b)
            if md.get("namespace") != ws:
                continue
            owner = (md.get("labels") or {}).get(GROUP_LABEL)
            subjects = list(b.get("subjects") or [])
            if owner == group:
                continue
            if owner and subjects and all(_subject_is("Group", owner)(s) for s in subjects):
                continue
            extra = self._default_binding_extra(b, ws)
            if extra is not None:
                if any(extra(s) for s in subjects):
                    out.append((b, extra, False))
                continue
            out.append((b, lambda s: True, True))
        return out

    def _strip_workspace(self, ctx: Any, group: str, ws: str, deferred: List[str],
                         snap: Optional[Dict[str, Any]] = None) -> int:
        """Removes the grants guests made in their workspace (see _workspace_grants). Each change goes into snap at
        once (deactivate) or nowhere (delete). Returns how many bindings were changed."""
        n, refs = 0, []
        for b, match, whole in self._workspace_grants(ctx, ws, group):
            entry = self._take_out_of_binding(ctx, b, match, whole=whole, deferred=deferred)
            if entry is not None:
                entry["workspace"] = ws
                n += 1
                refs.append(binding_ref(b))
                if snap is not None:
                    self._add_entry(snap, entry)
        if refs:
            ctx.log("WARN", "openshift: workspace %s of group %s: removed %d grant(s) the guest template did not make "
                            "(%s). ServiceAccount tokens made there lose those rights too; workloads in %s keep "
                            "running until the namespace is deleted." % (ws, group, n, ", ".join(sorted(refs)), ws))
        return n

    def _user_workspaces(self, ctx: Any, groups: List[str]) -> List[Tuple[str, str]]:
        """(group, workspace) for each guest group of a user whose workspace is still granted to that group."""
        out = []  # type: List[Tuple[str, str]]
        for g in sorted(set(groups)):
            ws = self._usable_workspace(ctx, self._workspace_of(g, self._group_bindings(ctx, g)))
            if ws and all(ws != w for _, w in out):
                out.append((g, ws))
        return out

    def _close_workspace_doors(self, ctx: Any, user: str, groups: List[str], deferred: List[str],
                               snap: Optional[Dict[str, Any]] = None) -> None:
        """A user leaving a guest group whose workspace stays granted to the group (the others keep it). Grants there
        to every logged-in user (BROAD_GROUPS) would let this user back in at their next login, so those subjects are
        taken out. Grants to ServiceAccounts can't be traced to one guest: they are reported, not removed (deactivating
        the group removes them)."""
        broad = lambda s: (s or {}).get("kind") == "Group" and (s or {}).get("name") in BROAD_GROUPS  # noqa: E731
        for g, ws in self._user_workspaces(ctx, groups):
            sa_refs = []
            for b, _, _ in self._workspace_grants(ctx, ws, g):
                subjects = list(b.get("subjects") or [])
                if any(broad(s) for s in subjects):
                    entry = self._take_out_of_binding(ctx, b, broad, deferred=deferred)
                    if entry is not None:
                        entry["workspace"] = ws
                        if snap is not None:
                            self._add_entry(snap, entry)
                        ctx.log("WARN", "openshift: %s in workspace %s granted every logged-in user; that subject "
                                        "is taken out so %s can't come back through it" % (binding_ref(b), ws, user))
                if any((s or {}).get("kind") == "ServiceAccount"
                       or str((s or {}).get("name", "")).startswith("system:serviceaccounts") for s in subjects):
                    sa_refs.append(binding_ref(b))
            if sa_refs:
                ctx.log("WARN", "openshift: workspace %s (group %s) has grants to ServiceAccounts that the guest "
                                "template did not make (%s). Anyone holding their tokens, %s included, keeps those "
                                "rights; deactivate or delete group %s, or remove them, to end that"
                        % (ws, g, ", ".join(sorted(sa_refs)), user, g))

    def _keep_partial(self, ctx: Any, record: Dict[str, Any], snap: Dict[str, Any]) -> None:
        """Saves what was removed so far, so a failed (and later retried) deactivation can still give it back.

        The engine stores the snapshot only when deactivate returns; on a failure the retry would see the access
        already gone. This writes record["snapshot"]["openshift"] in memory and onto the stored record."""
        snapshot = dict(record.get("snapshot") or {})
        snapshot[self.name] = copy.deepcopy(snap)
        record["snapshot"] = snapshot
        if ctx.dry_run or not record.get("subject"):
            return
        try:
            tla_store.persist(ctx, record, ["snapshot"])
        except Exception as e:  # noqa: BLE001 - best effort; the caller is already failing
            ctx.log("WARN", "openshift: could not save the partial snapshot: %s" % e)

    # ===========================================================================================================
    # user
    # ===========================================================================================================
    def _discover_user(self, ctx: Any, user: str) -> Optional[Dict[str, Any]]:
        uobj = self._get(ctx, "user", user)
        groups = self._user_groups(ctx, user)
        synced = [_md(g).get("name") for g in groups if _is_idp_synced(g)]
        for g in groups:
            if _is_idp_synced(g):
                ctx.log("WARN", "openshift: group %s of %s is synced from %s at each login; taking the user out of "
                                "it does not last (use --lock-login, or remove them in the identity provider)"
                        % (_md(g).get("name"), user, _idp_of(g)))
        match = _subject_is("User", user)
        bindings = [_binding_summary(b) for b in self._bindings(ctx)
                    if any(match(s) for s in (b.get("subjects") or []))]
        identities = self._identities(ctx, user, uobj)
        ht_secrets = [s for _, s in self._htpasswd_sources(ctx) if self._htpasswd_line(ctx, s, user) is not None]
        tokens = len(self._user_tokens(ctx, [user]))
        if uobj is None and not groups and not bindings and not identities and not ht_secrets and not tokens:
            return None
        return {
            "user_exists": uobj is not None,
            "groups": sorted(_md(g).get("name") for g in groups),
            "idp_synced_groups": sorted(synced),
            "direct_bindings": bindings,
            "identities": identities,
            "idp": identities[0].split(":", 1)[0] if identities else None,
            "htpasswd": {"present": bool(ht_secrets), "secrets": ht_secrets},
            "tokens": tokens,
            "discovered_at": tla_time.iso(ctx.now),
        }

    def _warn_self_provisioner(self, ctx: Any, user: str) -> None:
        crb = self._get(ctx, "clusterrolebinding", SELF_PROVISIONERS, via_list=True)
        if crb is None:
            ctx.log("DEBUG", "openshift: no %s ClusterRoleBinding; logged-in users can't create projects"
                    % SELF_PROVISIONERS)
            return
        if crb.get("subjects"):
            ctx.log("WARN", "openshift: %s can still log in and, while self-provisioning is on (ClusterRoleBinding "
                            "%s), create projects. Use --lock-login, or set DISABLE_SELF_PROVISIONER in "
                            "set_cluster_access_groups.sh." % (user, SELF_PROVISIONERS))

    def _deactivate_user(self, ctx: Any, user: str, record: Dict[str, Any]) -> Dict[str, Any]:
        prev = copy.deepcopy(((record.get("snapshot") or {}).get(self.name)) or {})
        snap = {
            "groups": list(prev.get("groups") or []),
            "idp_synced_groups": list(prev.get("idp_synced_groups") or []),
            "bindings": list(prev.get("bindings") or []),
            "tokens_deleted": int(prev.get("tokens_deleted") or 0),
            "htpasswd": dict(prev.get("htpasswd") or {"locked": False, "secrets": []}),
        }
        self._refuse_self(ctx, user, "deactivate")
        deferred = []  # type: List[str]
        try:
            # 1. login lock first, so the line is held before anything else can fail
            if record.get("lock_login"):
                self._lock_login(ctx, user, record, snap)
            # 2. groups (their names first: step 4 looks at the workspaces of the guest groups the user was in)
            member_of = [_md(g).get("name") for g in self._user_groups(ctx, user)] + list(snap["groups"])
            for g in self._user_groups(ctx, user):
                gname = _md(g).get("name")
                if _is_idp_synced(g):
                    ctx.log("WARN", "openshift: %s is re-added to %s by %s at the next login%s" % (
                        user, gname, _idp_of(g), "" if record.get("lock_login") else
                        " (lock-login is off, so they can log in)"))
                    if gname not in snap["idp_synced_groups"]:
                        snap["idp_synced_groups"].append(gname)
                if self._remove_from_group(ctx, gname, user):
                    if gname not in snap["groups"]:
                        snap["groups"].append(gname)
                    ctx.log("INFO", "openshift: took %s out of group %s" % (user, gname))
            # 3. direct bindings
            # Each entry goes into snap as soon as its binding is changed: a later step that raises must not lose it.
            match = _subject_is("User", user)
            for b in self._bindings(ctx):
                if any(match(s) for s in (b.get("subjects") or [])):
                    self._add_entry(snap, self._take_out_of_binding(ctx, b, match, deferred=deferred))
            # 4. grants to every logged-in user in the workspaces of the user's guest groups
            self._close_workspace_doors(ctx, user, member_of, deferred, snap)
            # 5. sessions
            snap["tokens_deleted"] += self._delete_tokens(ctx, [user])
            self._raise_deferred("user %s" % user, deferred)
        except Exception:
            self._keep_partial(ctx, record, snap)
            raise
        if not record.get("lock_login"):
            self._warn_self_provisioner(ctx, user)
        snap["groups"].sort()
        snap["idp_synced_groups"].sort()
        return snap

    def _lock_login(self, ctx: Any, user: str, record: Dict[str, Any], snap: Dict[str, Any]) -> None:
        sources = self._htpasswd_sources(ctx)
        if not sources:
            ctx.log("WARN", "openshift: lock-login: no htpasswd secret on this cluster (no HTPasswd identity "
                            "provider and no secret %s/%s); nothing to lock for %s"
                    % (OCP_CONFIG_NS, ctx.env.get("HTPASSWD_SECRET_NAME") or DEFAULT_HTPASSWD_SECRET, user))
            return
        key = tla_store.record_cm_name(record)
        holding = [(s, self._htpasswd_line(ctx, s, user)) for _, s in sources]
        holding = [(s, line) for s, line in holding if line is not None]
        if not holding:
            if snap["htpasswd"].get("locked") or tla_store.held_login_get(ctx, key):
                ctx.log("INFO", "openshift: the login of %s is already locked" % user)
                snap["htpasswd"]["locked"] = True
            else:
                ctx.log("WARN", "openshift: lock-login: %s has no htpasswd line; nothing to lock" % user)
            return
        first_line = holding[0][1]
        if any(line != first_line for _, line in holding[1:]):
            ctx.log("WARN", "openshift: %s has different htpasswd lines in %s; the one from %s is kept for "
                            "reactivation" % (user, ", ".join(s for s, _ in holding), holding[0][0]))
        # Always hold the line the user has now. A line still held under this key from an earlier record (forget
        # --force, or a reactivate that could not drop it) may be an old, revoked password; keeping it would bring
        # that password back on reactivate. On a retry the line is already gone from the secret, so we never get here.
        tla_store.held_login_put(ctx, key, first_line)  # logs nothing about the line itself
        for s, _ in holding:
            self._set_htpasswd_line(ctx, s, user, None)
            if s not in snap["htpasswd"]["secrets"]:
                snap["htpasswd"]["secrets"].append(s)
        snap["htpasswd"]["locked"] = True
        ctx.log("INFO", "openshift: login of %s locked (%s)" % (user, self._rollout_note(ctx, [s for s, _ in holding])))

    def _set_htpasswd_line(self, ctx: Any, secret: str, user: str, line: Optional[str]) -> bool:
        """Removes (line None) or adds the user's line in one htpasswd secret; other lines stay as they are."""
        def change(obj: Dict[str, Any]) -> bool:
            data = dict(obj.get("data") or {})
            text = _unb64(data.get(HTPASSWD_KEY))
            lines = text.splitlines()
            others = [x for x in lines if x and _line_user(x) != user]
            if line is None:
                if len(others) == len([x for x in lines if x]):
                    return False
                new = others
            else:
                if any(x and _line_user(x) == user for x in lines):
                    return False
                new = others + [line]
            data[HTPASSWD_KEY] = _b64("\n".join(new) + ("\n" if new else ""))
            obj["data"] = data
            obj.pop("stringData", None)
            return True
        what = "%s the htpasswd line of %s %s secret %s/%s" % (
            "remove" if line is None else "restore", user, "from" if line is None else "into", OCP_CONFIG_NS, secret)
        return self._update(ctx, "secret", secret, OCP_CONFIG_NS, change, what)

    def _reactivate_user(self, ctx: Any, user: str, snap: Dict[str, Any], record: Dict[str, Any]) -> None:
        ht = snap.get("htpasswd") or {}
        if ht.get("locked"):
            self._unlock_login(ctx, user, record, ht)
        for gname in snap.get("groups") or []:
            if self._get(ctx, "group", gname, via_list=True) is None:
                ctx.log("WARN", "openshift: group %s is gone; %s is not added back to it" % (gname, user))
                continue
            if self._add_to_group(ctx, gname, user):
                ctx.log("INFO", "openshift: %s is back in group %s" % (user, gname))
        for entry in snap.get("bindings") or []:
            self._restore_binding(ctx, entry)

    def _unlock_login(self, ctx: Any, user: str, record: Dict[str, Any], ht: Dict[str, Any]) -> None:
        key = tla_store.record_cm_name(record)
        line = tla_store.held_login_get(ctx, key)
        secrets = list(ht.get("secrets") or []) or [s for _, s in self._htpasswd_sources(ctx)][:1]
        if not line:
            if all(self._htpasswd_line(ctx, s, user) for s in secrets) and secrets:
                ctx.log("INFO", "openshift: the login of %s is already back" % user)
                return
            raise AdapterError("openshift: the held htpasswd line of %s is missing from secret %s; give them a new "
                               "password with set_htpasswd_users.sh" % (user, tla_store.HELD_SECRET))
        if not secrets:
            raise AdapterError("openshift: no htpasswd secret to put the login of %s back into" % user)
        for s in secrets:
            if ctx.kube.get("secret", s, OCP_CONFIG_NS) is None:
                raise AdapterError("openshift: htpasswd secret %s/%s is gone; the held login of %s is kept"
                                   % (OCP_CONFIG_NS, s, user))
            current = self._htpasswd_line(ctx, s, user)
            if current is not None:
                if current != line:
                    ctx.log("WARN", "openshift: %s already has a different htpasswd line in %s (a new password?); "
                                    "left as is" % (user, s))
                continue
            if self._set_htpasswd_line(ctx, s, user, line):
                ctx.log("INFO", "openshift: login of %s restored in %s (same password; %s)"
                        % (user, s, self._rollout_note(ctx, [s])))

    def _delete_user(self, ctx: Any, user: str, record: Dict[str, Any]) -> None:
        self._refuse_self(ctx, user, "delete")
        # 1. password lines
        for _, s in self._htpasswd_sources(ctx):
            if self._set_htpasswd_line(ctx, s, user, None):
                ctx.log("INFO", "openshift: removed the htpasswd line of %s from %s" % (user, s))
        # 2. identities, then the User by name (its .identities list may be stale)
        uobj = self._get(ctx, "user", user)
        idents = self._identities(ctx, user, uobj)
        for idp, _ in self._htpasswd_sources(ctx):
            if idp and ("%s:%s" % (idp, user)) not in idents:
                idents.append("%s:%s" % (idp, user))
        for ident in idents:
            if self._delete(ctx, "identity", ident, None, "identity %s" % ident):
                ctx.log("INFO", "openshift: deleted identity %s" % ident)
        if self._delete(ctx, "user", user, None, "user %s" % user):
            ctx.log("INFO", "openshift: deleted user %s" % user)
        # 3. sessions
        self._delete_tokens(ctx, [user])
        # 4. groups and bindings
        snapped = ((record.get("snapshot") or {}).get(self.name)) or {}
        member_of = [_md(g).get("name") for g in self._user_groups(ctx, user)] + list(snapped.get("groups") or [])
        for g in self._user_groups(ctx, user):
            gname = _md(g).get("name")
            if self._remove_from_group(ctx, gname, user):
                ctx.log("INFO", "openshift: took %s out of group %s" % (user, gname))
        match = _subject_is("User", user)
        deferred = []  # type: List[str]
        for b in self._bindings(ctx):
            if any(match(s) for s in (b.get("subjects") or [])):
                self._take_out_of_binding(ctx, b, match, deferred=deferred)
        self._close_workspace_doors(ctx, user, member_of, deferred)
        self._raise_deferred("user %s" % user, deferred)

    # ===========================================================================================================
    # group
    # ===========================================================================================================
    def _group_bindings(self, ctx: Any, group: str) -> List[Tuple[Dict[str, Any], bool]]:
        """(binding, belongs to the group) for every binding labelled guest-admin/group=<g> (belongs: deleted
        whole) or with the group as a subject."""
        match = _subject_is("Group", group)
        out = []
        for b in self._bindings(ctx):
            labelled = (_md(b).get("labels") or {}).get(GROUP_LABEL) == group
            if labelled or any(match(s) for s in (b.get("subjects") or [])):
                out.append((b, labelled))
        return out

    @staticmethod
    def _workspace_of(group: str, bindings: List[Tuple[Dict[str, Any], bool]]) -> Optional[str]:
        for b, labelled in bindings:
            md = _md(b)
            if labelled and b.get("kind") == "RoleBinding" and md.get("name") == group + "-admin" \
                    and (b.get("roleRef") or {}).get("name") == "admin":
                return md.get("namespace")
        return None

    def _discover_group(self, ctx: Any, group: str) -> Optional[Dict[str, Any]]:
        gobj = self._get(ctx, "group", group, via_list=True)
        bindings = self._group_bindings(ctx, group)
        policy = group + POLICY_SUFFIX
        vap = ctx.kube.get("validatingadmissionpolicy", policy) is not None
        if gobj is None and not bindings and not vap:
            return None
        synced = gobj is not None and _is_idp_synced(gobj)
        if synced:
            ctx.log("WARN", "openshift: group %s is synced from %s at each login; its members follow the identity "
                            "provider" % (group, _idp_of(gobj)))
        return {
            "exists": gobj is not None,
            "members": sorted(str(u) for u in ((gobj or {}).get("users") or [])),
            "idp_synced": synced,
            "bindings": [_binding_summary(b) for b, _ in bindings],
            "admission_policy": policy if vap else None,
            "workspace_namespace": self._workspace_of(group, bindings),
            "discovered_at": tla_time.iso(ctx.now),
        }

    def _members(self, ctx: Any, group: str, record: Dict[str, Any]) -> List[str]:
        live = self.group_members(ctx, group)
        if live is not None:
            return live
        ocp = (record.get("access") or {}).get(self.name) or {}
        return [str(m) for m in (ocp.get("members") or (record.get("cascade") or {}).get("members") or [])]

    def _deactivate_group(self, ctx: Any, group: str, record: Dict[str, Any]) -> Dict[str, Any]:
        prev = copy.deepcopy(((record.get("snapshot") or {}).get(self.name)) or {})
        snap = {"bindings": list(prev.get("bindings") or []),
                "tokens_deleted": int(prev.get("tokens_deleted") or 0)}
        match = _subject_is("Group", group)
        deferred = []  # type: List[str]
        try:
            new = False
            # Grants guests made in the group's workspace first: once the template's admin binding is gone, the
            # workspace is found only through the record. Each entry goes into snap at once (a later raise keeps it).
            ws = self._group_workspace(ctx, group, record)
            if ws:
                new = self._strip_workspace(ctx, group, ws, deferred, snap) > 0
            for b, labelled in self._group_bindings(ctx, group):
                if self._add_entry(snap, self._take_out_of_binding(ctx, b, match, whole=labelled, deferred=deferred)):
                    new = True
            if new:
                # Save what this run removed before ending any session, so it can be given back whatever happens next.
                self._keep_partial(ctx, record, snap)
            members = self._members(ctx, group, record)
            spared = self._spared_members(ctx, members)
            if spared:
                ctx.log("WARN", "openshift: group %s: the sessions of %s are left alone (you, or a protected admin "
                                "account); the group's grants are gone for them too" % (group, ", ".join(spared)))
            snap["tokens_deleted"] += self._delete_tokens(ctx, [m for m in members if m not in spared])
            has_policy = ctx.kube.get("validatingadmissionpolicy", group + POLICY_SUFFIX) is not None
            self._raise_deferred("group %s" % group, deferred)
        except Exception:
            self._keep_partial(ctx, record, snap)
            raise
        ctx.log("INFO", "openshift: group %s keeps its members%s; it has no grants now" % (
            group, " and its admission policy" if has_policy else ""))
        return snap

    def _reactivate_group(self, ctx: Any, group: str, snap: Dict[str, Any], record: Dict[str, Any]) -> None:
        if self._get(ctx, "group", group, via_list=True) is None:
            ctx.log("WARN", "openshift: group %s is gone; its bindings are recreated anyway" % group)
        for entry in snap.get("bindings") or []:
            self._restore_binding(ctx, entry)
        template = (record.get("source") or {}).get("template")
        if template:
            ctx.log("INFO", "openshift: %s comes from guest template %s. To bring it in line with the template as it "
                            "is now, re-apply it: create_guest_admin_users.sh -n 0 --template %s"
                    % (group, template, template))

    def _delete_group(self, ctx: Any, group: str, record: Dict[str, Any]) -> None:
        bindings = self._group_bindings(ctx, group)
        workspace = self._workspace_of(group, bindings) or self._recorded_workspace(record, group)
        match = _subject_is("Group", group)
        deferred = []  # type: List[str]
        # A kept workspace (D7) must not keep the grants guests made there (to other subjects, to ServiceAccounts).
        ws = self._usable_workspace(ctx, workspace)
        if ws and not record.get("delete_workspace"):
            self._strip_workspace(ctx, group, ws, deferred)
            bindings = self._group_bindings(ctx, group)
        for b, labelled in bindings:
            self._take_out_of_binding(ctx, b, match, whole=labelled, deferred=deferred)
        self._raise_deferred("group %s" % group, deferred)
        if self._delete(ctx, "group", group, None, "group %s" % group):
            ctx.log("INFO", "openshift: deleted group %s" % group)
        policy = group + POLICY_SUFFIX
        if self._delete(ctx, "validatingadmissionpolicybinding", policy, None,
                        "admission policy binding %s" % policy):
            ctx.log("INFO", "openshift: deleted admission policy binding %s" % policy)
        if self._delete(ctx, "validatingadmissionpolicy", policy, None, "admission policy %s" % policy):
            ctx.log("INFO", "openshift: deleted admission policy %s" % policy)
        if not workspace:
            return
        if record.get("delete_workspace"):
            if self._delete(ctx, "namespace", workspace, None, "workspace namespace %s" % workspace):
                ctx.log("INFO", "openshift: deleting workspace namespace %s" % workspace)
        elif ctx.kube.get("namespace", workspace) is not None:
            ctx.log("INFO", "openshift: workspace namespace %s is kept (it may hold the group's data); delete it "
                            "yourself, or set the record with --delete-workspace" % workspace)

    def _recorded_workspace(self, record: Dict[str, Any], group: str) -> Optional[str]:
        ocp = (record.get("access") or {}).get(self.name) or {}
        if ocp.get("workspace_namespace"):
            return ocp["workspace_namespace"]
        # a deactivated group: its bindings are only in the snapshot now
        snap = ((record.get("snapshot") or {}).get(self.name)) or {}
        objs = [e.get("object") or {} for e in snap.get("bindings") or []]
        return self._workspace_of(group, [(o, (_md(o).get("labels") or {}).get(GROUP_LABEL) == group)
                                          for o in objs])


ADAPTER = OpenShiftAdapter()
ADAPTERS = [ADAPTER]
