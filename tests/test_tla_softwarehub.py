"""Tests for the Software Hub adapter (tla_softwarehub.py) and the derived reporters (tla_derived.py).

Software Hub is faked: FakeSwh (urllib opener, no network) with extra usermgmt routes added here, and one test runs
a real local http.server so the urllib path, URL-encoding and exact JSON bodies are checked on the wire.
"""
import json
import sys
import urllib.parse
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tests"))

from fakes.tla import FakeKube, FakeSwh, cli, engine, make_ctx, swh_http_server  # noqa: E402
from fakes.tla import RecordingAdapter as E_RecordingAdapter  # noqa: E402

E = engine()
import tla_derived  # noqa: E402
import tla_softwarehub  # noqa: E402

AdapterError = E.tla_adapters.AdapterError
SWH = tla_softwarehub.SoftwareHubAdapter
ZEN = {"apiVersion": "zen.cpd.ibm.com/v1", "kind": "ZenService",
       "metadata": {"name": "lite-cr", "namespace": "cpd-operands"}}
MARK = "Guest role from template cp4d-editor (create_guest_admin_users.sh)"
USER = {"kind": "user", "name": "alice@ibm.com"}


# ---------------------------------------------------------------------------------------------------------------
# fake usermgmt: FakeSwh plus groups, roles and the users list
# ---------------------------------------------------------------------------------------------------------------
class World:
    def __init__(self, users=None, groups=None, roles=None, admin=("cpadmin", "pw")):
        self.fake = FakeSwh(users=users or {}, admin=admin)
        self.groups = [dict(g) for g in (groups or [])]
        self.roles = dict(roles or {})          # id -> description
        r = self.fake.routes
        r[("GET", "/usermgmt/v4/groups")] = self._list_groups
        r[("PATCH", "/usermgmt/v2/groups/")] = self._patch_group
        r[("DELETE", "/usermgmt/v2/groups/")] = self._delete_group
        r[("GET", "/usermgmt/v1/roles")] = lambda f, m, p, q, b: (200, {"rows": [
            {"id": k, "doc": {"role_name": k, "description": v, "permissions": []}} for k, v in self.roles.items()]})
        r[("DELETE", "/usermgmt/v1/role/")] = self._delete_role
        r[("GET", "/usermgmt/v2/usermgmt/users")] = self._list_users

    def _group(self, path):
        gid = int(path.rsplit("/", 1)[1])
        return next((g for g in self.groups if g["group_id"] == gid), None)

    def _list_groups(self, f, m, p, q, b):
        off, lim = int(q.get("offset", 0)), int(q.get("limit", 100))
        assert lim <= 100
        return 200, {"results": self.groups[off:off + lim], "total_count": len(self.groups)}

    def _patch_group(self, f, m, p, q, b):
        g = self._group(p)
        if g is None:
            return 404, {"message": "no group"}
        ids = [r["role_id"] for r in g["roles"]]
        ids = [i for i in ids if i not in b.get("remove_role_identifiers", [])]
        ids += [i for i in b.get("add_role_identifiers", []) if i not in ids]
        g["roles"] = [{"role_id": i} for i in ids]
        return 200, {}

    def _delete_group(self, f, m, p, q, b):
        g = self._group(p)
        if g is None:
            return 404, {}
        self.groups.remove(g)
        return 200, {}

    def _delete_role(self, f, m, p, q, b):
        return (200, {}) if self.roles.pop(urllib.parse.unquote(p.rsplit("/", 1)[1]), None) is not None else (404, {})

    def _list_users(self, f, m, p, q, b):
        off, lim = int(q.get("offset", 0)), int(q.get("limit", 100))
        rows = [dict(v, username=k) for k, v in sorted(self.fake.users.items())]
        return 200, rows[off:off + lim]

    def mutations(self):
        return [(m, p, b) for m, p, b in self.fake.requests if m not in ("GET", "POST")]


def ctx_for(world, kube=None, dry_run=False, mode="local", env=None):
    kube = kube if kube is not None else FakeKube(objects=[ZEN])
    ctx = make_ctx(kube, adapters=[SWH()], dry_run=dry_run, mode=mode, env=env)
    ctx.swh = world.fake.client(dry_run=dry_run, log=ctx.log)
    return ctx


def alice(status="enabled", roles=("zen_user_role",)):
    return {"alice@ibm.com": {"uid": 1000331012, "user_roles": list(roles), "current_account_status": status,
                              "groups": [{"group_id": 10001, "name": "guest-cp4d-editors"}]}}


def group(gid, name, *roles):
    return {"group_id": gid, "name": name, "roles": [{"role_id": r} for r in roles]}


