"""Concert (Hub Keycloak) adapter of the time-limited-access engine (plan §5.4).

Concert logins are Keycloak users of the Hub's embedded Keycloak (realm concert-realm by default). What a user can
do comes from Keycloak: realm roles, client roles (concert-client Admin / User / Viewer, or any other client) and
groups. This adapter does not care which: it disables the account and leaves every role and group in place, so
reactivation gives back exactly what was there.

Users:
  discover    GET /admin/realms/<r>/users?username=<u>&exact=true, then its role-mappings and groups
  deactivate  PUT /admin/realms/<r>/users/<id> {"enabled": false}, then POST .../users/<id>/logout (ends its
              sessions; Keycloak refuses token refresh for a disabled user, so an access token already handed out
              lives at most the realm's access token lifespan, 5 min by default).
              A "disabling" marker is saved first, so a retry after an interrupted run knows the account was
              disabled by us. An account already disabled without that marker was disabled by someone else, and
              reactivate leaves it so.
  reactivate  PUT {"enabled": true} (only when we disabled it); roles and groups never left
  delete      DELETE /admin/realms/<r>/users/<id>; not found counts as done

Groups (a Keycloak group of that name, at any depth; two groups with the name is an error):
  discover    the group's path, realm / client role mappings and member usernames
  deactivate  removes the group's role mappings (realm and every client), members stay; the roles taken are kept
              in the snapshot (and saved before the change, as with users)
  reactivate  adds those role mappings back (looked up by name, so a role deleted meanwhile is reported)
  delete      DELETE /admin/realms/<r>/groups/<id>

Nothing here is tied to one user, role or client. Settings (ctx.env):
  TLA_CONCERT_REALM          realm of the Concert users [concert-realm]
  TLA_CONCERT_ADMIN_REALM    realm the admin signs in to [master]
  TLA_CONCERT_NAMESPACE      Hub namespace; else PROJECT_CONCERT_HUB, else ibm-platform-hub
  TLA_CONCERT_KC_URL         Keycloak base URL (.../sys/internal/kc); else the Hub gateway service in the pod
                             (https://ibm-solis-hub-gw-svc.<ns>.svc.cluster.local:11443/sys/internal/kc), the
                             solis-hub route locally
  TLA_CONCERT_KC_ADMIN_USERNAME / TLA_CONCERT_KC_ADMIN_PASSWORD
                             admin sign-in; else the Hub's secret app-cfg-oob-secret (KC_BOOTSTRAP_ADMIN_USERNAME /
                             KC_BOOTSTRAP_ADMIN_PASSWORD) locally, or the sweeper's copy (below) in the pod
  TLA_CONCERT_VERIFY_TLS     true to verify the Keycloak certificate [false: the Hub uses its own CA]
  TLA_CONCERT_PROTECTED      extra usernames the adapter never disables or deletes (comma separated); the Concert
                             admin ($CONCERT_ADMIN_USERNAME, $CONCERT_UI_USERNAME, default concertadmin) always is

The sweeper's copy: app-cfg-oob-secret also holds the Hub's database passwords, so the sweeper is not given access
to it. Instead a local run (cluster-admin) keeps a Secret tla-concert-keycloak in the records namespace with only
the Keycloak admin sign-in, the Hub namespace, URL and realm (sync_pod_secret; install_watcher.zsh writes it too).
In the pod, applies() is true when that copy exists.

Python 3.9 compatible, standard library only. The password is never printed or logged.
"""
from __future__ import annotations

import base64
import json
import os
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional, Tuple

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from tla_adapters import Adapter, AdapterError, LocalOnly  # noqa: E402
import tla_store  # noqa: E402

DEFAULT_REALM = "concert-realm"
DEFAULT_ADMIN_REALM = "master"
DEFAULT_NAMESPACE = "ibm-platform-hub"
DEFAULT_ADMIN_USERS = ("concertadmin",)
HUB_SECRET = "app-cfg-oob-secret"
HUB_ROUTE = "solis-hub"
POD_SECRET = "tla-concert-keycloak"
POD_SECRET_LABEL = ("time-limited-access.ibm-install-scripts/component", "sweeper")
KC_PATH = "/sys/internal/kc"
PAGE = 100
MAX_PAGES = 100

