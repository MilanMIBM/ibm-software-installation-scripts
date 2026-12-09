"""Tests for the Concert (Hub Keycloak) adapter (tla_concert.py).

Keycloak is faked behind a urllib-style opener (FakeKeycloak, no network). The adapter is driven directly and
through the engine (tla.main via fakes.tla.cli), locally and in pod mode.
"""
import base64
import json
import sys
import urllib.error
import urllib.parse
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tests"))

from fakes.tla import FakeKube, cli, engine, make_ctx  # noqa: E402

E = engine()
import tla_concert  # noqa: E402

AdapterError = E.tla_adapters.AdapterError
LocalOnly = E.tla_adapters.LocalOnly
CONCERT = tla_concert.ConcertAdapter
REALM = "concert-realm"
HUB_NS = "ibm-platform-hub"
TLA_NS = "time-limited-access"
USER = {"kind": "user", "name": "concertguest1"}


class _Resp:
    def __init__(self, status, body):
        self.status = status
        self._raw = b"" if body is None else json.dumps(body).encode()

    def getcode(self):
        return self.status

    def read(self):
        return self._raw


class FakeKeycloak:
    """Users, groups, roles and clients of one realm, behind the Keycloak admin REST paths the adapter uses."""

    BASE = "https://kc.fake/sys/internal/kc"

    def __init__(self, admin=("kcadmin", "kc-pw")):
        self.admin = admin
        self.clients = {"concert-client": "cuuid-concert", "other-app": "cuuid-other"}
        self.client_roles = {"concert-client": {"Admin", "User", "Viewer"}, "other-app": {"editor"}}
        self.realm_roles = {"default-roles-concert-realm", "offline_access", "auditor"}
        self.users = {}     # id -> dict(username, enabled, realm, clients, groups)
        self.groups = {}    # id -> dict(name, path, parent, realm, clients)
        self.sessions = {}  # id -> count
        self.requests = []
        self.down = False
        self.tokens = set()
        self._n = 0

    # -- setup ---------------------------------------------------------------------------------------------------
    def add_user(self, name, enabled=True, realm=("default-roles-concert-realm",), clients=None, groups=()):
        self._n += 1
        uid = "u-%d" % self._n
        self.users[uid] = {"username": name, "enabled": enabled, "realm": list(realm),
                           "clients": {k: list(v) for k, v in (clients or {}).items()}, "groups": list(groups)}
        self.sessions[uid] = 1
        return uid

    def add_group(self, name, parent=None, realm=(), clients=None):
        self._n += 1
        gid = "g-%d" % self._n
        path = (self.groups[parent]["path"] if parent else "") + "/" + name
        self.groups[gid] = {"name": name, "path": path, "parent": parent, "realm": list(realm),
                            "clients": {k: list(v) for k, v in (clients or {}).items()}}
        return gid

    def user(self, name):
        return next((dict(u, id=i) for i, u in self.users.items() if u["username"] == name), None)

    def client(self, dry_run=False, log=None):
        return tla_concert.KcClient(self.BASE, self.admin[0], self.admin[1], realm=REALM, opener=self,
                                    dry_run=dry_run, log=log)

    def writes(self):
        return [(m, p) for m, p, _b in self.requests if m != "GET" and "openid-connect" not in p]

    # -- reps ----------------------------------------------------------------------------------------------------
    def _mappings(self, realm, clients):
        return {"realmMappings": [{"id": "r-" + r, "name": r} for r in realm],
                "clientMappings": {self.clients[c]: {"id": self.clients[c], "client": c,
                                                     "mappings": [{"id": "cr-" + r, "name": r} for r in names]}
                                   for c, names in clients.items() if names}}

    def _group_rep(self, gid):
        g = self.groups[gid]
        return {"id": gid, "name": g["name"], "path": g["path"],
                "subGroups": [self._group_rep(k) for k, v in self.groups.items() if v["parent"] == gid]}

    # -- opener --------------------------------------------------------------------------------------------------
    def open(self, req, timeout=None):
        if self.down:
            raise urllib.error.URLError("connection refused (fake)")
        url = urllib.parse.urlparse(req.full_url)
        assert req.full_url.startswith(self.BASE)
        path = url.path[len(urllib.parse.urlparse(self.BASE).path):]
        q = dict(urllib.parse.parse_qsl(url.query))
        method = req.get_method()
        raw = req.data.decode() if req.data else ""
        if path.endswith("/openid-connect/token"):
            form = dict(urllib.parse.parse_qsl(raw))
            self.requests.append((method, path, {"username": form.get("username")}))
            assert path == "/realms/master/protocol/openid-connect/token"
            if (form.get("username"), form.get("password")) == tuple(self.admin):
                tok = "t%d" % (len(self.tokens) + 1)
                self.tokens.add(tok)
                return _Resp(200, {"access_token": tok})
            return _Resp(401, {"error": "invalid_grant"})
        body = json.loads(raw) if raw else None
        self.requests.append((method, path + ("?" + url.query if url.query else ""), body))
        if (req.get_header("Authorization") or "").replace("Bearer ", "") not in self.tokens:
            return _Resp(401, {"error": "HTTP 401 Unauthorized"})
        prefix = "/admin/realms/%s" % REALM
        assert path.startswith(prefix), path
        p = path[len(prefix):].split("/")[1:]
        status, out = self._route(method, p, q, body)
        return _Resp(status, out)

    def _route(self, method, p, q, body):
        if p == ["users"] and method == "GET":
            name = q.get("username", "")
            assert q.get("exact") == "true"
            return 200, [{"id": i, "username": u["username"], "enabled": u["enabled"]}
                         for i, u in self.users.items() if u["username"] == name.lower()]
        if p[0] == "users":
            uid = p[1]
            if uid not in self.users:
                return 404, {"error": "User not found"}
            u = self.users[uid]
            rest = p[2:]
            if not rest and method == "GET":
                return 200, {"id": uid, "username": u["username"], "enabled": u["enabled"]}
            if not rest and method == "PUT":
                u.update({k: v for k, v in body.items() if k == "enabled"})
                return 204, None
            if not rest and method == "DELETE":
                del self.users[uid]
                return 204, None
            if rest == ["logout"] and method == "POST":
                self.sessions[uid] = 0
                return 204, None
            if rest == ["role-mappings"]:
                return 200, self._mappings(u["realm"], u["clients"])
            if rest == ["groups"]:
                return 200, [{"id": g, "name": self.groups[g]["name"], "path": self.groups[g]["path"]}
                             for g in u["groups"]]
        if p == ["groups"] and method == "GET":
            first, mx = int(q.get("first", 0)), int(q.get("max", 100))
            tops = [self._group_rep(k) for k, v in self.groups.items() if v["parent"] is None]
            return 200, tops[first:first + mx]
        if p[0] == "groups":
            gid = p[1]
            if gid not in self.groups:
                return 404, {"error": "Could not find group by id"}
            g = self.groups[gid]
            rest = p[2:]
            if not rest and method == "DELETE":
                del self.groups[gid]
                return 204, None
            if rest == ["members"]:
                return 200, [{"id": i, "username": u["username"]} for i, u in self.users.items() if gid in u["groups"]]
            if rest == ["role-mappings"]:
                return 200, self._mappings(g["realm"], g["clients"])
            if rest == ["role-mappings", "realm"]:
                names = [r["name"] for r in body]
                if method == "DELETE":
                    g["realm"] = [r for r in g["realm"] if r not in names]
                else:
                    g["realm"] += [r for r in names if r not in g["realm"]]
                return 204, None
            if rest[:2] == ["role-mappings", "clients"]:
                cname = next(c for c, cu in self.clients.items() if cu == rest[2])
                names = [r["name"] for r in body]
                cur = g["clients"].setdefault(cname, [])
                if method == "DELETE":
                    g["clients"][cname] = [r for r in cur if r not in names]
                else:
                    cur += [r for r in names if r not in cur]
                return 204, None
        if p[0] == "roles" and method == "GET":
            name = urllib.parse.unquote(p[1])
            return (200, {"id": "r-" + name, "name": name}) if name in self.realm_roles else (404, {"error": "x"})
        if p == ["clients"] and method == "GET":
            cid = q.get("clientId")
            return 200, [{"id": self.clients[cid], "clientId": cid}] if cid in self.clients else []
        if p[0] == "clients" and p[2] == "roles":
            cname = next(c for c, cu in self.clients.items() if cu == p[1])
            name = urllib.parse.unquote(p[3])
            ok = name in self.client_roles[cname]
            return (200, {"id": "cr-" + name, "name": name}) if ok else (404, {"error": "Could not find role"})
        raise AssertionError("unrouted %s %s" % (method, p))