# ---------------------------------------------------------------------------------------------------------------
# applies / discover
# ---------------------------------------------------------------------------------------------------------------
def test_applies_needs_a_zenservice_and_sets_the_namespace(monkeypatch):
    w = World()
    assert SWH().applies(ctx_for(w, kube=FakeKube())) is False                      # no ZenService
    ctx = ctx_for(w)
    assert SWH().applies(ctx) is True and ctx.env["TLA_SWH_NAMESPACE"] == "cpd-operands"
    # no client: still applies (a sweep must not skip it); the actions fail with a clear error instead
    ctx = make_ctx(FakeKube(objects=[ZEN]), adapters=[SWH()], swh=None)
    assert SWH().applies(ctx) is True
    with pytest.raises(AdapterError, match="no Software Hub admin sign-in for the instance in cpd-operands"):
        SWH().deactivate(ctx, USER, {})
    # lazy client lookup sees the namespace found from the ZenService
    seen = []
    monkeypatch.setattr(E.tla_swh, "CLIENT_FACTORY", lambda c, ns: seen.append(c.env.get("TLA_SWH_NAMESPACE")) or w.fake.client())
    lazy = E.tla_adapters.Context(FakeKube(objects=[ZEN]), env={}, now=E.tla_time.parse_iso("2026-12-01T00:00:00Z"))
    assert SWH().applies(lazy) is True and SWH()._client(lazy) is not None and seen == ["cpd-operands"]


def test_discover_user_group_and_not_a_user():
    w = World(users=alice(), groups=[group(10001, "guest-cp4d-editors", "guest_role")])
    ctx = ctx_for(w)
    SWH().applies(ctx)
    assert SWH().discover(ctx, USER) == {
        "instance_ns": "cpd-operands", "uid": "1000331012", "roles": ["zen_user_role"],
        "groups": ["guest-cp4d-editors"], "account_status": "enabled"}
    assert ("GET", "/usermgmt/v1/user/alice%40ibm.com", None) in w.fake.requests
    assert SWH().discover(ctx, {"kind": "user", "name": "bob"}) is None             # 404 = not a SWH user
    assert SWH().discover(ctx, {"kind": "group", "name": "guest-cp4d-editors"}) == {
        "instance_ns": "cpd-operands", "group_id": 10001, "roles": ["guest_role"]}
    assert SWH().discover(ctx, {"kind": "group", "name": "nope"}) is None


# ---------------------------------------------------------------------------------------------------------------
# users
# ---------------------------------------------------------------------------------------------------------------
def test_disable_and_enable_send_exact_bodies_over_http():
    users = alice()
    seen = []

    def handler(method, path, body, headers):
        seen.append((method, path, body))
        if path == "/icp4d-api/v1/authorize":
            return 200, {"token": "t1"}
        u = urllib.parse.unquote(path.split("?")[0].rsplit("/", 1)[1])
        if method == "GET":
            return 200, dict(users[u], username=u)
        users[u]["current_account_status"] = body["current_account_status"]
        return 200, {"message": "updated"}

    with swh_http_server(handler) as url:
        ctx = make_ctx(FakeKube(objects=[ZEN]), adapters=[SWH()])
        ctx.swh = E.tla_swh.SwhClient(url, "cpadmin", "pw", log=ctx.log)
        snap = SWH().deactivate(ctx, USER, {"access": {}})
        assert snap == {"present": True, "method": "disable", "uid": "1000331012", "previous_status": "enabled"}
        SWH().reactivate(ctx, USER, snap, {})
    puts = [(p, b) for m, p, b in seen if m == "PUT"]
    assert puts == [
        ("/usermgmt/v1/user/alice%40ibm.com?add_roles=true",
         {"username": "alice@ibm.com", "user_roles": [], "current_account_status": "disabled"}),
        ("/usermgmt/v1/user/alice%40ibm.com?add_roles=true",
         {"username": "alice@ibm.com", "user_roles": [], "current_account_status": "enabled"})]
    assert users["alice@ibm.com"]["current_account_status"] == "enabled"
    assert "pw" not in json.dumps(seen[1:])                                          # only sign-in carries it


def test_admin_and_signed_in_user_are_refused_before_any_call():
    w = World(users={"admin": {"uid": 1}, "cpadmin": {"uid": 2}})
    ctx = ctx_for(w)
    for name in ("admin", "cpadmin"):
        with pytest.raises(AdapterError):
            SWH().deactivate(ctx, {"kind": "user", "name": name}, {})
        with pytest.raises(AdapterError):
            SWH().delete(ctx, {"kind": "user", "name": name}, {})
    assert w.mutations() == []