# Test hook: callable(ctx) -> client or None. When set, the adapter uses its result instead of building one.
CLIENT_FACTORY = None  # type: Optional[Callable[[Any], Any]]

_CACHE_ATTR = "_tla_concert_where"
_CLIENT_ATTR = "_tla_concert_client"
_SYNCED_ATTR = "_tla_concert_synced"


class KcError(Exception):
    """Keycloak could not be reached or refused the admin sign-in."""


def _truthy(v: Any) -> bool:
    return str(v or "").strip().lower() in ("1", "true", "yes")


def _msg(data: Any) -> str:
    if isinstance(data, dict):
        for k in ("errorMessage", "error_description", "error", "message"):
            if data.get(k):
                return str(data[k])[:300]
    return str(data or "")[:300]


def _ok(status: int) -> bool:
    return 200 <= int(status) < 300


# ---------------------------------------------------------------------------------------------------------------
# Keycloak admin REST client
# ---------------------------------------------------------------------------------------------------------------
class KcClient:
    """KcClient(base_url, username, password, realm, admin_realm="master", verify_tls=False, opener=None,
    dry_run=False, log=None)

    request(method, path, body=None) -> (status, parsed JSON or text); path is relative to /admin/realms/<realm>.
    Signs in lazily (password grant, client admin-cli, admin realm) and once more on a 401: the master realm's
    tokens live 60 s. Dry run: GET goes through, other methods are logged and answer (204, None). Network failures
    raise KcError, and every later request in the run fails at once (fail fast, like the Software Hub client).
    """

    def __init__(self, base_url: str, username: str, password: str, realm: str = DEFAULT_REALM,
                 admin_realm: str = DEFAULT_ADMIN_REALM, verify_tls: bool = False, opener: Any = None,
                 dry_run: bool = False, log: Optional[Callable[[str, str], None]] = None, timeout: int = 60):
        self.base_url = str(base_url).rstrip("/")
        self.username = username
        self._password = password
        self.realm = realm
        self.admin_realm = admin_realm
        self.dry_run = dry_run
        self.timeout = timeout
        self._log = log
        self._token = None  # type: Optional[str]
        self._unreachable = None  # type: Optional[str]
        if opener is None:
            sctx = ssl.create_default_context() if verify_tls else ssl._create_unverified_context()
            opener = urllib.request.build_opener(urllib.request.HTTPSHandler(context=sctx))
        self.opener = opener

    def __repr__(self) -> str:
        return "KcClient(%r, realm=%r, user=%r)" % (self.base_url, self.realm, self.username)

    def log(self, level: str, msg: str) -> None:
        if self._log:
            self._log(level, msg)

    def _give_up(self, why: str) -> KcError:
        self._unreachable = why
        self.log("WARN", "concert: Keycloak is unreachable (%s); not tried again in this run" % why)
        return KcError(why)

    def _send(self, method: str, url: str, data: Optional[bytes], headers: Dict[str, str]) -> Tuple[int, Any]:
        req = urllib.request.Request(url, data=data, method=method, headers=headers)
        try:
            resp = self.opener.open(req, timeout=self.timeout)
            status = getattr(resp, "status", None) or resp.getcode()
            raw = resp.read()
        except urllib.error.HTTPError as e:
            status = e.code
            try:
                raw = e.read()
            except Exception:
                raw = b""
        except (urllib.error.URLError, OSError, ValueError) as e:
            path = urllib.parse.urlparse(url).path
            raise self._give_up("%s %s: %s" % (method, path, getattr(e, "reason", e)))
        text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw or "")
        try:
            return int(status), (json.loads(text) if text.strip() else None)
        except ValueError:
            return int(status), text

    def sign_in(self) -> None:
        form = urllib.parse.urlencode({"grant_type": "password", "client_id": "admin-cli",
                                       "username": self.username, "password": self._password}).encode()
        url = "%s/realms/%s/protocol/openid-connect/token" % (self.base_url, urllib.parse.quote(self.admin_realm))
        status, data = self._send("POST", url, form, {"Accept": "application/json",
                                                      "Content-Type": "application/x-www-form-urlencoded"})
        token = data.get("access_token") if isinstance(data, dict) else None
        if status != 200 or not token:
            raise self._give_up("Keycloak admin sign-in as %r (realm %s) failed (HTTP %s)"
                                % (self.username, self.admin_realm, status))
        self._token = token

    def request(self, method: str, path: str, body: Any = None) -> Tuple[int, Any]:
        method = method.upper()
        if self.dry_run and method not in ("GET", "HEAD"):
            shown = "" if body is None else " " + json.dumps(body, sort_keys=True)
            self.log("INFO", "[DRY-RUN] would send %s %s%s" % (method, path, shown))
            return 204, None
        if self._unreachable:
            raise KcError("Keycloak unreachable earlier in this run (%s); not tried again" % self._unreachable)
        if not self._token:
            self.sign_in()
        url = "%s/admin/realms/%s%s" % (self.base_url, urllib.parse.quote(self.realm),
                                        path if path.startswith("/") else "/" + path)
        data = None if body is None else json.dumps(body).encode("utf-8")

        def headers() -> Dict[str, str]:
            h = {"Accept": "application/json", "Authorization": "Bearer " + str(self._token)}
            if data is not None:
                h["Content-Type"] = "application/json"
            return h
        status, out = self._send(method, url, data, headers())
        if status == 401:
            self._token = None
            self.sign_in()
            status, out = self._send(method, url, data, headers())
        return status, out