# ---------------------------------------------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------------------------------------------
def b64(s):
    return base64.b64encode(s.encode()).decode()


def hub_secret(ns=HUB_NS, user="kcadmin", pw="kc-pw"):
    return {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": "app-cfg-oob-secret", "namespace": ns},
            "data": {"KC_BOOTSTRAP_ADMIN_USERNAME": b64(user), "KC_BOOTSTRAP_ADMIN_PASSWORD": b64(pw),
                     "KC_DB_PASSWORD": b64("db-secret")}}


def hub_route(ns=HUB_NS):
    return {"apiVersion": "route.openshift.io/v1", "kind": "Route", "metadata": {"name": "solis-hub", "namespace": ns},
            "spec": {"host": "solis-hub.apps.example"}}


def namespace(name):
    return {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": name}}


@pytest.fixture
def kc(monkeypatch):
    fake = FakeKeycloak()
    clients = {}

    def factory(ctx):
        clients.setdefault(id(ctx), fake.client(dry_run=ctx.dry_run, log=ctx.log))
        return clients[id(ctx)]
    monkeypatch.setattr(tla_concert, "CLIENT_FACTORY", factory)
    return fake


def ctx_for(kube=None, mode="local", dry_run=False, env=None):
    kube = kube if kube is not None else FakeKube([hub_secret(), hub_route()])
    return make_ctx(kube, adapters=[CONCERT()], mode=mode, dry_run=dry_run, env=env)


# ---------------------------------------------------------------------------------------------------------------
# where / sign-in / the pod's copy
# ---------------------------------------------------------------------------------------------------------------
def test_where_local_reads_hub_secret_and_route():
    ctx = ctx_for()
    info = tla_concert.where(ctx)
    assert info == {"namespace": HUB_NS, "url": "https://solis-hub.apps.example/sys/internal/kc",
                    "realm": REALM, "admin_realm": "master", "username": "kcadmin", "password": "kc-pw"}


def test_where_honours_settings():
    kube = FakeKube([hub_secret(ns="hub2")])
    ctx = ctx_for(kube, env={"PROJECT_CONCERT_HUB": "hub2", "TLA_CONCERT_REALM": "other-realm",
                             "TLA_CONCERT_KC_URL": "https://kc.example/kc", "TLA_CONCERT_KC_ADMIN_USERNAME": "me",
                             "TLA_CONCERT_KC_ADMIN_PASSWORD": "pw2"})
    info = tla_concert.where(ctx)
    assert info["namespace"] == "hub2" and info["realm"] == "other-realm"
    assert info["url"] == "https://kc.example/kc" and (info["username"], info["password"]) == ("me", "pw2")


def test_no_hub_means_not_applicable():
    ctx = ctx_for(FakeKube([]))
    assert CONCERT().applies(ctx) is False


def test_applies_locally_writes_pod_copy_with_only_keycloak_keys():
    kube = FakeKube([hub_secret(), hub_route(), namespace(TLA_NS)])
    ctx = ctx_for(kube)
    assert CONCERT().applies(ctx)
    copy = kube.secret_data(tla_concert.POD_SECRET, TLA_NS)
    assert copy == {"namespace": HUB_NS, "realm": REALM, "admin_realm": "master", "username": "kcadmin",
                    "password": "kc-pw",
                    "url": "https://ibm-solis-hub-gw-svc.ibm-platform-hub.svc.cluster.local:11443/sys/internal/kc"}
    assert "KC_DB_PASSWORD" not in json.dumps(kube.get("secret", tla_concert.POD_SECRET, TLA_NS))
    # unchanged -> no second write; a changed password -> replaced
    n = len([c for c in kube.calls if c[0] in ("create", "replace")])
    ctx2 = ctx_for(kube)
    CONCERT().applies(ctx2)
    assert len([c for c in kube.calls if c[0] in ("create", "replace")]) == n
    kube.patch("secret", "app-cfg-oob-secret", {"data": {"KC_BOOTSTRAP_ADMIN_PASSWORD": b64("new")}}, HUB_NS)
    CONCERT().applies(ctx_for(kube))
    assert kube.secret_data(tla_concert.POD_SECRET, TLA_NS)["password"] == "new"


def test_no_pod_copy_in_dry_run_or_without_namespace():
    kube = FakeKube([hub_secret(), hub_route(), namespace(TLA_NS)])
    CONCERT().applies(ctx_for(kube, dry_run=True))
    assert kube.get("secret", tla_concert.POD_SECRET, TLA_NS) is None
    kube2 = FakeKube([hub_secret(), hub_route()])
    CONCERT().applies(ctx_for(kube2))
    assert kube2.get("secret", tla_concert.POD_SECRET, TLA_NS) is None


def test_pod_uses_only_the_copy():
    kube = FakeKube([hub_secret(), namespace(TLA_NS)])
    pod = ctx_for(kube, mode="pod")
    assert CONCERT().applies(pod) is False  # no copy yet: the pod never reads app-cfg-oob-secret
    CONCERT().applies(ctx_for(kube))  # a local run writes it
    pod = ctx_for(kube, mode="pod")
    assert CONCERT().applies(pod)
    info = tla_concert.where(pod)
    assert info["url"].startswith("https://ibm-solis-hub-gw-svc.ibm-platform-hub.svc")
    assert (info["username"], info["password"]) == ("kcadmin", "kc-pw")


def test_client_signs_in_again_on_401_and_fails_fast():
    fake = FakeKeycloak()
    fake.add_user("a")
    c = fake.client()
    assert c.request("GET", "/users?username=a&exact=true")[0] == 200
    fake.tokens.clear()  # the 60 s master token expired
    assert c.request("GET", "/users?username=a&exact=true")[0] == 200
    assert len([r for r in fake.requests if "openid-connect" in r[1]]) == 2
    fake.down = True
    with pytest.raises(tla_concert.KcError):
        c.request("GET", "/users")
    fake.down = False
    with pytest.raises(tla_concert.KcError):  # not tried again in this run
        c.request("GET", "/users")


def test_bad_admin_password_is_an_adapter_error(monkeypatch):
    fake = FakeKeycloak()
    monkeypatch.setattr(tla_concert, "CLIENT_FACTORY", lambda ctx: tla_concert.KcClient(
        fake.BASE, "kcadmin", "wrong", realm=REALM, opener=fake, log=ctx.log))
    with pytest.raises(AdapterError, match="sign-in"):
        CONCERT().discover(ctx_for(), USER)


def test_password_never_logged(kc):
    ctx = ctx_for(dry_run=True)
    kc.add_user("concertguest1")
    CONCERT().deactivate(ctx, USER, {})
    assert "kc-pw" not in ctx.out.getvalue() and "kc-pw" not in repr(kc.client())


# ---------------------------------------------------------------------------------------------------------------
# users
# ---------------------------------------------------------------------------------------------------------------
def test_discover_user_reports_any_roles_and_groups(kc):
    gid = kc.add_group("auditors")
    kc.add_user("concertguest1", realm=["default-roles-concert-realm", "auditor"],
                clients={"concert-client": ["Viewer"], "other-app": ["editor"]}, groups=[gid])
    out = CONCERT().discover(ctx_for(), USER)
    assert out["enabled"] is True and out["realm"] == REALM
    assert out["roles"] == {"realm": ["auditor", "default-roles-concert-realm"],
                            "clients": {"concert-client": ["Viewer"], "other-app": ["editor"]}}
    assert out["groups"] == ["/auditors"]
    assert CONCERT().discover(ctx_for(), {"kind": "user", "name": "nobody"}) is None


def test_deactivate_disables_and_logs_out_keeping_roles(kc):
    uid = kc.add_user("concertguest1", clients={"concert-client": ["Admin"]})
    snap = CONCERT().deactivate(ctx_for(), USER, {})
    assert snap == {"present": True, "method": "disable", "user_id": uid, "was_enabled": True}
    u = kc.users[uid]
    assert u["enabled"] is False and u["clients"] == {"concert-client": ["Admin"]} and kc.sessions[uid] == 0
    assert kc.writes() == [("PUT", "/admin/realms/concert-realm/users/%s" % uid),
                           ("POST", "/admin/realms/concert-realm/users/%s/logout" % uid)]
    assert [b for m, p, b in kc.requests if m == "PUT"] == [{"enabled": False}]


def test_deactivate_missing_user_is_a_no_op(kc):
    assert CONCERT().deactivate(ctx_for(), USER, {}) == {"present": False}
    assert kc.writes() == []


def test_already_disabled_by_someone_else_stays_disabled(kc):
    uid = kc.add_user("concertguest1", enabled=False)
    snap = CONCERT().deactivate(ctx_for(), USER, {})
    assert snap["was_enabled"] is False and kc.writes() == []
    CONCERT().reactivate(ctx_for(), USER, snap, {})
    assert kc.users[uid]["enabled"] is False


def test_retry_after_interrupted_disable_still_reenables(kc):
    uid = kc.add_user("concertguest1", enabled=False)
    record = {"snapshot": {"concert": {"present": True, "method": "disable", "user_id": uid, "was_enabled": True,
                                       "disabling": True}}}
    snap = CONCERT().deactivate(ctx_for(), USER, record)
    assert snap["was_enabled"] is True
    CONCERT().reactivate(ctx_for(), USER, snap, record)
    assert kc.users[uid]["enabled"] is True


def test_reactivate_is_local_only(kc):
    kc.add_user("concertguest1")
    snap = CONCERT().deactivate(ctx_for(), USER, {})
    kube = FakeKube([hub_secret(), namespace(TLA_NS)])
    CONCERT().applies(ctx_for(kube))
    with pytest.raises(LocalOnly):
        CONCERT().reactivate(ctx_for(kube, mode="pod"), USER, snap, {})


def test_delete_user(kc):
    uid = kc.add_user("concertguest1")
    CONCERT().delete(ctx_for(), USER, {})
    assert uid not in kc.users
    CONCERT().delete(ctx_for(), USER, {})  # gone: done


@pytest.mark.parametrize("name,env", [("concertadmin", {}), ("boss", {"CONCERT_ADMIN_USERNAME": "boss"}),
                                      ("ops", {"TLA_CONCERT_PROTECTED": "x, ops"})])
def test_protected_admins_refused(kc, name, env):
    kc.add_user(name)
    ctx = ctx_for(env=env)
    with pytest.raises(AdapterError, match="protected"):
        CONCERT().deactivate(ctx, {"kind": "user", "name": name}, {})
    with pytest.raises(AdapterError, match="protected"):
        CONCERT().delete(ctx, {"kind": "user", "name": name}, {})
    assert kc.writes() == []


def test_dry_run_sends_nothing(kc):
    uid = kc.add_user("concertguest1")
    CONCERT().deactivate(ctx_for(dry_run=True), USER, {})
    assert kc.users[uid]["enabled"] is True and kc.writes() == []


def test_logout_failure_keeps_partial_snapshot(kc, monkeypatch):
    uid = kc.add_user("concertguest1")
    orig = kc._route

    def broken(method, p, q, body):
        if p[-1:] == ["logout"]:
            return 500, {"error": "boom"}
        return orig(method, p, q, body)
    monkeypatch.setattr(kc, "_route", broken)
    with pytest.raises(AdapterError) as ei:
        CONCERT().deactivate(ctx_for(), USER, {})
    assert ei.value.partial_snapshot["was_enabled"] is True and kc.users[uid]["enabled"] is False


# ---------------------------------------------------------------------------------------------------------------
# groups
# ---------------------------------------------------------------------------------------------------------------
def test_group_deactivate_reactivate_roundtrip(kc):
    parent = kc.add_group("teams")
    gid = kc.add_group("concert-guests", parent=parent, realm=["auditor"],
                       clients={"concert-client": ["Admin", "Viewer"], "other-app": ["editor"]})
    kc.add_user("m1", groups=[gid])
    grp = {"kind": "group", "name": "concert-guests"}
    found = CONCERT().discover(ctx_for(), grp)
    assert found["path"] == "/teams/concert-guests" and found["members"] == ["m1"]
    snap = CONCERT().deactivate(ctx_for(), grp, {})
    assert snap["roles"] == {"realm": ["auditor"],
                             "clients": {"concert-client": ["Admin", "Viewer"], "other-app": ["editor"]}}
    assert kc.groups[gid]["realm"] == [] and kc.groups[gid]["clients"] == {"concert-client": [], "other-app": []}
    CONCERT().reactivate(ctx_for(), grp, snap, {})
    assert kc.groups[gid]["realm"] == ["auditor"]
    assert sorted(kc.groups[gid]["clients"]["concert-client"]) == ["Admin", "Viewer"]


def test_group_role_gone_is_reported(kc):
    gid = kc.add_group("g1", clients={"concert-client": ["Admin"]})
    snap = CONCERT().deactivate(ctx_for(), {"kind": "group", "name": "g1"}, {})
    kc.client_roles["concert-client"].discard("Admin")
    with pytest.raises(AdapterError, match="concert-client/Admin"):
        CONCERT().reactivate(ctx_for(), {"kind": "group", "name": "g1"}, snap, {})
    assert kc.groups[gid]["clients"]["concert-client"] == []


def test_two_groups_with_the_name_is_an_error(kc):
    a = kc.add_group("a")
    kc.add_group("dup", parent=a)
    kc.add_group("dup")
    with pytest.raises(AdapterError, match="2 Keycloak groups"):
        CONCERT().discover(ctx_for(), {"kind": "group", "name": "dup"})


def test_unknown_group_is_a_no_op_and_delete(kc):
    grp = {"kind": "group", "name": "ocp-only"}
    assert CONCERT().discover(ctx_for(), grp) is None
    assert CONCERT().deactivate(ctx_for(), grp, {}) == {"present": False}
    gid = kc.add_group("ocp-only")
    CONCERT().delete(ctx_for(), grp, {})
    assert gid not in kc.groups


# ---------------------------------------------------------------------------------------------------------------
# through the engine
# ---------------------------------------------------------------------------------------------------------------
def test_engine_set_sweep_in_pod_then_reactivate_locally(kc, capsys):
    uid = kc.add_user("concertguest1", clients={"concert-client": ["Admin"]})
    kube = FakeKube([hub_secret(), hub_route(), namespace(TLA_NS)])
    rc, out, err = cli(["set", "user", "concertguest1", "--expires-on", "2026-12-21T14:00:00+01:00"], kube,
                       adapters=[CONCERT()], capsys=capsys)
    assert rc == 0, out + err
    rec = E.tla_store.get_record(make_ctx(kube), "user", "concertguest1")
    assert rec["expires_at"] == "2026-12-21T13:00:00Z"
    assert rec["access"]["concert"]["roles"]["clients"] == {"concert-client": ["Admin"]}
    assert kube.get("secret", tla_concert.POD_SECRET, TLA_NS) is not None  # written by the local set
    # before the end: nothing
    assert cli(["sweep", "--mode", "pod"], kube, adapters=[CONCERT()], now="2026-12-21T12:59:00Z")[0] == 0
    assert kc.users[uid]["enabled"] is True
    # after it: the pod disables it
    rc, out, err = cli(["sweep", "--mode", "pod"], kube, adapters=[CONCERT()], now="2026-12-21T13:05:00Z",
                       capsys=capsys)
    assert rc == 0, out + err
    assert kc.users[uid]["enabled"] is False and kc.sessions[uid] == 0
    rec = E.tla_store.get_record(make_ctx(kube), "user", "concertguest1")
    assert rec["state"] == "deactivated" and rec["snapshot"]["concert"]["was_enabled"] is True
    rc, out, err = cli(["reactivate", "concertguest1", "--kind", "user", "--expires-in", "7d"], kube, adapters=[CONCERT()],
                       now="2026-12-22T09:00:00Z", capsys=capsys)
    assert rc == 0, out + err
    assert kc.users[uid]["enabled"] is True and kc.users[uid]["clients"] == {"concert-client": ["Admin"]}


def test_engine_refuses_concert_admin_name(kc, capsys):
    kc.add_user("boss")
    kube = FakeKube([hub_secret(), hub_route(), namespace(TLA_NS)])
    rc, out, err = cli(["set", "user", "boss", "--expires-in", "1d"], kube, adapters=[CONCERT()],
                       env={"CONCERT_ADMIN_USERNAME": "boss"}, capsys=capsys)
    assert rc != 0 and "protected" in (out + err)


def test_module_loads_in_registry():
    names = [a.name for a in E.tla_adapters.load_adapters(E.tla_adapters.ADAPTER_MODULES)]
    assert names.index("concert") > names.index("softwarehub")
    assert "tla_concert" not in E.tla_adapters.REGISTRY_ERRORS