def test_disable_refused_falls_back_to_stripping_roles():
    w = World(users=alice(roles=["zen_user_role", "guest_role"]))

    def put(fake, m, p, q, b):
        if "current_account_status" in b:
            return 400, {"message": "unsupported field current_account_status"}
        u = fake.users[urllib.parse.unquote(p.rsplit("/", 1)[1])]
        u["user_roles"] = sorted(set(u["user_roles"]) | set(b["user_roles"])) if q.get("add_roles") else b["user_roles"]
        return 200, {}
    w.fake.routes[("PUT", "/usermgmt/v1/user/")] = put
    ctx = ctx_for(w)
    snap = SWH().deactivate(ctx, USER, {})
    assert snap["method"] == "roles" and snap["roles"] == ["zen_user_role", "guest_role"]
    assert w.fake.users["alice@ibm.com"]["user_roles"] == []
    assert any(lvl == "WARN" and "removed its own roles" in m for lvl, m in ctx.logs)
    SWH().reactivate(ctx, USER, snap, {})
    assert w.mutations()[-1] == ("PUT", "/usermgmt/v1/user/alice%40ibm.com?add_roles=true",
                                 {"username": "alice@ibm.com", "user_roles": ["zen_user_role", "guest_role"]})
    assert w.fake.users["alice@ibm.com"]["user_roles"] == ["guest_role", "zen_user_role"]
    # a refusal for the user itself (self / admin) is an error, not a fallback
    w.fake.routes[("PUT", "/usermgmt/v1/user/")] = lambda *a: (400, {
        "message": "User cannot update its own current_account_status"})
    n = len(w.mutations())
    with pytest.raises(AdapterError):
        SWH().deactivate(ctx, USER, {})
    assert len(w.mutations()) == n + 1


def test_already_disabled_user_keeps_what_it_was_before():
    w = World(users=alice(status="disabled"))
    ctx = ctx_for(w)
    marker = {"present": True, "method": "disable", "uid": "1000331012", "previous_status": "enabled",
              "disabling": True}
    retry = SWH().deactivate(ctx, USER, {"snapshot": {"softwarehub": marker}})
    assert retry["previous_status"] == "enabled" and "disabling" not in retry      # our own interrupted run
    # the access block from `set`/`refresh` can be old: it never decides who disabled the account
    other = SWH().deactivate(ctx, USER, {"access": {"softwarehub": {"account_status": "enabled"}}})
    assert other["previous_status"] == "disabled" and w.mutations() == []
    recreated = dict(marker, uid="999")                                            # a marker for an older account
    assert SWH().deactivate(ctx, USER, {"snapshot": {"softwarehub": recreated}})["previous_status"] == "disabled"
    SWH().reactivate(ctx, USER, other, {})                          # someone else disabled it: left alone
    assert w.mutations() == [] and w.fake.users["alice@ibm.com"]["current_account_status"] == "disabled"


def test_not_a_user_is_a_no_op_and_delete_tolerates_404():
    w = World(users=alice())
    ctx = ctx_for(w)
    bob = {"kind": "user", "name": "bob"}
    assert SWH().deactivate(ctx, bob, {}) == {"present": False}
    SWH().reactivate(ctx, bob, {"present": False}, {})
    SWH().delete(ctx, bob, {})
    SWH().delete(ctx, USER, {})
    assert "alice@ibm.com" not in w.fake.users
    assert ("DELETE", "/icp4d-api/v1/users/alice%40ibm.com", None) in w.fake.requests
    with pytest.raises(E.tla_adapters.LocalOnly):
        SWH().reactivate(ctx_for(w, mode="pod"), USER, {"present": True}, {})


# ---------------------------------------------------------------------------------------------------------------
# groups
# ---------------------------------------------------------------------------------------------------------------
def test_group_roles_strip_and_restore_across_pages():
    filler = [group(20000 + i, "other-%03d" % i) for i in range(150)]
    w = World(groups=filler + [group(10001, "guest-cp4d-editors", "guest_role", "zen_user_role")])
    ctx = ctx_for(w)
    g = {"kind": "group", "name": "guest-cp4d-editors"}
    snap = SWH().deactivate(ctx, g, {})
    assert snap == {"present": True, "group_id": 10001, "roles": ["guest_role", "zen_user_role"]}
    assert any("offset=100&limit=100" in p for _, p, _ in w.fake.requests)
    assert w.mutations() == [("PATCH", "/usermgmt/v2/groups/10001",
                              {"remove_role_identifiers": ["guest_role", "zen_user_role"]})]
    # retry after the roles are already gone: the "removing" marker an earlier run saved fills the snapshot
    rec = {"snapshot": {"softwarehub": dict(snap, removing=True)}}
    assert SWH().deactivate(ctx, g, rec)["roles"] == ["guest_role", "zen_user_role"]
    SWH().reactivate(ctx, g, snap, {})
    assert w.mutations()[-1] == ("PATCH", "/usermgmt/v2/groups/10001",
                                 {"add_role_identifiers": ["guest_role", "zen_user_role"]})
    assert [r["role_id"] for r in w.groups[-1]["roles"]] == ["guest_role", "zen_user_role"]