# ---------------------------------------------------------------------------------------------------------------
# where Keycloak is, and the sign-in
# ---------------------------------------------------------------------------------------------------------------
def _env(ctx: Any, *names: str) -> str:
    for n in names:
        v = (ctx.env.get(n) or "").strip()
        if v:
            return v
    return ""


def _b64(text: str) -> str:
    return base64.b64encode(str(text).encode("utf-8")).decode("ascii")


def hub_namespace(ctx: Any) -> Optional[str]:
    """The Hub namespace (local mode): the configured one, else ibm-platform-hub, when its secret
    app-cfg-oob-secret exists. None when there is no Hub. Kube errors raise."""
    wanted = _env(ctx, "TLA_CONCERT_NAMESPACE", "PROJECT_CONCERT_HUB")
    for ns in ([wanted] if wanted else []) + ([DEFAULT_NAMESPACE] if wanted != DEFAULT_NAMESPACE else []):
        if ctx.kube.get("secret", HUB_SECRET, ns) is not None:
            return ns
    return None


def where(ctx: Any) -> Optional[Dict[str, str]]:
    """{"namespace", "url", "realm", "admin_realm", "username", "password"} or None when this cluster has no Hub
    this adapter can find (cached on ctx). Kube errors raise. The password may be "" (then sign-in fails clearly).
    """
    if hasattr(ctx, _CACHE_ATTR):
        return getattr(ctx, _CACHE_ATTR)
    info = None  # type: Optional[Dict[str, str]]
    realm = _env(ctx, "TLA_CONCERT_REALM") or DEFAULT_REALM
    admin_realm = _env(ctx, "TLA_CONCERT_ADMIN_REALM") or DEFAULT_ADMIN_REALM
    user = _env(ctx, "TLA_CONCERT_KC_ADMIN_USERNAME")
    password = ctx.env.get("TLA_CONCERT_KC_ADMIN_PASSWORD") or ""
    url = _env(ctx, "TLA_CONCERT_KC_URL")
    if ctx.mode == "pod":
        copy = ctx.kube.secret_data(POD_SECRET, ctx.namespace)
        if copy is not None:
            ns = copy.get("namespace") or _env(ctx, "TLA_CONCERT_NAMESPACE") or DEFAULT_NAMESPACE
            info = {"namespace": ns,
                    "url": url or copy.get("url") or
                    "https://ibm-solis-hub-gw-svc.%s.svc.cluster.local:11443%s" % (ns, KC_PATH),
                    "realm": _env(ctx, "TLA_CONCERT_REALM") or copy.get("realm") or realm,
                    "admin_realm": _env(ctx, "TLA_CONCERT_ADMIN_REALM") or copy.get("admin_realm") or admin_realm,
                    "username": user or copy.get("username") or "",
                    "password": password or copy.get("password") or ""}
    else:
        ns = hub_namespace(ctx)
        if ns is not None:
            if not url:
                route = ctx.kube.get("route.route.openshift.io", HUB_ROUTE, ns)
                host = ((route or {}).get("spec") or {}).get("host")
                url = ("https://%s%s" % (host, KC_PATH)) if host else ""
            if not (user and password):
                data = ctx.kube.secret_data(HUB_SECRET, ns) or {}
                user = user or data.get("KC_BOOTSTRAP_ADMIN_USERNAME") or ""
                password = password or data.get("KC_BOOTSTRAP_ADMIN_PASSWORD") or ""
            info = {"namespace": ns, "url": url, "realm": realm, "admin_realm": admin_realm,
                    "username": user, "password": password}
    setattr(ctx, _CACHE_ATTR, info)
    return info


