"""Software Hub adapter of the time-limited-access engine (plan §5.2, contract §A).

Users:
  discover    GET /usermgmt/v1/user/<u>; 404 = not a Software Hub user (None)
  deactivate  disable the account: PUT /usermgmt/v1/user/<u>?add_roles=true
              {"username": u, "user_roles": [], "current_account_status": "disabled"}
              Roles, groups and project memberships stay. Software Hub ends the user's sessions and tokens itself.
              Fallback, only when that PUT answers 4xx for another reason than admin/self: strip the user's own
              roles (PUT without add_roles), keep them in the snapshot and warn.
              Before the PUT a "disabling" marker (with the status read just before) is saved as the partial
              snapshot, so a retry after an interrupted run knows the account was disabled by us. An account that is
              already disabled without such a marker was disabled by someone else, and reactivate leaves it so.
  reactivate  the same PUT with "enabled" (the API unions the roles back, so they come back unchanged), or, after
              the fallback, add the saved roles back with add_roles=true
  delete      DELETE /icp4d-api/v1/users/<u>; 404 counts as done

Groups (a Software Hub group with the same name as the OpenShift group, like create_guest_admin_users.sh makes):
  discover    GET /usermgmt/v4/groups?offset=&limit=100 (paged; 100 is the API's maximum)
  deactivate  PATCH /usermgmt/v2/groups/<id> {"remove_role_identifiers": [...]}; members stay.
              create_guest_admin_users.sh also gives every guest the template role directly (user_roles), so the
              members' direct copies of the group's template roles (description mentions create_guest_admin_users.sh)
              are removed too (PUT /usermgmt/v1/user/<m> with the remaining roles) and kept in the snapshot
              (member_roles). Members are the OpenShift group's members (live, as recorded, and the ones a
              deactivation took out of it) plus Software Hub users that list the group.
              The snapshot keeps only roles that are on the group now, or that an earlier run of this deactivation
              took (its "removing" marker is saved before the PATCH). The record's access block (from `set` or the
              last `refresh`) is never used for this: it can be old, and roles an admin removed must stay removed.
  reactivate  PATCH /usermgmt/v2/groups/<id> {"add_role_identifiers": [...]}, then each member's direct roles back
              (PUT ...?add_roles=true)
  delete      remove the members' direct copies of the group's template roles, DELETE /usermgmt/v2/groups/<id>,
              then DELETE /usermgmt/v1/role/<id> for each of its template roles that no other group or user still
              has. Users are read from the users list and, because that list may leave disabled users out, also one
              by one for every user record a deactivation holds (deactivating / deactivated / deleting).

Several Software Hub instances (ZenServices in more than one namespace): users and groups are per instance, so
deactivate / reactivate / delete act in every instance. The primary instance is the one ctx.swh talks to
(TLA_SWH_NAMESPACE / PROJECT_CPD_INST_OPERANDS, else the first); its snapshot stays at the top level and the other
instances' go under "instances": {ns: snapshot}. The other instances are signed in to with their own admin secret
(platform-auth-idp-credentials, else ibm-iam-bindinfo-platform-auth-idp-credentials for shared-topology installs) at
https://ibm-nginx-svc.<ns>.svc (pod) or the `cpd` route (local).

applies(): a ZenService exists. When it does but no admin sign-in can be found, deactivate / delete fail with a clear
error, so a sweep keeps the subject pending (fail closed) instead of skipping Software Hub without a word.

Usernames can be emails, so they are URL-encoded in paths. The API refuses to disable user `admin` and the
signed-in user; those are refused here before any call. In dry run the client sends no mutating request.

Python 3.9 compatible, standard library only.
"""
from __future__ import annotations

import os
import re
import sys
import urllib.parse
from typing import Any, Callable, Dict, Iterator, List, Optional, Set, Tuple

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from tla_adapters import Adapter, AdapterError  # noqa: E402
import tla_store  # noqa: E402
import tla_swh  # noqa: E402

ZENSERVICE = "zenservice.zen.cpd.ibm.com"
PAGE = 100            # the API's maximum page size
MAX_PAGES = 200       # safety stop for paging
TEMPLATE_MARK = "create_guest_admin_users.sh"
REFUSED_NAMES = ("admin",)
# Admin sign-in secrets, in the order tried: the instance's own, then the shared-topology copy.
SECRET_NAMES = (tla_swh.SECRET_NAME, "ibm-iam-bindinfo-platform-auth-idp-credentials")
NOT_LIVE_STATES = ("deactivating", "deactivated", "deleting")
# Words in a 4xx answer that mean "the API refuses this user" (admin or self), not "this call is unsupported".
_REFUSAL = re.compile(r"\bown\b|\badmin\b|\bself\b", re.IGNORECASE)
_CACHE_ATTR = "_tla_softwarehub_ns"
_ALL_NS_ATTR = "_tla_softwarehub_all_ns"
_PRIMARY_ATTR = "_tla_softwarehub_primary"
_CLIENTS_ATTR = "_tla_softwarehub_clients"   # ns -> client for the non-primary instances (tests may fill it)
_META_KEYS = ("instances", "instance_ns")


def enc(name: str) -> str:
    """URL-encodes a username for a path segment (emails, spaces, slashes)."""
    return urllib.parse.quote(str(name), safe="")