@pytest.mark.parametrize("users,other_groups,expect_role_deleted", [
    ({}, [], True),
    ({}, [group(10002, "guest-two", "guest_role")], False),                  # another group still uses it
    ({"carol": {"uid": 7, "user_roles": ["guest_role"]}}, [], False),         # a user still has it
])
def test_group_delete_removes_template_role_only_when_unused(users, other_groups, expect_role_deleted):
    w = World(users=users, groups=[group(10001, "guest-cp4d-editors", "guest_role", "zen_user_role")] + other_groups,
              roles={"guest_role": MARK, "zen_user_role": "User"})
    ctx = ctx_for(w)
    SWH().delete(ctx, {"kind": "group", "name": "guest-cp4d-editors"}, {})
    assert all(g["group_id"] != 10001 for g in w.groups)
    assert ("guest_role" not in w.roles) is expect_role_deleted
    assert "zen_user_role" in w.roles                                          # not made by this repo: never deleted


def test_group_delete_after_deactivate_uses_the_snapshot_roles():
    w = World(groups=[group(10001, "guest-cp4d-editors")], roles={"guest_role": MARK})
    rec = {"snapshot": {"softwarehub": {"present": True, "group_id": 10001, "roles": ["guest_role"]}}}
    SWH().delete(ctx_for(w), {"kind": "group", "name": "guest-cp4d-editors"}, rec)
    assert w.groups == [] and w.roles == {}
    SWH().delete(ctx_for(w), {"kind": "group", "name": "guest-cp4d-editors"}, rec)   # idempotent


def test_dry_run_sends_no_mutating_request():
    w = World(users=alice(), groups=[group(10001, "guest-cp4d-editors", "guest_role")], roles={"guest_role": MARK})
    ctx = ctx_for(w, dry_run=True)
    SWH().deactivate(ctx, USER, {})
    SWH().delete(ctx, USER, {})
    g = {"kind": "group", "name": "guest-cp4d-editors"}
    SWH().deactivate(ctx, g, {})
    SWH().delete(ctx, g, {})
    assert w.mutations() == []
    assert w.fake.users["alice@ibm.com"]["current_account_status"] == "enabled" and w.roles
    assert sum("[DRY-RUN] would send" in m for _, m in ctx.logs) >= 4


def test_sweep_keeps_softwarehub_pending_while_it_is_down(capsys):
    w = World(users={"guest1": {"uid": 5, "user_roles": [], "current_account_status": "enabled"}})
    kube = FakeKube(objects=[ZEN])
    client = w.fake.client()
    assert cli(["set", "user", "guest1", "--expires-in", "1h"], kube, adapters=[SWH()], swh=client)[0] == 0
    w.fake.down = True
    rc, out, _ = cli(["sweep"], kube, adapters=[SWH()], swh=client, now="2026-12-01T14:00:00Z", capsys=capsys)
    rec = E.tla_store.get_record(make_ctx(kube), "user", "guest1")
    assert rc == 3 and rec["pending"] == ["softwarehub"]
    w.fake.down = False
    assert cli(["sweep"], kube, adapters=[SWH()], swh=client, now="2026-12-01T14:15:00Z")[0] == 0
    rec = E.tla_store.get_record(make_ctx(kube), "user", "guest1")
    assert rec["state"] == "deactivated" and rec["snapshot"]["softwarehub"]["previous_status"] == "enabled"
    assert w.fake.users["guest1"]["current_account_status"] == "disabled"