def sync_pod_secret(ctx: Any, info: Dict[str, str]) -> None:
    """Local runs only: keeps the sweeper's copy of the sign-in (Secret tla-concert-keycloak in the records
    namespace) equal to what this run found. The pod's URL is the in-cluster gateway service, unless
    TLA_CONCERT_KC_URL is set. Once per run; best effort (a warning), skipped in dry run or when the records
    namespace does not exist yet."""
    if ctx.mode == "pod" or ctx.dry_run or getattr(ctx, _SYNCED_ATTR, False):
        return
    setattr(ctx, _SYNCED_ATTR, True)
    if not (info.get("username") and info.get("password")):
        return
    try:
        if ctx.kube.get("namespace", ctx.namespace) is None:
            return
        pod_url = _env(ctx, "TLA_CONCERT_KC_URL") or \
            "https://ibm-solis-hub-gw-svc.%s.svc.cluster.local:11443%s" % (info["namespace"], KC_PATH)
        want = {"namespace": info["namespace"], "url": pod_url, "realm": info["realm"],
                "admin_realm": info["admin_realm"], "username": info["username"], "password": info["password"]}
        have = ctx.kube.secret_data(POD_SECRET, ctx.namespace)
        if have is not None and all(have.get(k) == v for k, v in want.items()):
            return
        obj = {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
               "metadata": {"name": POD_SECRET, "namespace": ctx.namespace,
                            "labels": {POD_SECRET_LABEL[0]: POD_SECRET_LABEL[1]}},
               "data": {k: _b64(v) for k, v in want.items()}}
        # create / replace, never apply: apply would copy the password into an annotation
        if have is None:
            ctx.kube.create(obj)
        else:
            ctx.kube.replace(obj)
        ctx.log("INFO", "concert: the watcher's Keycloak sign-in (secret %s/%s) %s"
                % (ctx.namespace, POD_SECRET, "created" if have is None else "updated"))
    except Exception as e:  # noqa: BLE001 - best effort; the pod then reports a missing / stale sign-in
        ctx.log("WARN", "concert: could not write the watcher's Keycloak sign-in (secret %s/%s): %s"
                % (ctx.namespace, POD_SECRET, e))