def _ok(status: int) -> bool:
    return 200 <= int(status) < 300


def _msg(data: Any) -> str:
    if isinstance(data, dict):
        for k in ("message", "exception", "error", "messageCode", "_messageCode_"):
            if data.get(k):
                return str(data[k])[:300]
    return str(data or "")[:300]


def _group_label(g: Any) -> str:
    if isinstance(g, dict):
        return str(g.get("name") or g.get("group_name") or g.get("group_id") or "")
    return str(g)


def _host(url: Any) -> str:
    try:
        return (urllib.parse.urlparse(str(url or "")).hostname or "").lower()
    except ValueError:
        return ""


def _uniq(items: Any) -> List[str]:
    out = []  # type: List[str]
    for x in items or []:
        if x is not None and str(x) not in out:
            out.append(str(x))
    return out


class SoftwareHubAdapter(Adapter):
    name = "softwarehub"
    derived_from = None

    # -- where ---------------------------------------------------------------------------------------------------
    def namespaces(self, ctx: Any) -> List[str]:
        """Every namespace with a ZenService (cached on ctx). Kube errors raise."""
        if not hasattr(ctx, _ALL_NS_ATTR):
            items = ctx.kube.list(ZENSERVICE, all_namespaces=True)
            setattr(ctx, _ALL_NS_ATTR,
                    sorted({(z.get("metadata") or {}).get("namespace") or "" for z in items} - {""}))
        return list(getattr(ctx, _ALL_NS_ATTR))

    def instance_ns(self, ctx: Any) -> Optional[str]:
        """Namespace of the primary instance (cached on ctx). Sets TLA_SWH_NAMESPACE when unset. Kube errors raise."""
        if hasattr(ctx, _CACHE_ATTR):
            return getattr(ctx, _CACHE_ATTR)
        namespaces = self.namespaces(ctx)
        wanted = (ctx.env.get("TLA_SWH_NAMESPACE") or ctx.env.get("PROJECT_CPD_INST_OPERANDS") or "").strip()
        ns = None  # type: Optional[str]
        if namespaces:
            ns = wanted if wanted in namespaces else namespaces[0]
            if len(namespaces) > 1:
                ctx.log("INFO", "softwarehub: ZenServices in %s; users and groups are changed in each instance "
                                "(primary %s)" % (", ".join(namespaces), ns))
            if not (ctx.env.get("TLA_SWH_NAMESPACE") or "").strip():
                ctx.env["TLA_SWH_NAMESPACE"] = ns
        setattr(ctx, _CACHE_ATTR, ns)
        return ns

    def applies(self, ctx: Any) -> bool:
        # A ZenService is enough. No admin sign-in is an error at deactivate / delete time (kept pending), never a
        # reason to leave Software Hub out of a sweep.
        return bool(self.instance_ns(ctx))

    def _url_for(self, ctx: Any, ns: str) -> Optional[str]:
        if ctx.mode == "pod":
            return "https://ibm-nginx-svc.%s.svc:443" % ns
        route = ctx.kube.get("route.route.openshift.io", "cpd", ns)
        host = ((route or {}).get("spec") or {}).get("host")
        return ("https://" + host) if host else None

    def _client_for(self, ctx: Any, ns: str, url: Optional[str] = None) -> Any:
        """A client signed in with the admin secret of the instance in ns (cached on ctx), or None."""
        cache = getattr(ctx, _CLIENTS_ATTR, None)
        if cache is None:
            cache = {}
            setattr(ctx, _CLIENTS_ATTR, cache)
        if ns in cache:
            return cache[ns]
        factory = getattr(tla_swh, "CLIENT_FACTORY", None)
        if factory is not None:
            client = factory(ctx, ns)
        else:
            client = None
            url = url or self._url_for(ctx, ns)
            if url:
                if not url.startswith(("http://", "https://")):
                    url = "https://" + url
                user = password = ""
                for secret in SECRET_NAMES:
                    data = ctx.kube.secret_data(secret, ns) or {}
                    user, password = data.get("admin_username") or "", data.get("admin_password") or ""
                    if user and password:
                        break
                if user and password:
                    verify = (ctx.env.get("TLA_SWH_VERIFY_TLS") or "").strip().lower() in ("1", "true", "yes")
                    client = tla_swh.SwhClient(url, user, password, verify_tls=verify, dry_run=ctx.dry_run,
                                               log=ctx.log)
        if client is not None:
            cache[ns] = client
        return client

    @staticmethod
    def _no_signin(ns: str, why: str = "") -> str:
        return ("no Software Hub admin sign-in for the instance in %s (CPD_USERNAME/CPD_PASSWORD not set and no "
                "secret %s in %s%s); its users and groups are left as they are until this is fixed"
                % (ns, " or ".join(SECRET_NAMES), ns, ("; " + why) if why else ""))

    def _instances(self, ctx: Any) -> Tuple[List[Tuple[str, Any, bool]], List[Tuple[str, str]]]:
        """([(ns, client, is_primary)], [(ns, error) per instance without a client]); the primary comes first."""
        primary = self.instance_ns(ctx)
        if not primary:
            raise AdapterError("no Software Hub (ZenService) found")
        namespaces = self.namespaces(ctx) or [primary]
        out = []  # type: List[Tuple[str, Any, bool]]
        missing = []  # type: List[Tuple[str, str]]
        try:
            client = ctx.swh
        except Exception as e:  # noqa: BLE001 - reported for the primary instance below
            client, why = None, "%s: %s" % (type(e).__name__, e)
        else:
            why = ""
        if client is not None and len(namespaces) > 1:
            if hasattr(ctx, _PRIMARY_ATTR):
                primary = getattr(ctx, _PRIMARY_ATTR)
            else:
                # CPD_URL may point at another instance than the first namespace: match the host.
                host = _host(getattr(client, "base_url", ""))
                for ns in namespaces:
                    try:
                        if host and host == _host(self._url_for(ctx, ns)):
                            primary = ns
                            break
                    except Exception:  # noqa: BLE001 - no match is fine
                        continue
                setattr(ctx, _PRIMARY_ATTR, primary)
        if client is None:
            try:
                env_url = (ctx.env.get("TLA_SWH_URL") or ctx.env.get("CPD_URL") or "").strip() or None
                client = self._client_for(ctx, primary, env_url)
            except Exception as e:  # noqa: BLE001 - fail closed: reported, the subject stays pending
                why = "%s: %s" % (type(e).__name__, e)
        if client is None:
            missing.append((primary, self._no_signin(primary, why)))
        else:
            out.append((primary, client, True))
        for ns in namespaces:
            if ns == primary:
                continue
            try:
                other = self._client_for(ctx, ns)
                why = ""
            except Exception as e:  # noqa: BLE001
                other, why = None, "%s: %s" % (type(e).__name__, e)
            if other is None:
                missing.append((ns, self._no_signin(ns, why)))
            else:
                out.append((ns, other, False))
        return out, missing

    def _client(self, ctx: Any) -> Any:
        """The primary instance's client; AdapterError when there is none."""
        insts, missing = self._instances(ctx)
        for _ns, client, primary in insts:
            if primary:
                return client
        raise AdapterError(missing[0][1] if missing else "no Software Hub URL or admin credentials found")

    # -- API helpers ---------------------------------------------------------------------------------------------
    def _get_user(self, client: Any, user: str) -> Optional[Dict[str, Any]]:
        status, data = client.request("GET", "/usermgmt/v1/user/" + enc(user))
        if status == 404:
            return None
        if not _ok(status) or not isinstance(data, dict):
            raise AdapterError("reading user %s failed (HTTP %s): %s" % (user, status, _msg(data)))
        return data

    @staticmethod
    def _pages(client: Any, path: str, key: Optional[str]) -> Iterator[Dict[str, Any]]:
        sep = "&" if "?" in path else "?"
        for i in range(MAX_PAGES):
            status, data = client.request("GET", "%s%soffset=%d&limit=%d" % (path, sep, i * PAGE, PAGE))
            if not _ok(status):
                raise AdapterError("GET %s failed (HTTP %s): %s" % (path, status, _msg(data)))
            rows = data if isinstance(data, list) else ((data or {}).get(key) if key else None) or []
            for r in rows:
                yield r
            if len(rows) < PAGE:
                return
        raise AdapterError("GET %s: more than %d pages" % (path, MAX_PAGES))

    def _groups(self, client: Any) -> List[Dict[str, Any]]:
        return list(self._pages(client, "/usermgmt/v4/groups", "results"))

    def _find_group(self, client: Any, name: str) -> Optional[Dict[str, Any]]:
        for g in self._groups(client):
            if g.get("name") == name:
                return g
        return None

    @staticmethod
    def _role_ids(group: Optional[Dict[str, Any]]) -> List[str]:
        out = []  # type: List[str]
        for r in (group or {}).get("roles") or []:
            rid = r.get("role_id") if isinstance(r, dict) else r
            if rid and str(rid) not in out:
                out.append(str(rid))
        return out

    @staticmethod
    def _template_ids(client: Any, candidates: List[str]) -> List[str]:
        """The candidates that are roles create_guest_admin_users.sh made (their description says so)."""
        if not candidates:
            return []
        code, data = client.request("GET", "/usermgmt/v1/roles")
        if not _ok(code):
            raise AdapterError("listing roles failed (HTTP %s): %s" % (code, _msg(data)))
        rows = {str(r.get("id")): r for r in ((data or {}).get("rows") or []) if isinstance(r, dict)}
        return [rid for rid in candidates
                if rid in rows and TEMPLATE_MARK in str(((rows[rid].get("doc") or {}).get("description")) or "")]

    @staticmethod
    def _refused_user(client: Any, user: str) -> Optional[str]:
        if user in REFUSED_NAMES:
            return "Software Hub never disables or deletes user %s" % user
        if user == getattr(client, "username", None):
            return "%s is the account the engine signs in with; Software Hub refuses to change it" % user
        return None

    @staticmethod
    def _previous(record: Dict[str, Any], key: str) -> Any:
        return (((record or {}).get("access") or {}).get("softwarehub") or {}).get(key)

    # -- snapshots: the primary instance at the top level, the others under "instances" ---------------------------
    def _stored(self, record: Dict[str, Any], ns: str, primary: bool) -> Dict[str, Any]:
        """This instance's part of the snapshot an earlier run of this deactivation saved ({} if none)."""
        snap = ((record or {}).get("snapshot") or {}).get(self.name)
        if not isinstance(snap, dict):
            return {}
        if primary:
            if snap.get("instance_ns") not in (None, ns):
                return {}
            return {k: v for k, v in snap.items() if k not in _META_KEYS}
        part = (snap.get("instances") or {}).get(ns)
        return dict(part) if isinstance(part, dict) else {}

    @staticmethod
    def _place(composite: Dict[str, Any], ns: str, primary: bool, part: Dict[str, Any]) -> None:
        if primary:
            for k in [k for k in composite if k not in _META_KEYS]:
                del composite[k]
            composite.update(part)
        else:
            composite.setdefault("instances", {})[ns] = dict(part)

    @staticmethod
    def _parts(snap: Dict[str, Any]) -> List[Tuple[Optional[str], Dict[str, Any], bool]]:
        """[(ns or None for 'the primary', part, is_primary)] of a stored snapshot."""
        out = [(snap.get("instance_ns"), {k: v for k, v in snap.items() if k not in _META_KEYS}, True)]
        for ns, part in sorted((snap.get("instances") or {}).items()):
            if isinstance(part, dict):
                out.append((ns, part, False))
        return out

    def _own_disable(self, stored: Dict[str, Any], uid: Optional[str]) -> Optional[Dict[str, Any]]:
        """The disable snapshot an earlier run of ours saved for this account (its "disabling" marker or its
        finished snapshot), or None. The engine clears the snapshot on reactivate, so an entry here belongs to the
        current deactivation. An entry for another uid (the user was deleted and made again) does not count."""
        snap = stored
        if not isinstance(snap, dict) or snap.get("method") != "disable" or not snap.get("previous_status"):
            return None
        if uid is not None and snap.get("uid") not in (None, uid):
            return None
        return snap

    def _keep_partial(self, ctx: Any, record: Dict[str, Any], snap: Dict[str, Any]) -> None:
        """Saves snap as this adapter's snapshot, in memory and on the stored record, before a change is sent.

        The engine stores the snapshot only when deactivate returns. If the run dies after the change, the retry
        needs this to tell our own change from someone else's. Best effort: a failed save is a warning, the change
        still goes ahead."""
        if ctx.dry_run or record is None:
            return
        snapshot = dict(record.get("snapshot") or {})
        snapshot[self.name] = dict(snap)
        record["snapshot"] = snapshot
        if not record.get("subject"):
            return
        try:
            tla_store.persist(ctx, record, ["snapshot"])
        except Exception as e:  # noqa: BLE001 - best effort
            ctx.log("WARN", "  softwarehub: could not save the change marker first: %s" % e)

    # -- discover ------------------------------------------------------------------------------------------------
    def discover(self, ctx: Any, subject: Dict[str, str]) -> Optional[Dict[str, Any]]:
        insts, missing = self._instances(ctx)
        if not any(p for _n, _c, p in insts):
            raise AdapterError(missing[0][1] if missing else "no Software Hub admin sign-in found")
        result = None  # type: Optional[Dict[str, Any]]
        others = {}  # type: Dict[str, Any]
        for ns, client, primary in insts:
            if primary:
                result = self._discover_one(client, subject, ns)
                continue
            try:
                others[ns] = self._discover_one(client, subject, ns)
            except Exception as e:  # noqa: BLE001 - one instance must not hide the others
                others[ns] = {"error": str(e)[:300]}
        for ns, why in missing:
            others.setdefault(ns, {"error": why[:300]})
        if not others:
            return result
        if result is None and not any(others.values()):
            return None
        out = dict(result) if result is not None else {"instance_ns": insts[0][0], "absent": True}
        out["other_instances"] = others
        return out

    def _discover_one(self, client: Any, subject: Dict[str, str], ns: str) -> Optional[Dict[str, Any]]:
        if subject["kind"] == "group":
            g = self._find_group(client, subject["name"])
            if g is None:
                return None
            return {"instance_ns": ns, "group_id": g.get("group_id"), "roles": self._role_ids(g)}
        u = self._get_user(client, subject["name"])
        if u is None:
            return None
        return {"instance_ns": ns, "uid": None if u.get("uid") is None else str(u.get("uid")),
                "roles": sorted(str(r) for r in (u.get("user_roles") or [])),
                "groups": sorted(_group_label(g) for g in (u.get("groups") or [])),
                "account_status": u.get("current_account_status")}

    # -- deactivate ----------------------------------------------------------------------------------------------
    def deactivate(self, ctx: Any, subject: Dict[str, str], record: Dict[str, Any]) -> Dict[str, Any]:
        insts, missing = self._instances(ctx)
        name = subject["name"]
        is_group = subject["kind"] == "group"
        members = self._member_names(ctx, name, record) if is_group and insts else set()  # type: Set[str]
        composite = {}  # type: Dict[str, Any]
        multi = len(insts) + len(missing) > 1
        if multi:
            composite["instance_ns"] = next((n for n, _c, p in insts if p), self.instance_ns(ctx))
        errors = [why for _ns, why in missing]
        for ns, client, primary in insts:
            stored = self._stored(record, ns, primary)

            def save(part: Dict[str, Any], ns: str = ns, primary: bool = primary) -> None:
                self._place(composite, ns, primary, part)
                self._keep_partial(ctx, record, composite)
            where = "" if not multi else " [%s]" % ns
            try:
                if is_group:
                    part = self._deactivate_group(ctx, client, name, stored, members, save, where)
                else:
                    part = self._deactivate_user(ctx, client, name, stored, save, where)
            except Exception as e:  # noqa: BLE001 - the other instances still go ahead; kept pending
                what = str(e) if isinstance(e, AdapterError) else "%s: %s" % (type(e).__name__, e)
                errors.append(("%s: %s" % (ns, what)) if multi else what)
                partial = getattr(e, "partial_snapshot", None)
                if isinstance(partial, dict):
                    self._place(composite, ns, primary, partial)
                continue
            self._place(composite, ns, primary, part)
        if errors:
            raise AdapterError("; ".join(errors), partial_snapshot=composite or None)
        return composite

    def _deactivate_user(self, ctx: Any, client: Any, user: str, stored: Dict[str, Any],
                         save: Callable[[Dict[str, Any]], None], where: str = "") -> Dict[str, Any]:
        refused = self._refused_user(client, user)
        if refused:
            raise AdapterError(refused)
        u = self._get_user(client, user)
        if u is None:
            ctx.log("INFO", "  softwarehub%s: %s is not a Software Hub user; nothing to disable" % (where, user))
            return {"present": False}
        uid = None if u.get("uid") is None else str(u.get("uid"))
        status = u.get("current_account_status") or "enabled"
        if status == "disabled":
            # Already disabled: by an earlier, interrupted run of ours (it saved a "disabling" marker with the
            # status it saw before its PUT) or by someone else (no marker: reactivate leaves it disabled). The
            # record's access block is not used here: it comes from `set` or the last `refresh` and can be old.
            mine = self._own_disable(stored, uid)
            prev = str(mine["previous_status"]) if mine else "disabled"
            ctx.log("INFO", "  softwarehub%s: %s is already disabled%s"
                    % (where, user, " (by an earlier run of this deactivation)" if mine else
                       " (not by this engine; reactivate leaves it disabled)"))
            return {"present": True, "method": "disable", "uid": uid, "previous_status": prev}
        save({"present": True, "method": "disable", "uid": uid, "previous_status": status, "disabling": True})
        path = "/usermgmt/v1/user/%s?add_roles=true" % enc(user)
        code, data = client.request("PUT", path, {"username": user, "user_roles": [],
                                                  "current_account_status": "disabled"})
        if _ok(code):
            ctx.log("INFO", "  softwarehub%s: %s disabled (sessions and tokens end now)" % (where, user))
            return {"present": True, "method": "disable", "uid": uid, "previous_status": status}
        if code == 404:
            return {"present": False}
        if 400 <= code < 500 and code != 401 and not _REFUSAL.search(_msg(data)):
            return self._strip_user_roles(ctx, client, user, u, stored, save, "HTTP %s: %s" % (code, _msg(data)),
                                          where)
        raise AdapterError("disabling %s failed (HTTP %s): %s" % (user, code, _msg(data)))

    def _strip_user_roles(self, ctx: Any, client: Any, user: str, u: Dict[str, Any], stored: Dict[str, Any],
                          save: Callable[[Dict[str, Any]], None], why: str, where: str = "") -> Dict[str, Any]:
        uid = None if u.get("uid") is None else str(u.get("uid"))
        roles = [str(r) for r in (u.get("user_roles") or [])]
        if stored.get("method") == "roles" and stored.get("uid") in (None, uid):
            # an earlier run of this deactivation took them (its marker below); never the old access block
            roles = _uniq(roles + [str(r) for r in (stored.get("roles") or [])])
        snap = {"present": True, "method": "roles", "uid": uid, "roles": roles, "disable_error": why[:300]}
        save(snap)
        code, data = client.request("PUT", "/usermgmt/v1/user/" + enc(user), {"username": user, "user_roles": []})
        if not _ok(code):
            raise AdapterError("disable was refused (%s) and removing the roles of %s failed too (HTTP %s): %s"
                               % (why, user, code, _msg(data)), partial_snapshot=snap)
        ctx.log("WARN", "  softwarehub%s: disabling %s was refused (%s); removed its own roles instead (%s). Roles "
                        "from its Software Hub groups still apply." % (where, user, why, ", ".join(roles) or "none"))
        return snap

    # -- group members -------------------------------------------------------------------------------------------
    def _member_names(self, ctx: Any, group: str, record: Dict[str, Any]) -> Set[str]:
        """Users that are (or were, before a deactivation took them out) in the OpenShift group of this name."""
        names = set()  # type: Set[str]
        try:
            names.update(str(m) for m in (ctx.group_members(group) or []))
        except Exception as e:  # noqa: BLE001 - the recorded lists below still count
            ctx.log("WARN", "  softwarehub: could not list the members of group %s: %s" % (group, e))
        ocp = ((record or {}).get("access") or {}).get("openshift") or {}
        names.update(str(m) for m in (ocp.get("members") or []) if isinstance(ocp, dict))
        names.update(str(m) for m in (((record or {}).get("cascade") or {}).get("members") or []))
        for r in self._held_user_records(ctx):
            osnap = (r.get("snapshot") or {}).get("openshift")
            groups = set(str(g) for g in ((osnap.get("groups") if isinstance(osnap, dict) else None) or []))
            if group in groups or str(r.get("deactivated_via") or "") == "cascade:" + group:
                names.add(r["subject"]["name"])
        return names

    @staticmethod
    def _held_user_records(ctx: Any) -> List[Dict[str, Any]]:
        """User records a deactivation holds (their accounts are disabled, so lists may leave them out)."""
        # Not cached: a sweep changes record states as it goes (a cascade deactivates members before the delete).
        return [r for r in tla_store.list_records(ctx, kind="user")
                if (r.get("subject") or {}).get("kind") == "user" and r.get("state") in NOT_LIVE_STATES]

    def _member_role_copies(self, ctx: Any, client: Any, group: str, gid: Any, tmpl: List[str],
                            members: Set[str], where: str) -> Dict[str, List[str]]:
        """{member: [template roles it holds directly]} for the members of this group (as found in OpenShift, or
        Software Hub users holding one of the roles that list the group)."""
        if not tmpl:
            return {}
        names = set(members)
        listed = set()  # type: Set[str]
        for u in self._pages(client, "/usermgmt/v2/usermgmt/users", None):
            if not isinstance(u, dict) or not u.get("username"):
                continue
            if set(str(r) for r in (u.get("user_roles") or [])) & set(tmpl):
                listed.add(str(u["username"]))
        out = {}  # type: Dict[str, List[str]]
        for m in sorted(names | listed):
            refused = self._refused_user(client, m)
            if refused:
                if m in names:
                    ctx.log("WARN", "  softwarehub%s: %s; its direct roles are left as they are" % (where, refused))
                continue
            u = self._get_user(client, m)
            if u is None:
                continue
            if m not in names:
                in_group = any(isinstance(g, dict) and (str(g.get("group_id")) == str(gid) or g.get("name") == group)
                               for g in (u.get("groups") or []))
                if not in_group:
                    continue  # holds the role, but is not a member of this group
            held = [r for r in tmpl if r in [str(x) for x in (u.get("user_roles") or [])]]
            if held:
                out[m] = held
        return out

    def _strip_members(self, ctx: Any, client: Any, copies: Dict[str, List[str]], where: str) -> List[str]:
        """Removes each member's direct copies. Returns the errors (the others still go ahead)."""
        errors = []  # type: List[str]
        for m, held in sorted(copies.items()):
            u = self._get_user(client, m)
            if u is None:
                continue
            current = [str(r) for r in (u.get("user_roles") or [])]
            if not set(held) & set(current):
                continue  # an earlier run already took them
            keep = [r for r in current if r not in held]
            code, data = client.request("PUT", "/usermgmt/v1/user/" + enc(m), {"username": m, "user_roles": keep})
            if not _ok(code) and code != 404:
                errors.append("removing the direct roles %s of member %s failed (HTTP %s): %s"
                              % (", ".join(held), m, code, _msg(data)))
                continue
            ctx.log("INFO", "  softwarehub%s: member %s lost its direct copy of %s" % (where, m, ", ".join(held)))
        return errors

    # -- group deactivate ----------------------------------------------------------------------------------------
    def _deactivate_group(self, ctx: Any, client: Any, name: str, stored: Dict[str, Any], members: Set[str],
                          save: Callable[[Dict[str, Any]], None], where: str = "") -> Dict[str, Any]:
        g = self._find_group(client, name)
        if g is None:
            ctx.log("INFO", "  softwarehub%s: no Software Hub group %s; nothing to remove" % (where, name))
            return {"present": False}
        gid = g.get("group_id")
        current = self._role_ids(g)
        mine = stored if stored.get("present") and str(stored.get("group_id")) == str(gid) else {}
        # Only roles on the group now, or ones an earlier run of this deactivation took (its marker). The record's
        # access block is not used: it comes from `set` or the last `refresh`, and an admin may have removed a
        # role on purpose since; reactivate must not give that back.
        roles = _uniq(current + [str(r) for r in (mine.get("roles") or [])])
        tmpl = self._template_ids(client, roles)
        copies = {k: list(v) for k, v in (mine.get("member_roles") or {}).items()}
        for m, held in self._member_role_copies(ctx, client, name, gid, tmpl, members, where).items():
            copies[m] = _uniq((copies.get(m) or []) + held)
        snap = {"present": True, "group_id": gid, "roles": roles}  # type: Dict[str, Any]
        if copies:
            snap["member_roles"] = copies
        save(dict(snap, removing=True))
        if current:
            code, data = client.request("PATCH", "/usermgmt/v2/groups/%s" % gid,
                                        {"remove_role_identifiers": current})
            if not _ok(code):
                raise AdapterError("removing the roles of group %s failed (HTTP %s): %s" % (name, code, _msg(data)),
                                   partial_snapshot=snap)
            ctx.log("INFO", "  softwarehub%s: group %s lost its roles %s; members stay (existing tokens keep their "
                            "permissions until they expire)" % (where, name, ", ".join(current)))
        errors = self._strip_members(ctx, client, copies, where)
        if errors:
            # snap names every planned removal; reactivate only adds, so giving back one not yet taken is harmless
            raise AdapterError("; ".join(errors), partial_snapshot=snap)
        return snap

    # -- reactivate ----------------------------------------------------------------------------------------------
    def reactivate(self, ctx: Any, subject: Dict[str, str], snapshot: Any, record: Dict[str, Any]) -> None:
        Adapter.reactivate(self, ctx, subject, snapshot, record)  # LocalOnly in pod mode
        snap = snapshot if isinstance(snapshot, dict) else {}
        parts = [(ns, part, primary) for ns, part, primary in self._parts(snap) if part.get("present")]
        if not parts:
            return
        insts, missing = self._instances(ctx)
        by_ns = {ns: client for ns, client, _p in insts}
        primary_ns = next((ns for ns, _c, p in insts if p), None)
        errors = []  # type: List[str]
        multi = len(parts) > 1 or bool(snap.get("instances"))
        for ns, part, primary in parts:
            target = ns if ns is not None else primary_ns
            client = by_ns.get(target) if target else None
            if client is None and target:
                try:
                    client = self._client_for(ctx, target)
                except Exception:  # noqa: BLE001 - reported below
                    client = None
            if client is None:
                errors.append(self._no_signin(target or "?"))
                continue
            where = " [%s]" % target if multi else ""
            try:
                self._reactivate_one(ctx, client, subject, part, where)
            except Exception as e:  # noqa: BLE001 - the other instances still go ahead
                what = str(e) if isinstance(e, AdapterError) else "%s: %s" % (type(e).__name__, e)
                errors.append(("%s: %s" % (target, what)) if multi else what)
        if errors:
            raise AdapterError("; ".join(errors))

    def _reactivate_one(self, ctx: Any, client: Any, subject: Dict[str, str], snap: Dict[str, Any],
                        where: str) -> None:
        name = subject["name"]
        if subject["kind"] == "group":
            roles = [str(r) for r in snap.get("roles") or []]
            g = self._find_group(client, name)
            errors = []  # type: List[str]
            if g is None:
                ctx.log("WARN", "  softwarehub%s: group %s is gone; its roles %s can't be given back"
                        % (where, name, ", ".join(roles) or "-"))
            elif roles:
                code, data = client.request("PATCH", "/usermgmt/v2/groups/%s" % g.get("group_id"),
                                            {"add_role_identifiers": roles})
                if not _ok(code):
                    raise AdapterError("adding roles back to group %s failed (HTTP %s): %s"
                                       % (name, code, _msg(data)))
                ctx.log("INFO", "  softwarehub%s: group %s has its roles back (%s)" % (where, name, ", ".join(roles)))
            for m, held in sorted((snap.get("member_roles") or {}).items()):
                held = [str(r) for r in held or []]
                if not held:
                    continue
                code, data = client.request("PUT", "/usermgmt/v1/user/%s?add_roles=true" % enc(m),
                                            {"username": m, "user_roles": held})
                if code == 404:
                    ctx.log("WARN", "  softwarehub%s: member %s is no longer a Software Hub user; its direct roles "
                                    "%s are not given back" % (where, m, ", ".join(held)))
                elif not _ok(code):
                    errors.append("giving member %s its direct roles back failed (HTTP %s): %s"
                                  % (m, code, _msg(data)))
                else:
                    ctx.log("INFO", "  softwarehub%s: member %s has its direct roles back (%s)"
                            % (where, m, ", ".join(held)))
            if errors:
                raise AdapterError("; ".join(errors))
            return
        path = "/usermgmt/v1/user/%s?add_roles=true" % enc(name)
        if snap.get("method") == "roles":
            roles = [str(r) for r in snap.get("roles") or []]
            if not roles:
                return
            body = {"username": name, "user_roles": roles}  # type: Dict[str, Any]
            what = "roles back (%s)" % ", ".join(roles)
        else:
            if snap.get("previous_status") == "disabled":
                ctx.log("WARN", "  softwarehub%s: %s was already disabled before it expired; left disabled"
                        % (where, name))
                return
            body = {"username": name, "user_roles": [], "current_account_status": "enabled"}
            what = "enabled again"
        code, data = client.request("PUT", path, body)
        if code == 404:
            ctx.log("WARN", "  softwarehub%s: %s is no longer a Software Hub user; nothing to give back"
                    % (where, name))
            return
        if not _ok(code):
            raise AdapterError("reactivating %s failed (HTTP %s): %s" % (name, code, _msg(data)))
        ctx.log("INFO", "  softwarehub%s: %s %s" % (where, name, what))

    # -- delete --------------------------------------------------------------------------------------------------
    def delete(self, ctx: Any, subject: Dict[str, str], record: Dict[str, Any]) -> None:
        insts, missing = self._instances(ctx)
        name = subject["name"]
        is_group = subject["kind"] == "group"
        members = self._member_names(ctx, name, record) if is_group and insts else set()  # type: Set[str]
        multi = len(insts) + len(missing) > 1
        errors = [why for _ns, why in missing]
        for ns, client, primary in insts:
            where = " [%s]" % ns if multi else ""
            try:
                if is_group:
                    self._delete_group(ctx, client, name, record, self._stored(record, ns, primary), primary,
                                       members, where)
                else:
                    self._delete_user(ctx, client, name, where)
            except Exception as e:  # noqa: BLE001 - the other instances still go ahead; kept pending
                what = str(e) if isinstance(e, AdapterError) else "%s: %s" % (type(e).__name__, e)
                errors.append(("%s: %s" % (ns, what)) if multi else what)
        if errors:
            raise AdapterError("; ".join(errors))

    def _delete_user(self, ctx: Any, client: Any, user: str, where: str) -> None:
        refused = self._refused_user(client, user)
        if refused:
            raise AdapterError(refused)
        code, data = client.request("DELETE", "/icp4d-api/v1/users/" + enc(user))
        if code == 404:
            ctx.log("INFO", "  softwarehub%s: %s is not a Software Hub user (already gone)" % (where, user))
            return
        if not _ok(code):
            raise AdapterError("deleting user %s failed (HTTP %s): %s" % (user, code, _msg(data)))
        ctx.log("INFO", "  softwarehub%s: user %s deleted (project and catalog memberships are not cleaned)"
                % (where, user))

    def _delete_group(self, ctx: Any, client: Any, name: str, record: Dict[str, Any], stored: Dict[str, Any],
                      primary: bool, members: Set[str], where: str) -> None:
        g = self._find_group(client, name)
        # Role ids are only candidates here: a role is deleted only when this repo made it and nobody still has it.
        candidates = _uniq(self._role_ids(g) + [str(x) for x in (stored.get("roles") or [])] +
                           ([str(x) for x in (self._previous(record, "roles") or [])] if primary else []))
        gid = None if g is None else g.get("group_id")
        if gid is None and stored.get("present"):
            gid = stored.get("group_id")
        tmpl = self._template_ids(client, candidates)
        # Members keep a direct copy of the template role (create_guest_admin_users.sh gives it to each guest);
        # deleting the group alone would leave them their Software Hub permissions. Only the roles the group has
        # now or that our deactivation took are taken from them (the access block may name roles removed since).
        held_by_group = set(self._role_ids(g)) | set(str(x) for x in (stored.get("roles") or []))
        copies = self._member_role_copies(ctx, client, name, gid, [r for r in tmpl if r in held_by_group],
                                          members, where)
        for m, held in (stored.get("member_roles") or {}).items():
            copies[m] = _uniq((copies.get(m) or []) + [str(r) for r in held or []])
        errors = self._strip_members(ctx, client, copies, where)
        if errors:
            raise AdapterError("; ".join(errors))
        if g is None:
            ctx.log("INFO", "  softwarehub%s: no Software Hub group %s (already gone)" % (where, name))
        else:
            code, data = client.request("DELETE", "/usermgmt/v2/groups/%s" % gid)
            if not _ok(code) and code != 404:
                raise AdapterError("deleting group %s failed (HTTP %s): %s" % (name, code, _msg(data)))
            ctx.log("INFO", "  softwarehub%s: group %s deleted" % (where, name))
        if tmpl:
            self._delete_template_roles(ctx, client, name, gid, tmpl, set(copies), where)

    def _delete_template_roles(self, ctx: Any, client: Any, group: str, gid: Any, ours: List[str],
                               stripped: Set[str], where: str = "") -> None:
        in_use = {}  # type: Dict[str, str]
        for g in self._groups(client):
            if gid is not None and str(g.get("group_id")) == str(gid):
                continue  # the group just deleted (still listed in a dry run)
            for rid in self._role_ids(g):
                in_use.setdefault(rid, "group %s" % g.get("name"))
        seen = set(stripped)  # their copies were just removed (still listed in a dry run)
        if any(rid not in in_use for rid in ours):
            for u in self._pages(client, "/usermgmt/v2/usermgmt/users", None):
                uname = str(u.get("username") or "")
                if uname in seen:
                    continue
                seen.add(uname)
                for rid in u.get("user_roles") or []:
                    in_use.setdefault(str(rid), "user %s" % uname)
        if any(rid not in in_use for rid in ours):
            # The users list may leave disabled users out; the users a deactivation holds are read one by one.
            for r in self._held_user_records(ctx):
                uname = r["subject"]["name"]
                if uname in seen:
                    continue
                seen.add(uname)
                u = self._get_user(client, uname)
                for rid in (u or {}).get("user_roles") or []:
                    in_use.setdefault(str(rid), "user %s (disabled)" % uname)
        for rid in ours:
            if rid in in_use:
                ctx.log("INFO", "  softwarehub%s: role %s kept (still used by %s)" % (where, rid, in_use[rid]))
                continue
            code, data = client.request("DELETE", "/usermgmt/v1/role/%s" % urllib.parse.quote(rid, safe=""))
            if not _ok(code) and code != 404:
                raise AdapterError("deleting role %s of group %s failed (HTTP %s): %s" % (rid, group, code, _msg(data)))
            ctx.log("INFO", "  softwarehub%s: template role %s deleted (no other group or user used it)" % (where, rid))


ADAPTERS = [SoftwareHubAdapter()]