def test_reactivate_follows_who_disabled_the_account():
    # Regression: previous_status came from the record's access block (written at `set`), not from a marker.
    w = World(users={"bob": {"uid": 5, "user_roles": [], "current_account_status": "enabled"}})
    kube = FakeKube(objects=[ZEN])
    client = w.fake.client()
    # (a) bob was enabled at `set`; an admin disables him in the UI before expiry: reactivate must leave him off
    assert cli(["set", "user", "bob", "--expires-in", "1h"], kube, adapters=[SWH()], swh=client)[0] == 0
    w.fake.users["bob"]["current_account_status"] = "disabled"
    assert cli(["sweep"], kube, adapters=[SWH()], swh=client, now="2026-12-01T14:00:00Z")[0] == 0
    rec = E.tla_store.get_record(make_ctx(kube), "user", "bob")
    assert rec["state"] == "deactivated" and rec["snapshot"]["softwarehub"]["previous_status"] == "disabled"
    assert cli(["reactivate", "bob", "--expires-in", "1d"], kube, adapters=[SWH()], swh=client,
               now="2026-12-01T15:00:00Z")[0] == 0
    assert w.fake.users["bob"]["current_account_status"] == "disabled"
    # (b) carol's Software Hub account appears after `set`; the run dies after the disable PUT went through
    assert cli(["set", "user", "carol", "--expires-in", "1h"], kube, adapters=[SWH()], swh=client)[0] == 0
    w.fake.users["carol"] = {"uid": 6, "user_roles": [], "current_account_status": "enabled"}

    def put_then_die(fake, m, p, q, b):
        fake.users["carol"]["current_account_status"] = b["current_account_status"]
        return 500, {"message": "connection reset"}
    w.fake.routes[("PUT", "/usermgmt/v1/user/carol")] = put_then_die
    assert cli(["sweep"], kube, adapters=[SWH()], swh=client, now="2026-12-01T14:00:00Z")[0] == 3
    rec = E.tla_store.get_record(make_ctx(kube), "user", "carol")
    assert rec["access"]["softwarehub"] is None and rec["snapshot"]["softwarehub"]["disabling"] is True
    del w.fake.routes[("PUT", "/usermgmt/v1/user/carol")]
    assert cli(["sweep"], kube, adapters=[SWH()], swh=client, now="2026-12-01T14:15:00Z")[0] == 0
    rec = E.tla_store.get_record(make_ctx(kube), "user", "carol")
    assert rec["state"] == "deactivated" and rec["snapshot"]["softwarehub"]["previous_status"] == "enabled"
    assert "disabling" not in rec["snapshot"]["softwarehub"]
    assert cli(["reactivate", "carol", "--expires-in", "1d"], kube, adapters=[SWH()], swh=client,
               now="2026-12-01T15:00:00Z")[0] == 0
    assert w.fake.users["carol"]["current_account_status"] == "enabled"


def test_dry_run_saves_no_marker():
    w = World(users=alice())
    rec = {}
    SWH().deactivate(ctx_for(w, dry_run=True), USER, rec)
    assert rec == {} and w.mutations() == []


# ---------------------------------------------------------------------------------------------------------------
# derived reporters
# ---------------------------------------------------------------------------------------------------------------
def _cr(api, kind, ns):
    return {"apiVersion": api, "kind": kind, "metadata": {"name": kind.lower(), "namespace": ns}}


def test_derived_reporters_follow_openshift_rbac():
    kube = FakeKube(objects=[_cr("charts.kubecost.com/v1alpha1", "Kubecost", "kubecost"),
                             _cr("platform.confluent.io/v1beta1", "ControlCenter", "confluent")])
    allowed = {("kubecost", "u1", None), ("confluent", "tla-access-check", "g1")}
    kc, c3, flink = tla_derived.ADAPTERS
    ctx = make_ctx(kube, adapters=tla_derived.ADAPTERS)
    kube.can_i_hook = lambda verb, res, ns, user, groups, sub: verb == "get" and res == "services" and (
        (ns, user, None) in allowed or any((ns, user, g) in allowed for g in groups or []))
    assert [a.derived_from for a in tla_derived.ADAPTERS] == ["openshift"] * 3
    assert (kc.applies(ctx), c3.applies(ctx), flink.applies(ctx)) == (True, True, False)   # no Flink CRs
    assert kc.discover(ctx, {"kind": "user", "name": "u1"})["namespaces"] == ["kubecost"]
    assert kc.discover(ctx, {"kind": "user", "name": "u2"}) is None
    assert c3.discover(ctx, {"kind": "group", "name": "g1"})["namespaces"] == ["confluent"]
    pod = make_ctx(kube, adapters=tla_derived.ADAPTERS, mode="pod")
    assert kc.discover(pod, {"kind": "user", "name": "u1"}) == {"derived_from": "openshift",
                                                                "detail": "not checked in pod"}
    assert kc.deactivate(ctx, {"kind": "user", "name": "u1"}, {}) == {} and kube.writes() == []


def test_registry_loads_these_adapters_without_errors():
    names = [a.name for a in E.tla_adapters.load_adapters(("tla_softwarehub", "tla_derived"))]
    assert names == ["softwarehub", "kubecost", "confluent_c3", "flink"]
    assert not {"tla_softwarehub", "tla_derived"} & set(E.tla_adapters.REGISTRY_ERRORS)