# ---------------------------------------------------------------------------------------------------------------
# the adapter
# ---------------------------------------------------------------------------------------------------------------
class ConcertAdapter(Adapter):
    name = "concert"
    derived_from = None

    def applies(self, ctx: Any) -> bool:
        info = where(ctx)
        if info is None:
            return False
        sync_pod_secret(ctx, info)
        return True

    # -- plumbing ------------------------------------------------------------------------------------------------
    def _client(self, ctx: Any) -> Any:
        cached = getattr(ctx, _CLIENT_ATTR, None)
        if cached is not None:
            return cached
        if CLIENT_FACTORY is not None:
            client = CLIENT_FACTORY(ctx)
        else:
            info = where(ctx)
            if info is None:
                raise AdapterError("concert: no Hub Keycloak found on this cluster")
            if not info.get("url"):
                raise AdapterError("concert: no Keycloak URL for the Hub in %s (no route %s; set TLA_CONCERT_KC_URL)"
                                   % (info["namespace"], HUB_ROUTE))
            if not (info.get("username") and info.get("password")):
                where_from = ("secret %s/%s" % (ctx.namespace, POD_SECRET)) if ctx.mode == "pod" else \
                    ("secret %s/%s" % (info["namespace"], HUB_SECRET))
                raise AdapterError("concert: no Keycloak admin sign-in (%s has none, and "
                                   "TLA_CONCERT_KC_ADMIN_USERNAME/PASSWORD are not set)" % where_from)
            client = KcClient(info["url"], info["username"], info["password"], realm=info["realm"],
                              admin_realm=info["admin_realm"], verify_tls=_truthy(ctx.env.get("TLA_CONCERT_VERIFY_TLS")),
                              dry_run=ctx.dry_run, log=ctx.log)
        if client is None:
            raise AdapterError("concert: no Keycloak client")
        setattr(ctx, _CLIENT_ATTR, client)
        return client

    @staticmethod
    def _call(client: Any, method: str, path: str, body: Any = None, ok404: bool = False) -> Any:
        try:
            status, data = client.request(method, path, body)
        except KcError as e:
            raise AdapterError("concert: %s" % e)
        if status == 404 and ok404:
            return None
        if not _ok(status):
            raise AdapterError("concert: %s %s failed (HTTP %s): %s" % (method, path.split("?", 1)[0], status,
                                                                       _msg(data)))
        return data

    def protected_names(self, ctx: Any) -> List[str]:
        names = set(DEFAULT_ADMIN_USERS)
        for key in ("CONCERT_ADMIN_USERNAME", "CONCERT_UI_USERNAME"):
            v = _env(ctx, key)
            if v:
                names.add(v.lower())
        for v in (ctx.env.get("TLA_CONCERT_PROTECTED") or "").split(","):
            if v.strip():
                names.add(v.strip().lower())
        return sorted(names)

    def _refuse(self, ctx: Any, user: str) -> None:
        if user.lower() in self.protected_names(ctx):
            raise AdapterError("concert: %s is a protected Concert admin account (TLA_CONCERT_PROTECTED, "
                               "CONCERT_ADMIN_USERNAME); not disabled or deleted" % user)

    def _keep_partial(self, ctx: Any, record: Optional[Dict[str, Any]], snap: Dict[str, Any]) -> None:
        """Saves snap as this adapter's snapshot on the stored record before a change is sent (see the Software Hub
        adapter): a retry after an interrupted run can then tell our change from someone else's."""
        if ctx.dry_run or not record or not record.get("subject"):
            return
        snapshot = dict(record.get("snapshot") or {})
        snapshot[self.name] = dict(snap)
        record["snapshot"] = snapshot
        try:
            tla_store.persist(ctx, record, ["snapshot"])
        except Exception as e:  # noqa: BLE001 - best effort
            ctx.log("WARN", "  concert: could not save the change marker first: %s" % e)

    @staticmethod
    def _stored(record: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        snap = ((record or {}).get("snapshot") or {}).get("concert")
        return snap if isinstance(snap, dict) else {}

    # -- lookups -------------------------------------------------------------------------------------------------
    def _find_user(self, client: Any, name: str) -> Optional[Dict[str, Any]]:
        q = urllib.parse.urlencode({"username": name, "exact": "true", "briefRepresentation": "false"})
        users = self._call(client, "GET", "/users?" + q) or []
        # Keycloak stores usernames in lower case; exact=true is honoured, the check here is for old servers
        found = [u for u in users if isinstance(u, dict) and str(u.get("username", "")).lower() == name.lower()]
        return found[0] if found else None

    def _user_by_id(self, client: Any, uid: str) -> Optional[Dict[str, Any]]:
        return self._call(client, "GET", "/users/%s" % urllib.parse.quote(uid), ok404=True)

    def _role_mappings(self, client: Any, base: str) -> Dict[str, Any]:
        """{"realm": [role names], "clients": {clientId: [role names]}} of a user or group (direct mappings)."""
        data = self._call(client, "GET", base + "/role-mappings") or {}
        realm = sorted(str(r.get("name")) for r in (data.get("realmMappings") or []) if r.get("name"))
        clients = {}  # type: Dict[str, List[str]]
        for cid, m in (data.get("clientMappings") or {}).items():
            names = sorted(str(r.get("name")) for r in (m.get("mappings") or []) if r.get("name"))
            if names:
                clients[str(m.get("client") or cid)] = names
        return {"realm": realm, "clients": clients}

    def _user_groups(self, client: Any, uid: str) -> List[str]:
        data = self._call(client, "GET", "/users/%s/groups" % urllib.parse.quote(uid)) or []
        return sorted(str(g.get("path") or g.get("name")) for g in data if isinstance(g, dict))

    def _find_group(self, client: Any, name: str) -> Optional[Dict[str, Any]]:
        """The one group named `name` (at any depth). Two of them is an error: we would not know which one."""
        found = []  # type: List[Dict[str, Any]]

        def walk(groups: Any) -> None:
            for g in groups or []:
                if not isinstance(g, dict):
                    continue
                if g.get("name") == name:
                    found.append(g)
                walk(g.get("subGroups"))
        first = 0
        for _ in range(MAX_PAGES):
            q = urllib.parse.urlencode({"search": name, "first": first, "max": PAGE, "briefRepresentation": "false"})
            page = self._call(client, "GET", "/groups?" + q) or []
            walk(page)
            if len(page) < PAGE:
                break
            first += PAGE
        uniq = {g.get("id"): g for g in found}
        if len(uniq) > 1:
            raise AdapterError("concert: %d Keycloak groups are named %s (%s); rename one or leave Concert out"
                               % (len(uniq), name, ", ".join(sorted(str(g.get("path")) for g in uniq.values()))))
        return next(iter(uniq.values()), None)

    def _group_members(self, client: Any, gid: str) -> List[str]:
        out = []  # type: List[str]
        first = 0
        for _ in range(MAX_PAGES):
            q = urllib.parse.urlencode({"first": first, "max": PAGE, "briefRepresentation": "true"})
            page = self._call(client, "GET", "/groups/%s/members?%s" % (urllib.parse.quote(gid), q)) or []
            out.extend(str(u.get("username")) for u in page if isinstance(u, dict))
            if len(page) < PAGE:
                break
            first += PAGE
        return sorted(out)

    def _client_uuid(self, client: Any, client_id: str) -> Optional[str]:
        q = urllib.parse.urlencode({"clientId": client_id})
        data = self._call(client, "GET", "/clients?" + q) or []
        hit = [c for c in data if isinstance(c, dict) and c.get("clientId") == client_id]
        return str(hit[0]["id"]) if hit else None

    # -- discover ------------------------------------------------------------------------------------------------
    def discover(self, ctx: Any, subject: Dict[str, str]) -> Optional[Dict[str, Any]]:
        client = self._client(ctx)
        info = where(ctx) or {}
        if subject["kind"] == "group":
            g = self._find_group(client, subject["name"])
            if g is None:
                return None
            gid = str(g["id"])
            return {"realm": info.get("realm") or client.realm, "group_id": gid, "path": g.get("path"),
                    "roles": self._role_mappings(client, "/groups/%s" % urllib.parse.quote(gid)),
                    "members": self._group_members(client, gid)}
        u = self._find_user(client, subject["name"])
        if u is None:
            return None
        uid = str(u["id"])
        return {"realm": info.get("realm") or client.realm, "user_id": uid, "enabled": bool(u.get("enabled", True)),
                "roles": self._role_mappings(client, "/users/%s" % urllib.parse.quote(uid)),
                "groups": self._user_groups(client, uid)}

    # -- deactivate ----------------------------------------------------------------------------------------------
    def deactivate(self, ctx: Any, subject: Dict[str, str], record: Dict[str, Any]) -> Dict[str, Any]:
        if subject["kind"] == "group":
            return self._deactivate_group(ctx, subject["name"], record)
        return self._deactivate_user(ctx, subject["name"], record)

    def _deactivate_user(self, ctx: Any, name: str, record: Dict[str, Any]) -> Dict[str, Any]:
        self._refuse(ctx, name)
        client = self._client(ctx)
        u = self._find_user(client, name)
        if u is None:
            ctx.log("INFO", "  concert: %s is not a Concert (Keycloak) user; nothing to disable" % name)
            return {"present": False}
        uid = str(u["id"])
        stored = self._stored(record)
        mine = stored if stored.get("method") == "disable" and stored.get("user_id") == uid else None
        if not u.get("enabled", True):
            prev = bool(mine.get("was_enabled")) if mine else False
            ctx.log("INFO", "  concert: %s is already disabled%s" % (
                name, " (by an earlier run of this deactivation)" if mine else
                " (not by this engine; reactivate leaves it disabled)"))
            snap = {"present": True, "method": "disable", "user_id": uid, "was_enabled": prev}
            if prev:
                self._logout(ctx, client, uid, name, snap)
            return snap
        snap = {"present": True, "method": "disable", "user_id": uid, "was_enabled": True}
        self._keep_partial(ctx, record, dict(snap, disabling=True))
        self._call(client, "PUT", "/users/%s" % urllib.parse.quote(uid), {"enabled": False})
        ctx.log("INFO", "  concert: %s disabled (roles and groups kept)" % name)
        self._logout(ctx, client, uid, name, snap)
        return snap

    def _logout(self, ctx: Any, client: Any, uid: str, name: str, snap: Dict[str, Any]) -> None:
        try:
            self._call(client, "POST", "/users/%s/logout" % urllib.parse.quote(uid))
        except AdapterError as e:
            # disabled already; the sessions end on their own (no refresh for a disabled user). Retried next sweep.
            raise AdapterError("%s (the account is disabled; ending its sessions failed)" % e, partial_snapshot=snap)
        ctx.log("INFO", "  concert: %s: sessions ended" % name)

    def _deactivate_group(self, ctx: Any, name: str, record: Dict[str, Any]) -> Dict[str, Any]:
        client = self._client(ctx)
        g = self._find_group(client, name)
        if g is None:
            ctx.log("INFO", "  concert: no Keycloak group %s; nothing to take away" % name)
            return {"present": False}
        gid = str(g["id"])
        base = "/groups/%s" % urllib.parse.quote(gid)
        stored = self._stored(record)
        taken = {"realm": [], "clients": {}}  # type: Dict[str, Any]
        if stored.get("method") == "roles" and stored.get("group_id") == gid:
            prev = stored.get("roles") or {}
            taken["realm"] = list(prev.get("realm") or [])
            taken["clients"] = {k: list(v) for k, v in (prev.get("clients") or {}).items()}
        raw = self._call(client, "GET", base + "/role-mappings") or {}
        realm_reps = [r for r in (raw.get("realmMappings") or []) if r.get("name")]
        client_reps = {}  # type: Dict[str, Tuple[str, List[Dict[str, Any]]]]
        for cuuid, m in (raw.get("clientMappings") or {}).items():
            reps = [r for r in (m.get("mappings") or []) if r.get("name")]
            if reps:
                client_reps[str(m.get("client") or cuuid)] = (str(m.get("id") or cuuid), reps)
        for r in realm_reps:
            if r["name"] not in taken["realm"]:
                taken["realm"].append(r["name"])
        for cname, (_cu, reps) in client_reps.items():
            lst = taken["clients"].setdefault(cname, [])
            lst.extend(r["name"] for r in reps if r["name"] not in lst)
        snap = {"present": True, "method": "roles", "group_id": gid, "path": g.get("path"),
                "roles": {"realm": sorted(taken["realm"]),
                          "clients": {k: sorted(v) for k, v in taken["clients"].items()}}}
        if not realm_reps and not client_reps:
            ctx.log("INFO", "  concert: group %s has no role mappings left to take away" % name)
            return snap
        self._keep_partial(ctx, record, dict(snap, removing=True))
        if realm_reps:
            self._call(client, "DELETE", base + "/role-mappings/realm", realm_reps)
        for cname, (cuuid, reps) in client_reps.items():
            self._call(client, "DELETE", base + "/role-mappings/clients/%s" % urllib.parse.quote(cuuid), reps)
        ctx.log("INFO", "  concert: group %s: role mappings removed (%s); members stay"
                % (name, _roles_text(snap["roles"])))
        return snap

    # -- reactivate ----------------------------------------------------------------------------------------------
    def reactivate(self, ctx: Any, subject: Dict[str, str], snapshot: Any, record: Dict[str, Any]) -> None:
        if ctx.mode == "pod":
            raise LocalOnly("concert: reactivate runs locally only")
        snap = snapshot if isinstance(snapshot, dict) else {}
        if not snap.get("present"):
            return
        client = self._client(ctx)
        name = subject["name"]
        if subject["kind"] == "group":
            self._reactivate_group(ctx, client, name, snap)
            return
        if not snap.get("was_enabled"):
            ctx.log("INFO", "  concert: %s was disabled before the time limit; left disabled" % name)
            return
        u = self._user_by_id(client, str(snap.get("user_id") or "")) if snap.get("user_id") else None
        if u is None:
            u = self._find_user(client, name)
        if u is None:
            raise AdapterError("concert: user %s is gone from Keycloak; nothing to enable" % name)
        if u.get("enabled", True):
            ctx.log("INFO", "  concert: %s is already enabled" % name)
            return
        self._call(client, "PUT", "/users/%s" % urllib.parse.quote(str(u["id"])), {"enabled": True})
        ctx.log("INFO", "  concert: %s enabled again (same password, roles and groups)" % name)

    def _reactivate_group(self, ctx: Any, client: Any, name: str, snap: Dict[str, Any]) -> None:
        g = self._find_group(client, name)
        if g is None:
            raise AdapterError("concert: group %s is gone from Keycloak; its roles can't be given back" % name)
        base = "/groups/%s" % urllib.parse.quote(str(g["id"]))
        roles = snap.get("roles") or {}
        missing = []  # type: List[str]
        realm_reps = []
        for rn in roles.get("realm") or []:
            rep = self._call(client, "GET", "/roles/%s" % urllib.parse.quote(rn), ok404=True)
            if rep is None:
                missing.append(rn)
            else:
                realm_reps.append(rep)
        if realm_reps:
            self._call(client, "POST", base + "/role-mappings/realm", realm_reps)
        for cname, names in (roles.get("clients") or {}).items():
            cuuid = self._client_uuid(client, cname)
            if cuuid is None:
                missing.extend("%s/%s" % (cname, n) for n in names)
                continue
            reps = []
            for rn in names:
                rep = self._call(client, "GET", "/clients/%s/roles/%s" % (urllib.parse.quote(cuuid),
                                                                          urllib.parse.quote(rn)), ok404=True)
                if rep is None:
                    missing.append("%s/%s" % (cname, rn))
                else:
                    reps.append(rep)
            if reps:
                self._call(client, "POST", base + "/role-mappings/clients/%s" % urllib.parse.quote(cuuid), reps)
        if missing:
            raise AdapterError("concert: group %s: roles no longer in Keycloak, not given back: %s"
                               % (name, ", ".join(missing)))
        ctx.log("INFO", "  concert: group %s: role mappings given back (%s)" % (name, _roles_text(roles)))

    # -- delete --------------------------------------------------------------------------------------------------
    def delete(self, ctx: Any, subject: Dict[str, str], record: Dict[str, Any]) -> None:
        client = self._client(ctx)
        name = subject["name"]
        if subject["kind"] == "group":
            g = self._find_group(client, name)
            if g is None:
                return
            self._call(client, "DELETE", "/groups/%s" % urllib.parse.quote(str(g["id"])), ok404=True)
            ctx.log("INFO", "  concert: Keycloak group %s deleted" % name)
            return
        self._refuse(ctx, name)
        u = self._find_user(client, name)
        if u is None:
            return
        self._call(client, "DELETE", "/users/%s" % urllib.parse.quote(str(u["id"])), ok404=True)
        ctx.log("INFO", "  concert: Keycloak user %s deleted" % name)


def _roles_text(roles: Dict[str, Any]) -> str:
    parts = list(roles.get("realm") or [])
    for c, names in sorted((roles.get("clients") or {}).items()):
        parts.extend("%s/%s" % (c, n) for n in names)
    return ", ".join(parts) or "none"


ADAPTERS = [ConcertAdapter()]