# ---------------------------------------------------------------------------------------------------------------
# regression tests for the round-3 review findings
# ---------------------------------------------------------------------------------------------------------------
GRP = {"kind": "group", "name": "guest-cp4d-editors"}
IN_GROUP = [{"group_id": 10001, "name": "guest-cp4d-editors"}]


def roles_put(fake, m, p, q, b):
    """PUT /usermgmt/v1/user/<u> that also handles user_roles (replace, or union with add_roles=true)."""
    u = urllib.parse.unquote(p.rsplit("/", 1)[1])
    if u not in fake.users:
        return 404, {"message": "user not found"}
    if "current_account_status" in b:
        fake.users[u]["current_account_status"] = b["current_account_status"]
    have = list(fake.users[u].get("user_roles") or [])
    if q.get("add_roles"):
        fake.users[u]["user_roles"] = have + [r for r in b.get("user_roles") or [] if r not in have]
    else:
        fake.users[u]["user_roles"] = list(b.get("user_roles") or [])
    return 200, {}


def guests(**extra):
    users = {
        "guestuser_1": {"uid": 11, "user_roles": ["guest_role"], "groups": IN_GROUP,
                        "current_account_status": "enabled"},
        # disabled: the users list and its own groups may leave it out; the OpenShift side still names it
        "guestuser_2": {"uid": 12, "user_roles": ["guest_role", "zen_user_role"], "groups": [],
                        "current_account_status": "disabled"},
        "carol": {"uid": 13, "user_roles": ["guest_role"], "groups": [], "current_account_status": "enabled"},
        "dave": {"uid": 14, "user_roles": ["zen_user_role"], "groups": IN_GROUP, "current_account_status": "enabled"},
    }
    users.update(extra)
    return users


def world_with_guests(list_disabled=True, **extra):
    w = World(users=guests(**extra), groups=[group(10001, "guest-cp4d-editors", "guest_role")],
              roles={"guest_role": MARK, "zen_user_role": "User"})
    w.fake.routes[("PUT", "/usermgmt/v1/user/")] = roles_put
    if not list_disabled:
        def listed(f, m, p, q, b):
            rows = [dict(v, username=k) for k, v in sorted(w.fake.users.items())
                    if v.get("current_account_status") != "disabled"]
            return 200, rows[int(q.get("offset", 0)):int(q.get("offset", 0)) + int(q.get("limit", 100))]
        w.fake.routes[("GET", "/usermgmt/v2/usermgmt/users")] = listed
    return w


def test_group_deactivate_never_gives_back_roles_an_admin_removed():
    # Regression: with no roles on the group, the snapshot came from the record's access block (from `set`), so
    # reactivate re-granted a role an admin had taken away before the end date.
    w = World(groups=[group(10001, "guest-cp4d-editors")], roles={"guest_role": MARK})
    ctx = ctx_for(w)
    rec = {"access": {"softwarehub": {"group_id": 10001, "roles": ["guest_role"]}}}
    snap = SWH().deactivate(ctx, GRP, rec)
    assert snap["roles"] == [] and "member_roles" not in snap
    SWH().reactivate(ctx, GRP, snap, {})
    assert w.mutations() == [] and w.groups[0]["roles"] == []
    # a marker for another group id (the group was deleted and made again) does not count either
    old = {"snapshot": {"softwarehub": {"present": True, "group_id": 999, "roles": ["guest_role"], "removing": True}}}
    assert SWH().deactivate(ctx, GRP, old)["roles"] == []


def test_group_deactivate_takes_members_direct_template_role_and_reactivate_gives_it_back():
    # Regression: create_guest_admin_users.sh gives each guest the template role directly too; only the group's
    # copy was removed, so guests kept their Software Hub permissions.
    w = world_with_guests()
    ctx = ctx_for(w)
    rec = {"access": {"openshift": {"members": ["guestuser_2"]}}}
    snap = SWH().deactivate(ctx, GRP, rec)
    assert snap["member_roles"] == {"guestuser_1": ["guest_role"], "guestuser_2": ["guest_role"]}
    u = w.fake.users
    assert u["guestuser_1"]["user_roles"] == [] and u["guestuser_2"]["user_roles"] == ["zen_user_role"]
    assert u["carol"]["user_roles"] == ["guest_role"]                   # holds it, but is not in the group
    assert u["dave"]["user_roles"] == ["zen_user_role"]                 # not a template role: never touched
    assert w.groups[0]["roles"] == []
    # retry after everything was taken: the marker keeps the members' roles in the snapshot
    again = SWH().deactivate(ctx, GRP, {"snapshot": {"softwarehub": dict(snap, removing=True)}})
    assert again["member_roles"] == snap["member_roles"] and again["roles"] == ["guest_role"]
    SWH().reactivate(ctx, GRP, snap, {})
    assert [r["role_id"] for r in w.groups[0]["roles"]] == ["guest_role"]
    assert u["guestuser_1"]["user_roles"] == ["guest_role"]
    assert sorted(u["guestuser_2"]["user_roles"]) == ["guest_role", "zen_user_role"]
    assert u["guestuser_2"]["current_account_status"] == "disabled"     # its own deactivation is left alone


def test_group_deactivate_member_failure_keeps_a_partial_snapshot():
    w = world_with_guests()

    def fail_one(fake, m, p, q, b):
        return (500, {"message": "boom"}) if p.endswith("/guestuser_1") else roles_put(fake, m, p, q, b)
    w.fake.routes[("PUT", "/usermgmt/v1/user/")] = fail_one
    with pytest.raises(AdapterError) as err:
        SWH().deactivate(ctx_for(w), GRP, {})
    assert err.value.partial_snapshot["member_roles"] == {"guestuser_1": ["guest_role"]}
    assert w.groups[0]["roles"] == []


@pytest.mark.parametrize("list_disabled", [True, False])
def test_group_delete_strips_members_then_deletes_the_role(list_disabled):
    # Regression: the members' direct copies survived a group delete, and the role was then kept "still used by
    # user guestuser_1" (when the users list shows disabled users) and leaked after the cascade deleted them.
    w = world_with_guests(list_disabled=list_disabled, carol={"uid": 13, "user_roles": [], "groups": []})
    ctx = ctx_for(w)
    rec = {"cascade": {"members": ["guestuser_1", "guestuser_2"]}}
    SWH().delete(ctx, GRP, rec)
    assert w.groups == [] and "guest_role" not in w.roles and "zen_user_role" in w.roles
    assert w.fake.users["guestuser_1"]["user_roles"] == []
    assert w.fake.users["guestuser_2"]["user_roles"] == ["zen_user_role"]


def test_group_delete_keeps_the_role_a_disabled_non_member_still_has():
    # The users list leaves disabled users out: a user a deactivation holds is read one by one, so the role is not
    # deleted under them (they would come back with a dangling role id).
    w = world_with_guests(list_disabled=False, carol={"uid": 13, "user_roles": [], "groups": []},
                          erin={"uid": 15, "user_roles": ["guest_role"], "groups": [],
                                "current_account_status": "disabled"})
    kube = FakeKube(objects=[ZEN])
    ctx = ctx_for(w, kube=kube)
    held = E.tla_store.new_record("user", "erin", ctx.now, "test")
    held["state"] = "deactivated"
    held["snapshot"] = {"openshift": {"groups": ["other-group"]}}
    E.tla_store.create_record(ctx, held)
    SWH().delete(ctx, GRP, {})
    assert w.groups == [] and "guest_role" in w.roles
    assert w.fake.users["erin"]["user_roles"] == ["guest_role"]
    assert any("kept (still used by user erin (disabled))" in m for _, m in ctx.logs)


def test_cascade_delete_sweep_leaves_no_template_role_behind():
    w = world_with_guests(carol={"uid": 13, "user_roles": [], "groups": []})
    kube = FakeKube(objects=[ZEN])
    ocp = E_RecordingAdapter("openshift", members={"guest-cp4d-editors": ["guestuser_1", "guestuser_2"]})
    client = w.fake.client()
    args = dict(adapters=[ocp, SWH()], swh=client)
    assert cli(["set", "group", "guest-cp4d-editors", "--expires-in", "1h", "--on-expiry", "delete",
                "--cascade-members"], kube, **args)[0] == 0
    assert cli(["sweep"], kube, now="2026-12-01T14:00:00Z", **args)[0] == 0
    assert w.groups == [] and "guest_role" not in w.roles
    assert "guestuser_1" not in w.fake.users and "guestuser_2" not in w.fake.users


def test_sweep_without_softwarehub_signin_keeps_it_pending(capsys):
    # Regression: ZenService present, no CPD_PASSWORD and no admin secret (iamIntegration=false, or shared
    # topology): applies() was False, the sweep left Software Hub out and marked the user deactivated.
    route = {"apiVersion": "route.openshift.io/v1", "kind": "Route",
             "metadata": {"name": "cpd", "namespace": "cpd-operands"}, "spec": {"host": "cpd.apps.example"}}
    kube = FakeKube(objects=[ZEN, route])
    assert cli(["set", "user", "bob", "--expires-in", "1h"], kube, adapters=[SWH()], swh=None)[0] == 0
    rc, out, _ = cli(["sweep"], kube, adapters=[SWH()], swh=None, now="2026-12-01T14:00:00Z", capsys=capsys)
    rec = E.tla_store.get_record(make_ctx(kube), "user", "bob")
    assert rc == 3 and rec["state"] == "deactivating" and rec["pending"] == ["softwarehub"]
    assert "no Software Hub admin sign-in for the instance in cpd-operands" in rec["last_errors"]["softwarehub"]
    assert "ibm-iam-bindinfo-platform-auth-idp-credentials" in rec["last_errors"]["softwarehub"]


def test_shared_topology_bindinfo_secret_signs_in():
    import base64
    b64 = lambda v: base64.b64encode(v.encode()).decode()  # noqa: E731
    secret = {"apiVersion": "v1", "kind": "Secret",
              "metadata": {"name": "ibm-iam-bindinfo-platform-auth-idp-credentials", "namespace": "cpd-operands"},
              "data": {"admin_username": b64("cpadmin"), "admin_password": b64("pw")}}
    kube = FakeKube(objects=[ZEN, secret])
    ctx = make_ctx(kube, adapters=[SWH()], swh=None, mode="pod")
    client = SWH()._client(ctx)
    assert client.username == "cpadmin" and client.base_url == "https://ibm-nginx-svc.cpd-operands.svc:443"
    assert "pw" not in repr(client)


ZEN2 = {"apiVersion": "zen.cpd.ibm.com/v1", "kind": "ZenService",
        "metadata": {"name": "lite-cr", "namespace": "cpd-instance-2"}}


def test_every_software_hub_instance_is_changed():
    # Regression: only one instance's account was disabled; the user kept full access to the other one.
    w1, w2 = World(users=alice()), World(users=alice())
    ctx = ctx_for(w1, kube=FakeKube(objects=[ZEN, ZEN2]), env={"TLA_SWH_NAMESPACE": "cpd-operands"})
    ctx._tla_softwarehub_clients = {"cpd-instance-2": w2.fake.client(log=ctx.log)}
    found = SWH().discover(ctx, USER)
    assert found["instance_ns"] == "cpd-operands" and found["other_instances"]["cpd-instance-2"]["uid"] == "1000331012"
    snap = SWH().deactivate(ctx, USER, {})
    assert snap["instance_ns"] == "cpd-operands" and snap["previous_status"] == "enabled"
    assert snap["instances"]["cpd-instance-2"]["previous_status"] == "enabled"
    assert [w.fake.users["alice@ibm.com"]["current_account_status"] for w in (w1, w2)] == ["disabled"] * 2
    SWH().reactivate(ctx, USER, snap, {})
    assert [w.fake.users["alice@ibm.com"]["current_account_status"] for w in (w1, w2)] == ["enabled"] * 2
    SWH().delete(ctx, USER, {})
    assert "alice@ibm.com" not in w1.fake.users and "alice@ibm.com" not in w2.fake.users


def test_an_instance_without_signin_fails_closed_after_the_others():
    w1 = World(users=alice())
    ctx = ctx_for(w1, kube=FakeKube(objects=[ZEN, ZEN2]), env={"TLA_SWH_NAMESPACE": "cpd-operands"})           # no client for cpd-instance-2
    with pytest.raises(AdapterError, match="cpd-instance-2") as err:
        SWH().deactivate(ctx, USER, {})
    assert w1.fake.users["alice@ibm.com"]["current_account_status"] == "disabled"
    assert err.value.partial_snapshot["previous_status"] == "enabled"


def test_derived_user_check_includes_the_users_openshift_groups():
    # Regression: impersonation adds no Group memberships, so group-granted Kubecost access read as "not present".
    from fakes.tla import group_obj
    kube = FakeKube(objects=[_cr("charts.kubecost.com/v1alpha1", "Kubecost", "kubecost"),
                             group_obj("guest-cp4d-editors", users=["guestuser_1"])])
    seen = []

    def hook(verb, res, ns, user, groups, sub):
        seen.append((user, tuple(groups or ())))
        return ns == "kubecost" and "guest-cp4d-editors" in (groups or [])
    kube.can_i_hook = hook
    kc = tla_derived.ADAPTERS[0]
    ctx = make_ctx(kube, adapters=tla_derived.ADAPTERS)
    assert kc.discover(ctx, {"kind": "user", "name": "guestuser_1"})["namespaces"] == ["kubecost"]
    assert kc.discover(ctx, {"kind": "user", "name": "guestuser_2"}) is None
    assert seen[0] == ("guestuser_1", ("system:authenticated", "system:authenticated:oauth", "guest-cp4d-editors"))
