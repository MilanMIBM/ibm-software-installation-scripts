"""Tests for the openshift adapter of the time-limited-access engine (tla_openshift.py, plan §5.1).

Everything runs against FakeKube; nothing reaches a cluster. "Now" is fixed.
"""
import base64
import copy
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tests"))

from fakes.tla import NOW, FakeKube, cli, engine, group_obj, make_ctx, user_obj  # noqa: E402

E = engine()
tla_store, tla_adapters, tla_kube = E.tla_store, E.tla_adapters, E.tla_kube
import tla_openshift  # noqa: E402  (engine folder is on sys.path via fakes.tla)

ADAPTER = tla_openshift.OpenShiftAdapter()
HT_SECRET = "local-users-htpasswd"
ALICE_LINE = "alice:$2y$10$abcdefghijklmnopqrstuuSomeBcryptHashForAliceXXXXXXXXXXXX"
BOB_LINE = "bob:$2y$10$abcdefghijklmnopqrstuuSomeBcryptHashForBobXXXXXXXXXXXXXX"


# ---------------------------------------------------------------------------------------------------------------
# cluster objects
# ---------------------------------------------------------------------------------------------------------------
def b64(s):
    return base64.b64encode(s.encode()).decode()


def oauth(htpasswd=True):
    idps = [{"name": "IBMid", "type": "OpenID", "mappingMethod": "claim"}]
    if htpasswd:
        idps.append({"name": "local-users", "type": "HTPasswd", "mappingMethod": "claim",
                     "htpasswd": {"fileData": {"name": HT_SECRET}}})
    return {"apiVersion": "config.openshift.io/v1", "kind": "OAuth", "metadata": {"name": "cluster"},
            "spec": {"identityProviders": idps}}


def ht_secret(lines=(ALICE_LINE, BOB_LINE), name=HT_SECRET):
    return {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name, "namespace": "openshift-config"},
            "type": "Opaque", "data": {"htpasswd": b64("\n".join(lines) + "\n")}}


def rb(name, ns, subjects, role="edit", labels=None, cluster=False):
    md = {"name": name}
    if not cluster:
        md["namespace"] = ns
    if labels:
        md["labels"] = dict(labels)
    return {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRoleBinding" if cluster else "RoleBinding",
            "metadata": md, "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "ClusterRole", "name": role},
            "subjects": list(subjects)}


def subj(kind, name):
    return {"apiGroup": "rbac.authorization.k8s.io", "kind": kind, "name": name}


def token(name, user):
    return {"apiVersion": "oauth.openshift.io/v1", "kind": "OAuthAccessToken", "metadata": {"name": name},
            "userName": user, "clientName": "openshift-browser-client"}


def identity(idp, user):
    return {"apiVersion": "user.openshift.io/v1", "kind": "Identity", "metadata": {"name": "%s:%s" % (idp, user)},
            "providerName": idp, "providerUserName": user, "user": {"name": user}}


def vap(name, binding=False):
    return {"apiVersion": "admissionregistration.k8s.io/v1",
            "kind": "ValidatingAdmissionPolicyBinding" if binding else "ValidatingAdmissionPolicy",
            "metadata": {"name": name, "labels": {"guest-admin/managed": "true"}}, "spec": {}}


def ns(name):
    return {"apiVersion": "v1", "kind": "Namespace", "metadata": {"name": name}}


GL = {"guest-admin/managed": "true", "guest-admin/group": "guest-x"}


def cluster(with_oauth=True, with_secret=True, self_prov=False, extra=()):
    objs = [
        user_obj("alice", ["local-users:alice"]), user_obj("bob", ["local-users:bob"]),
        identity("local-users", "alice"), identity("local-users", "bob"),
        group_obj("team", ["alice", "bob"]),
        group_obj("ibm-sync", ["alice"], annotations={"oauth.openshift.io/generated": "true"},
                  labels={"oauth.openshift.io/idp.IBMid": "synced"}),
        rb("alice-edit", "ns1", [subj("User", "alice")]),
        rb("shared", "ns1", [subj("User", "alice"), subj("User", "bob")], role="view"),
        rb("alice-view", None, [subj("User", "alice")], role="view", cluster=True),
        rb("bob-only", "ns1", [subj("User", "bob")]),
        token("sha256~a1", "alice"), token("sha256~a2", "alice"), token("sha256~b1", "bob"),
        # guest group
        group_obj("guest-x", ["carol", "dave"]),
        rb("guest-x-cluster-reader", None, [subj("Group", "guest-x")], role="cluster-reader", labels=GL,
           cluster=True),
        rb("guest-x-admin", "guest-x-ws", [subj("Group", "guest-x")], role="admin", labels=GL),
        rb("guest-x-edit", "cpd", [subj("Group", "guest-x")], role="guest-admin-edit-no-secrets", labels=GL),
        rb("team-access", "cpd", [subj("Group", "guest-x")], role="view"),                       # unlabelled
        rb("mixed", "cpd", [subj("Group", "guest-x"), subj("Group", "other")], role="view"),      # shared
        vap("guest-x-no-secret-workloads"), vap("guest-x-no-secret-workloads", binding=True),
        ns("guest-x-ws"), token("sha256~c1", "carol"), token("sha256~e1", "erin"),
    ]
    if with_oauth:
        objs.append(oauth())
    if with_secret:
        objs.append(ht_secret())
    if self_prov:
        objs.append(rb("self-provisioners", None, [subj("Group", "system:authenticated:oauth")],
                       role="self-provisioner", cluster=True))
    return FakeKube(objects=objs + list(extra))


def ctx_for(kube, **kw):
    return make_ctx(kube, adapters=[ADAPTER], **kw)


def record(ctx, kind, name, store=True, **fields):
    r = tla_store.new_record(kind, name, ctx.now, "local:test")
    r.update(fields)
    if store:
        tla_store.create_record(ctx, r)
        return tla_store.get_record(ctx, kind, name)
    return r


def logs(ctx, level=None):
    return "\n".join(m for lv, m in ctx.logs if level is None or lv == level)


def secret_lines(kube, name=HT_SECRET):
    obj = kube.get("secret", name, "openshift-config")
    return base64.b64decode(obj["data"]["htpasswd"]).decode().splitlines()


def names(kube, kind, namespace=None):
    return sorted(o["metadata"]["name"] for o in kube.objects(kind, namespace))


def strip_server(obj):
    o = copy.deepcopy(obj)
    for k in ("uid", "resourceVersion", "creationTimestamp"):
        o["metadata"].pop(k, None)
    return o


def snapshot_world(kube):
    return {k: strip_server(v) for k, v in kube.store.items()}


# ---------------------------------------------------------------------------------------------------------------
# registry
# ---------------------------------------------------------------------------------------------------------------
def test_module_plugs_into_the_registry():
    found = tla_adapters.load_adapters(("tla_openshift",))
    assert [a.name for a in found] == ["openshift"]
    assert "tla_openshift" not in tla_adapters.REGISTRY_ERRORS


# ---------------------------------------------------------------------------------------------------------------
# user
# ---------------------------------------------------------------------------------------------------------------
def test_user_discover_reports_everything_and_warns_about_idp_groups():
    kube = cluster()
    ctx = ctx_for(kube)
    d = ADAPTER.discover(ctx, {"kind": "user", "name": "alice"})
    assert d["groups"] == ["ibm-sync", "team"]
    assert d["idp_synced_groups"] == ["ibm-sync"]
    assert sorted(b["name"] for b in d["direct_bindings"]) == ["alice-edit", "alice-view", "shared"]
    assert d["identities"] == ["local-users:alice"] and d["idp"] == "local-users"
    assert d["htpasswd"] == {"present": True, "secrets": [HT_SECRET]}
    assert d["tokens"] == 2 and d["user_exists"] is True
    assert "ibm-sync" in logs(ctx, "WARN") and "IBMid" in logs(ctx, "WARN")
    assert ADAPTER.discover(ctx, {"kind": "user", "name": "nobody"}) is None
    assert kube.writes() == []


def test_user_deactivate_removes_grants_keeps_account_and_is_idempotent():
    kube = cluster()
    ctx = ctx_for(kube)
    rec = record(ctx, "user", "alice")
    before_bob = [o for o in kube.objects("rolebinding", "ns1") if o["metadata"]["name"] == "shared"][0]
    snap = ADAPTER.deactivate(ctx, {"kind": "user", "name": "alice"}, rec)

    assert snap["groups"] == ["ibm-sync", "team"] and snap["idp_synced_groups"] == ["ibm-sync"]
    assert kube.get("group", "team")["users"] == ["bob"]
    assert names(kube, "rolebinding", "ns1") == ["bob-only", "shared"]
    assert kube.get("rolebinding", "shared", "ns1")["subjects"] == [subj("User", "bob")]
    assert kube.get("clusterrolebinding", "alice-view") is None
    by_action = {e["object"]["metadata"]["name"]: e["action"] for e in snap["bindings"]}
    assert by_action == {"alice-edit": "deleted", "alice-view": "deleted", "shared": "subject_removed"}
    assert all("resourceVersion" not in e["object"]["metadata"] and "uid" not in e["object"]["metadata"]
               for e in snap["bindings"])
    assert [t["userName"] for t in kube.objects("oauthaccesstoken")] == ["bob", "carol", "erin"]
    assert snap["tokens_deleted"] == 2
    # account and password stay
    assert kube.get("user", "alice") is not None and ALICE_LINE in secret_lines(kube)
    assert snap["htpasswd"]["locked"] is False
    assert "re-added to ibm-sync" in logs(ctx, "WARN")
    assert before_bob["subjects"][1] == subj("User", "bob")

    # a second run (a retry) changes nothing and keeps what the first one removed
    rec["snapshot"] = {"openshift": snap}
    kube.calls.clear()
    again = ADAPTER.deactivate(ctx, {"kind": "user", "name": "alice"}, rec)
    assert kube.writes() == []
    assert again["groups"] == snap["groups"] and again["bindings"] == snap["bindings"]


def test_user_reactivate_gives_the_same_access_back():
    kube = cluster()
    original = snapshot_world(kube)
    ctx = ctx_for(kube)
    rec = record(ctx, "user", "alice")
    snap = ADAPTER.deactivate(ctx, {"kind": "user", "name": "alice"}, rec)
    ADAPTER.reactivate(ctx, {"kind": "user", "name": "alice"}, snap, rec)

    assert sorted(kube.get("group", "team")["users"]) == ["alice", "bob"]
    assert kube.get("group", "ibm-sync")["users"] == ["alice"]
    for kind, name, namespace in (("rolebinding", "alice-edit", "ns1"), ("clusterrolebinding", "alice-view", None)):
        key = (tla_kube.normalize_kind(kind), namespace or "", name)
        assert strip_server(kube.get(kind, name, namespace)) == original[key]
    shared = kube.get("rolebinding", "shared", "ns1")
    assert sorted(s["name"] for s in shared["subjects"]) == ["alice", "bob"]
    # again: nothing to do
    kube.calls.clear()
    ADAPTER.reactivate(ctx, {"kind": "user", "name": "alice"}, snap, rec)
    assert [c for c in kube.writes() if c[0] != "create"] == []


def test_reactivate_is_local_only():
    kube = cluster()
    ctx = ctx_for(kube, mode="pod")
    with pytest.raises(tla_adapters.LocalOnly):
        ADAPTER.reactivate(ctx, {"kind": "user", "name": "alice"}, {"groups": ["team"]}, {})
    assert kube.writes() == []


def test_self_provisioner_warning_and_missing_binding():
    for present in (True, False):
        kube = cluster(self_prov=present)
        ctx = ctx_for(kube)
        ADAPTER.deactivate(ctx, {"kind": "user", "name": "bob"}, record(ctx, "user", "bob"))
        assert ("self-provisioning" in logs(ctx, "WARN")) is present


def test_lock_and_unlock_restore_the_identical_bcrypt_line():
    kube = cluster()
    ctx = ctx_for(kube)
    rec = record(ctx, "user", "alice", lock_login=True)
    key = tla_store.record_cm_name(rec)
    snap = ADAPTER.deactivate(ctx, {"kind": "user", "name": "alice"}, rec)

    assert snap["htpasswd"] == {"locked": True, "secrets": [HT_SECRET]}
    assert secret_lines(kube) == [BOB_LINE]
    assert tla_store.held_login_get(ctx, key) == ALICE_LINE
    assert ALICE_LINE not in logs(ctx) and "$2y$" not in logs(ctx)
    assert "self-provisioning" not in logs(ctx, "WARN")
    # idempotent: the line is held, the secret has no line, nothing is written
    rec["snapshot"] = {"openshift": snap}
    kube.calls.clear()
    assert ADAPTER.deactivate(ctx, {"kind": "user", "name": "alice"}, rec)["htpasswd"]["locked"] is True
    assert kube.writes() == []

    ADAPTER.reactivate(ctx, {"kind": "user", "name": "alice"}, snap, rec)
    assert sorted(secret_lines(kube)) == sorted([ALICE_LINE, BOB_LINE])
    assert "$2y$" not in logs(ctx)


def test_lock_login_without_any_htpasswd_secret_is_a_warning():
    kube = cluster(with_oauth=False, with_secret=False)
    ctx = ctx_for(kube)
    rec = record(ctx, "user", "alice", lock_login=True)
    snap = ADAPTER.deactivate(ctx, {"kind": "user", "name": "alice"}, rec)
    assert snap["htpasswd"]["locked"] is False
    assert "no htpasswd secret" in logs(ctx, "WARN")
    assert kube.get("group", "team")["users"] == ["bob"]  # the rest still happened
    assert kube.get("secret", tla_store.HELD_SECRET, "time-limited-access") is None


def test_htpasswd_secret_found_by_name_when_no_htpasswd_idp():
    kube = cluster(with_oauth=False, extra=[ht_secret([ALICE_LINE], name="my-ht")])
    ctx = ctx_for(kube, env={"HTPASSWD_SECRET_NAME": "my-ht"})
    d = ADAPTER.discover(ctx, {"kind": "user", "name": "alice"})
    assert d["htpasswd"]["secrets"] == ["my-ht"]
    rec = record(ctx, "user", "alice", lock_login=True)
    ADAPTER.deactivate(ctx, {"kind": "user", "name": "alice"}, rec)
    assert secret_lines(kube, "my-ht") == [] and ALICE_LINE in secret_lines(kube)  # default secret untouched


def test_user_delete_removes_line_identities_user_tokens_groups_bindings():
    # .identities on the User is stale (empty) but the Identity still points at it
    kube = cluster(extra=[])
    kube.store[(tla_kube.normalize_kind("user"), "", "alice")]["identities"] = []
    ctx = ctx_for(kube)
    rec = record(ctx, "user", "alice")
    ADAPTER.delete(ctx, {"kind": "user", "name": "alice"}, rec)
    assert secret_lines(kube) == [BOB_LINE]
    assert names(kube, "identity") == ["local-users:bob"]
    assert names(kube, "user") == ["bob"]
    assert [t["userName"] for t in kube.objects("oauthaccesstoken")] == ["bob", "carol", "erin"]
    assert kube.get("group", "team")["users"] == ["bob"]
    assert names(kube, "rolebinding", "ns1") == ["bob-only", "shared"]
    assert names(kube, "clusterrolebinding") == ["guest-x-cluster-reader"]
    kube.calls.clear()
    ADAPTER.delete(ctx, {"kind": "user", "name": "alice"}, rec)  # idempotent
    assert [c for c in kube.writes() if c[0] != "delete"] == []


def test_dry_run_writes_nothing():
    for kind, name, extra in (("user", "alice", {"lock_login": True}), ("group", "guest-x", {"delete_workspace": True})):
        kube = cluster()
        ctx = ctx_for(kube)
        rec = record(ctx, kind, name, **extra)
        before = snapshot_world(kube)
        dctx = ctx_for(kube, dry_run=True)
        kube.calls.clear()
        snap = ADAPTER.deactivate(dctx, {"kind": kind, "name": name}, rec)
        ADAPTER.reactivate(dctx, {"kind": kind, "name": name}, snap, rec)
        ADAPTER.delete(dctx, {"kind": kind, "name": name}, rec)
        assert kube.writes() == [], kind
        assert snapshot_world(kube) == before, kind
        assert "[DRY-RUN] would" in logs(dctx)
        assert snap["bindings"]  # the dry run still reports what it would remove


def test_shared_binding_refused_in_pod_keeps_partial_snapshot():
    kube = cluster()
    ctx = ctx_for(kube, mode="pod")
    rec = record(ctx, "user", "alice")
    kube.fail[("replace", tla_kube.normalize_kind("rolebinding"))] = tla_kube.KubeError("forbidden: bind")
    with pytest.raises(tla_adapters.AdapterError, match="locally"):
        ADAPTER.deactivate(ctx, {"kind": "user", "name": "alice"}, rec)
    stored = tla_store.get_record(ctx, "user", "alice")["snapshot"]["openshift"]
    assert stored["groups"] == ["ibm-sync", "team"]  # what was already removed can still be given back
    assert kube.get("rolebinding", "shared", "ns1")["subjects"][0] == subj("User", "alice")
    # the refused shared binding is left for a local run; every other step still happened
    assert kube.get("rolebinding", "alice-edit", "ns1") is None and kube.get("clusterrolebinding", "alice-view") is None
    assert "alice" not in [t["userName"] for t in kube.objects("oauthaccesstoken")]
    assert sorted(e["object"]["metadata"]["name"] for e in stored["bindings"]) == ["alice-edit", "alice-view"]
    assert "left for a local run" in logs(ctx, "WARN")


def test_whoami_is_never_acted_on_and_keeps_its_session():
    """Regression: a group deactivation deleted the caller's own OAuth token, ending the run halfway."""
    kube = cluster(extra=[group_obj("ops", ["opsadmin", "carol", "admin"]),
                          rb("ops-edit", "proj", [subj("Group", "ops")]),
                          token("sha256~o1", "opsadmin"), token("sha256~ad", "admin")])
    kube._whoami = "opsadmin"
    ctx = ctx_for(kube)
    snap = ADAPTER.deactivate(ctx, {"kind": "group", "name": "ops"}, record(ctx, "group", "ops"))
    left = sorted(t["userName"] for t in kube.objects("oauthaccesstoken"))
    assert "opsadmin" in left and "admin" in left and "carol" not in left
    assert "sessions of admin, opsadmin are left alone" in logs(ctx, "WARN")
    assert [e["object"]["metadata"]["name"] for e in snap["bindings"]] == ["ops-edit"]
    # the snapshot was saved before any session was ended
    assert tla_store.get_record(ctx, "group", "ops")["snapshot"]["openshift"]["bindings"]
    # the logged-in user is refused outright (e.g. reached through a cascade), before any change
    kube.calls.clear()
    for action in (ADAPTER.deactivate, ADAPTER.delete):
        with pytest.raises(tla_adapters.AdapterError, match="that is you"):
            action(ctx, {"kind": "user", "name": "opsadmin"}, record(ctx, "user", "opsadmin", store=False))
    assert kube.writes() == []


def test_reactivate_recreates_a_gone_shared_binding_for_this_subject_only():
    """Regression: the whole stored binding came back, re-granting a co-subject that was deactivated since."""
    kube = cluster()
    ctx = ctx_for(kube)
    alice, bob = record(ctx, "user", "alice"), record(ctx, "user", "bob")
    snap_a = ADAPTER.deactivate(ctx, {"kind": "user", "name": "alice"}, alice)
    ADAPTER.deactivate(ctx, {"kind": "user", "name": "bob"}, bob)
    assert kube.get("rolebinding", "shared", "ns1") is None  # bob was its last subject
    ADAPTER.reactivate(ctx, {"kind": "user", "name": "alice"}, snap_a, alice)
    assert kube.get("rolebinding", "shared", "ns1")["subjects"] == [subj("User", "alice")]
    assert "not given back" in logs(ctx, "INFO")


def test_reactivate_adds_back_into_a_binding_recreated_by_a_co_subject():
    """Regression: alice and bob share 'shared'. Deactivating alice takes her out, deactivating bob deletes it
    (bob's entry says 'deleted'). Reactivating alice recreates it for her alone; bob's reactivation then hit
    AlreadyExists, logged 'already there', and bob silently never got his access back."""
    kube = cluster()
    ctx = ctx_for(kube)
    alice, bob = record(ctx, "user", "alice"), record(ctx, "user", "bob")
    snap_a = ADAPTER.deactivate(ctx, {"kind": "user", "name": "alice"}, alice)
    snap_b = ADAPTER.deactivate(ctx, {"kind": "user", "name": "bob"}, bob)
    assert [e["action"] for e in snap_b["bindings"]
            if e["object"]["metadata"]["name"] == "shared"] == ["deleted"]
    ADAPTER.reactivate(ctx, {"kind": "user", "name": "alice"}, snap_a, alice)
    ADAPTER.reactivate(ctx, {"kind": "user", "name": "bob"}, snap_b, bob)
    assert kube.get("rolebinding", "shared", "ns1")["subjects"] == [subj("User", "alice"), subj("User", "bob")]
    assert kube.get("rolebinding", "bob-only", "ns1")["subjects"] == [subj("User", "bob")]
    # the same when the create itself races (AlreadyExists): the subject is added to the binding that won
    kube = cluster()
    ctx = ctx_for(kube)
    bob = record(ctx, "user", "bob")
    snap_b = ADAPTER.deactivate(ctx, {"kind": "user", "name": "bob"}, bob)
    real_create = kube.create

    def racing_create(obj):
        if obj["metadata"]["name"] == "bob-only":
            real_create(rb("bob-only", "ns1", [subj("User", "zed")]))  # someone else got there first
        return real_create(obj)
    kube.create = racing_create
    ADAPTER.reactivate(ctx, {"kind": "user", "name": "bob"}, snap_b, bob)
    assert kube.get("rolebinding", "bob-only", "ns1")["subjects"] == [subj("User", "zed"), subj("User", "bob")]


def test_reactivate_does_not_add_into_a_same_named_binding_with_another_role():
    kube = cluster()
    ctx = ctx_for(kube)
    bob = record(ctx, "user", "bob")
    snap_b = ADAPTER.deactivate(ctx, {"kind": "user", "name": "bob"}, bob)
    kube.create(rb("bob-only", "ns1", [subj("User", "zed")], role="admin"))  # a different binding, same name
    ADAPTER.reactivate(ctx, {"kind": "user", "name": "bob"}, snap_b, bob)
    assert kube.get("rolebinding", "bob-only", "ns1")["subjects"] == [subj("User", "zed")]
    assert "grants ClusterRole/admin, not ClusterRole/edit" in logs(ctx, "WARN")


class _NsKube(FakeKube):
    """FakeKube that refuses to create a namespaced object in a namespace listed in `gone`, as the API server does."""
    gone = set()

    def create(self, obj):
        ns_ = (obj.get("metadata") or {}).get("namespace")
        if ns_ and ns_ in self.gone:
            self._log("create", tla_kube.resource_of(obj), ns_, obj["metadata"].get("name", ""))
            raise tla_kube.NotFound('namespaces "%s" not found' % ns_)
        return FakeKube.create(self, obj)


def test_reactivate_skips_a_binding_whose_namespace_is_gone():
    """Regression: create of a RoleBinding in a deleted namespace raised NotFound, so reactivate failed halfway (groups
    back, record still deactivated) on every retry."""
    kube = _NsKube(objects=[copy.deepcopy(o) for o in cluster().store.values()])
    kube.gone = set()
    ctx = ctx_for(kube)
    alice = record(ctx, "user", "alice")
    snap = ADAPTER.deactivate(ctx, {"kind": "user", "name": "alice"}, alice)
    kube.gone.add("ns1")
    for key in [k for k in kube.store if k[1] == "ns1"]:
        del kube.store[key]
    ADAPTER.reactivate(ctx, {"kind": "user", "name": "alice"}, snap, alice)  # no exception
    assert "alice" in kube.get("group", "team")["users"]
    assert kube.get("clusterrolebinding", "alice-view")["subjects"] == [subj("User", "alice")]
    assert kube.get("rolebinding", "alice-edit", "ns1") is None
    assert "RoleBinding/ns1/alice-edit is not given back: its namespace ns1 is gone" in logs(ctx, "WARN")
    # a NotFound while the namespace is still there is not swallowed
    kube = _NsKube(objects=[copy.deepcopy(o) for o in cluster(extra=[ns("ns1")]).store.values()])
    kube.gone = set()
    ctx = ctx_for(kube)
    alice = record(ctx, "user", "alice")
    snap = ADAPTER.deactivate(ctx, {"kind": "user", "name": "alice"}, alice)
    kube.fail[("create", tla_kube.normalize_kind("rolebinding"))] = tla_kube.NotFound("roles.x not found")
    with pytest.raises(tla_kube.NotFound):
        ADAPTER.reactivate(ctx, {"kind": "user", "name": "alice"}, snap, alice)


def test_tokens_created_during_the_run_are_deleted_too():
    """Regression: tokens were listed once per run, so a login while the sweep worked on earlier records left a live
    session behind a record that says deactivated."""
    kube = cluster()
    ctx = ctx_for(kube, mode="pod")
    ADAPTER.discover(ctx, {"kind": "user", "name": "alice"})  # fills the run's token list
    ADAPTER.discover(ctx, {"kind": "user", "name": "bob"})
    kube.create(token("sha256~a3", "alice"))  # alice logs in while the run works on others
    kube.create(token("sha256~b2", "bob"))
    snap = ADAPTER.deactivate(ctx, {"kind": "user", "name": "alice"}, record(ctx, "user", "alice"))
    assert snap["tokens_deleted"] == 3
    kube.create(token("sha256~b3", "bob"))
    ADAPTER.deactivate(ctx, {"kind": "user", "name": "bob"}, record(ctx, "user", "bob"))
    assert [t["userName"] for t in kube.objects("oauthaccesstoken")] == ["carol", "erin"]


def test_binding_is_read_again_before_it_is_deleted():
    """Regression: the delete-or-not decision came from the run-start cached binding; a subject added during the
    run (oc adm policy add-role-to-user) lost its access, and the snapshot held the stale copy."""
    kube = cluster()
    ctx = ctx_for(kube)
    ADAPTER.discover(ctx, {"kind": "user", "name": "alice"})  # caches the bindings: alice-edit names only alice
    rb_ = kube.get("rolebinding", "alice-edit", "ns1")
    rb_["subjects"].append(subj("User", "bob"))
    kube.replace(rb_)
    alice = record(ctx, "user", "alice")
    snap = ADAPTER.deactivate(ctx, {"kind": "user", "name": "alice"}, alice)
    assert kube.get("rolebinding", "alice-edit", "ns1")["subjects"] == [subj("User", "bob")]
    entry = [e for e in snap["bindings"] if e["object"]["metadata"]["name"] == "alice-edit"][0]
    assert entry["action"] == "subject_removed" and entry["subjects"] == [subj("User", "alice")]
    ADAPTER.reactivate(ctx, {"kind": "user", "name": "alice"}, snap, alice)
    assert kube.get("rolebinding", "alice-edit", "ns1")["subjects"] == [subj("User", "bob"), subj("User", "alice")]
    # gone since the cache was filled: nothing to do, nothing snapshotted
    kube = cluster()
    ctx = ctx_for(kube)
    ADAPTER.discover(ctx, {"kind": "user", "name": "alice"})
    kube.delete("clusterrolebinding", "alice-view")
    snap = ADAPTER.deactivate(ctx, {"kind": "user", "name": "alice"}, record(ctx, "user", "alice"))
    assert "alice-view" not in [e["object"]["metadata"]["name"] for e in snap["bindings"]]


def test_lock_login_replaces_a_stale_held_line():
    """Regression: a line left in tla-held-logins (forget --force) won over the current one and came back."""
    old_line = "alice:$2y$10$OLDxxxxxxxxxxxxxxxxxxxxxLeakedPasswordHashXXXXXXXXXXXXXXX"
    kube = cluster()
    ctx = ctx_for(kube)
    rec = record(ctx, "user", "alice", lock_login=True)
    key = tla_store.record_cm_name(rec)
    tla_store.held_login_put(ctx, key, old_line)
    snap = ADAPTER.deactivate(ctx, {"kind": "user", "name": "alice"}, rec)
    assert tla_store.held_login_get(ctx, key) == ALICE_LINE
    ADAPTER.reactivate(ctx, {"kind": "user", "name": "alice"}, snap, rec)
    assert ALICE_LINE in secret_lines(kube) and old_line not in secret_lines(kube)


def test_rollout_note_only_when_an_htpasswd_idp_names_the_secret():
    """Live on itz-ds5ios no HTPasswd IdP existed, yet the log said the authentication operator would roll it out."""
    # an HTPasswd IdP names the secret: the operator rolls it out
    kube = cluster()
    ctx = ctx_for(kube)
    rec = record(ctx, "user", "alice", lock_login=True)
    snap = ADAPTER.deactivate(ctx, {"kind": "user", "name": "alice"}, rec)
    ADAPTER.reactivate(ctx, {"kind": "user", "name": "alice"}, snap, rec)
    assert logs(ctx, "INFO").count("authentication operator takes a few minutes") == 2
    assert "does not use" not in logs(ctx)
    # the secret is only found by name (no HTPasswd IdP): no rollout promised
    kube = cluster(with_oauth=False)
    ctx = ctx_for(kube)
    rec = record(ctx, "user", "alice", lock_login=True)
    snap = ADAPTER.deactivate(ctx, {"kind": "user", "name": "alice"}, rec)
    ADAPTER.reactivate(ctx, {"kind": "user", "name": "alice"}, snap, rec)
    assert "authentication operator" not in logs(ctx)
    assert logs(ctx, "INFO").count("the login provider does not use secret openshift-config/%s yet" % HT_SECRET) == 2
    # the OAuth config can't be read (pod RBAC): say it conditionally
    kube = cluster()
    kube.fail[("get", tla_kube.normalize_kind("oauth"))] = tla_kube.KubeError("forbidden")
    ctx = ctx_for(kube, env={"HTPASSWD_SECRET_NAME": HT_SECRET})
    ADAPTER.deactivate(ctx, {"kind": "user", "name": "alice"}, record(ctx, "user", "alice", lock_login=True))
    assert "if an HTPasswd identity provider uses openshift-config/%s" % HT_SECRET in logs(ctx, "INFO")


def _cascade(kube, shared_ctx):
    """User alice, then group guest-x, then its members one by one, as a sweep does (one Context per run)."""
    ctx = ctx_for(kube)
    recs = {n: record(ctx, k, n, lock_login=True)
            for k, n in (("user", "alice"), ("group", "guest-x"), ("user", "carol"), ("user", "dave"))}
    kube.calls.clear()
    snaps = {}
    for kind, name in (("user", "alice"), ("group", "guest-x")):
        ctx = ctx if shared_ctx else ctx_for(kube)
        snaps[name] = ADAPTER.deactivate(ctx, {"kind": kind, "name": name}, recs[name])
    for m in ADAPTER.group_members(ctx, "guest-x"):
        ctx = ctx if shared_ctx else ctx_for(kube)
        snaps[m] = ADAPTER.deactivate(ctx, {"kind": "user", "name": m}, recs[m])
    return snaps


def test_one_run_lists_each_cluster_wide_kind_once_with_the_same_result():
    """Perf: the sweeper pod took 3m18s for a group + 2 members (one oc process per call). Calls for this sequence
    went from 58 (36 reads, 15 lists) to 37 (15 reads, 4 lists of RBAC/group/token kinds) with the per-run cache;
    42 since tokens are listed again before each deletion and a binding is read again before it is deleted."""
    shared, fresh = cluster(), cluster()
    snaps_shared = _cascade(shared, shared_ctx=True)
    calls = list(shared.calls)
    snaps_fresh = _cascade(fresh, shared_ctx=False)
    # the same outcome as with no cache at all (a new Context per step)
    assert snaps_shared == snaps_fresh
    assert snapshot_world(shared) == snapshot_world(fresh)
    lists = [c[1] for c in calls if c[0] == "list"]
    for kind in ("rolebinding", "clusterrolebinding", "group"):
        assert lists.count(tla_kube.normalize_kind(kind)) == 1, kind
    # tokens are listed again before each deletion (alice, guest-x's members, carol, dave): a login during the run
    assert lists.count(tla_kube.normalize_kind("oauthaccesstoken")) == 4
    assert not [c for c in calls if c[0] == "get" and c[1].startswith(("group.", "user."))]
    # a binding is read again only right before it is deleted for naming only this subject
    for i, c in enumerate(calls):
        if c[0] == "get" and c[1].startswith(("rolebinding.", "clusterrolebinding.")):
            assert calls[i + 1] == ("delete",) + c[1:], c
    assert [c for c in calls if c[0] == "get" and c[1].startswith("oauth.config")] == [
        ("get", tla_kube.normalize_kind("oauth"), "", "cluster")]
    assert len(calls) <= 42 and len(shared.writes()) == len(fresh.writes())


def test_cached_copy_out_of_date_conflicts_and_is_read_again():
    kube = cluster()
    ctx = ctx_for(kube)
    ADAPTER.discover(ctx, {"kind": "user", "name": "alice"})  # caches groups and bindings
    team = kube.get("group", "team")
    team["users"] = team["users"] + ["zed"]  # another writer, after the cache was filled
    kube.replace(team)
    kube.inject_conflicts = 1  # and one more conflict on top
    ADAPTER.deactivate(ctx, {"kind": "user", "name": "alice"}, record(ctx, "user", "alice"))
    assert kube.get("group", "team")["users"] == ["bob", "zed"]
    # the cache followed the writes: bob's deactivation in the same run sees "shared" without alice and deletes it
    ADAPTER.deactivate(ctx, {"kind": "user", "name": "bob"}, record(ctx, "user", "bob"))
    assert kube.get("rolebinding", "shared", "ns1") is None and kube.get("group", "team")["users"] == ["zed"]


# ---------------------------------------------------------------------------------------------------------------
# group
# ---------------------------------------------------------------------------------------------------------------
def test_group_discover_and_members():
    kube = cluster()
    ctx = ctx_for(kube)
    d = ADAPTER.discover(ctx, {"kind": "group", "name": "guest-x"})
    assert d["members"] == ["carol", "dave"] and d["exists"] is True and d["idp_synced"] is False
    assert sorted(b["name"] for b in d["bindings"]) == ["guest-x-admin", "guest-x-cluster-reader", "guest-x-edit",
                                                         "mixed", "team-access"]
    assert d["admission_policy"] == "guest-x-no-secret-workloads"
    assert d["workspace_namespace"] == "guest-x-ws"
    assert ADAPTER.group_members(ctx, "guest-x") == ["carol", "dave"]
    assert ADAPTER.group_members(ctx, "gone") is None
    assert ADAPTER.discover(ctx, {"kind": "group", "name": "gone"}) is None
    s = ADAPTER.discover(ctx, {"kind": "group", "name": "ibm-sync"})
    assert s["idp_synced"] is True and "ibm-sync" in logs(ctx, "WARN")


def test_group_deactivate_and_reactivate_with_template_hint():
    kube = cluster()
    original = snapshot_world(kube)
    ctx = ctx_for(kube)
    rec = record(ctx, "group", "guest-x")
    rec["source"]["template"] = "guest-admin"
    snap = ADAPTER.deactivate(ctx, {"kind": "group", "name": "guest-x"}, rec)

    assert names(kube, "rolebinding", "cpd") == ["mixed"]
    assert kube.get("rolebinding", "mixed", "cpd")["subjects"] == [subj("Group", "other")]
    assert kube.get("rolebinding", "guest-x-admin", "guest-x-ws") is None
    assert kube.get("clusterrolebinding", "guest-x-cluster-reader") is None
    assert kube.get("group", "guest-x")["users"] == ["carol", "dave"]  # group and members stay
    assert kube.get("validatingadmissionpolicy", "guest-x-no-secret-workloads") is not None
    assert [t["userName"] for t in kube.objects("oauthaccesstoken")] == ["alice", "alice", "bob", "erin"]
    assert len(snap["bindings"]) == 5

    kube.calls.clear()
    ADAPTER.deactivate(ctx, {"kind": "group", "name": "guest-x"}, dict(rec, snapshot={"openshift": snap}))
    assert kube.writes() == []  # idempotent

    ADAPTER.reactivate(ctx, {"kind": "group", "name": "guest-x"}, snap, rec)
    for (r, n, nm), obj in original.items():
        if r.startswith(("rolebinding", "clusterrolebinding")) and nm != "mixed":
            assert strip_server(kube.get(r, nm, n or None)) == obj, nm
    assert sorted(s["name"] for s in kube.get("rolebinding", "mixed", "cpd")["subjects"]) == ["guest-x", "other"]
    assert "create_guest_admin_users.sh -n 0 --template guest-admin" in logs(ctx, "INFO")


@pytest.mark.parametrize("delete_ws", [False, True])
def test_group_delete(delete_ws):
    kube = cluster()
    ctx = ctx_for(kube)
    rec = record(ctx, "group", "guest-x", delete_workspace=delete_ws)
    ADAPTER.delete(ctx, {"kind": "group", "name": "guest-x"}, rec)
    assert kube.get("group", "guest-x") is None
    assert kube.get("validatingadmissionpolicy", "guest-x-no-secret-workloads") is None
    assert kube.get("validatingadmissionpolicybinding", "guest-x-no-secret-workloads") is None
    assert names(kube, "rolebinding", "cpd") == ["mixed"]
    assert (kube.get("namespace", "guest-x-ws") is None) is delete_ws
    assert ("is kept" in logs(ctx, "INFO")) is not delete_ws
    assert kube.get("user", "carol") is None and kube.get("group", "team") is not None  # members untouched


def test_group_delete_after_deactivate_finds_workspace_in_snapshot():
    kube = cluster()
    ctx = ctx_for(kube)
    rec = record(ctx, "group", "guest-x", delete_workspace=True)
    snap = ADAPTER.deactivate(ctx, {"kind": "group", "name": "guest-x"}, rec)
    rec["snapshot"] = {"openshift": snap}
    ADAPTER.delete(ctx, {"kind": "group", "name": "guest-x"}, rec)
    assert kube.get("namespace", "guest-x-ws") is None


# ---------------------------------------------------------------------------------------------------------------
# through the engine CLI
# ---------------------------------------------------------------------------------------------------------------
def test_cli_lock_deactivate_reactivate_delete_round_trip(capsys):
    kube = cluster()
    rc, _, err = cli(["set", "user", "alice", "--no-expiry", "--lock-login"], kube, adapters=[ADAPTER],
                     capsys=capsys)
    assert rc == 0, err
    rc, out, err = cli(["deactivate", "alice", "--now", "--yes"], kube, adapters=[ADAPTER], capsys=capsys)
    assert rc == 0, out + err
    assert secret_lines(kube) == [BOB_LINE] and kube.get("group", "team")["users"] == ["bob"]
    rc, out, err = cli(["reactivate", "alice"], kube, adapters=[ADAPTER], capsys=capsys)
    assert rc == 0, out + err
    assert ALICE_LINE in secret_lines(kube) and kube.get("rolebinding", "alice-edit", "ns1") is not None
    rec = tla_store.get_record(ctx_for(kube), "user", "alice")
    assert rec["state"] == "active" and rec["snapshot"] is None
    assert not (kube.secret_data(tla_store.HELD_SECRET, "time-limited-access") or {}).get(
        tla_store.record_cm_name(rec))
    rc, out, err = cli(["delete", "alice", "--now", "--yes"], kube, adapters=[ADAPTER], capsys=capsys)
    assert rc == 0, out + err
    assert kube.get("user", "alice") is None and secret_lines(kube) == [BOB_LINE]
    assert "$2y$" not in out + err
    assert NOW  # fixed clock in use


# ---------------------------------------------------------------------------------------------------------------
# regression: grants guests made in their workspace (they hold admin there)
# ---------------------------------------------------------------------------------------------------------------
WS = "guest-x-ws"


def guest_made(extra_keep_subjects=()):
    """Bindings a guest could make with admin in the workspace, plus OpenShift's defaults (one with an added subject)."""
    return [
        rb("keep", WS, [subj("Group", "system:authenticated:oauth")] + list(extra_keep_subjects), role="admin"),
        rb("sa-admin", WS, [{"kind": "ServiceAccount", "name": "backdoor", "namespace": WS}], role="admin"),
        rb("system:image-pullers", WS, [subj("Group", "system:serviceaccounts:" + WS), subj("User", "carol")],
           role="system:image-puller"),
        rb("system:deployers", WS, [{"kind": "ServiceAccount", "name": "deployer", "namespace": WS}],
           role="system:deployer"),
        rb("everyone-view", "cpd", [subj("Group", "system:authenticated:oauth")], role="view"),  # not a workspace
    ]


def test_group_deactivate_removes_grants_guests_made_in_the_workspace_and_reactivate_gives_them_back():
    kube = cluster(extra=guest_made())
    original = snapshot_world(kube)
    ctx = ctx_for(kube)
    rec = record(ctx, "group", "guest-x")
    snap = ADAPTER.deactivate(ctx, {"kind": "group", "name": "guest-x"}, rec)

    assert names(kube, "rolebinding", WS) == ["system:deployers", "system:image-pullers"]
    assert kube.get("rolebinding", "system:image-pullers", WS)["subjects"] == [
        subj("Group", "system:serviceaccounts:" + WS)]
    assert kube.get("rolebinding", "everyone-view", "cpd") is not None  # outside the workspace: untouched
    refs = {e["object"]["metadata"]["name"]: e["action"] for e in snap["bindings"]}
    assert refs["keep"] == "deleted" and refs["sa-admin"] == "deleted"
    assert refs["system:image-pullers"] == "subject_removed"
    assert "system:deployers" not in refs
    assert "ServiceAccount tokens" in logs(ctx, "WARN")

    kube.calls.clear()
    ADAPTER.deactivate(ctx, {"kind": "group", "name": "guest-x"}, dict(rec, snapshot={"openshift": snap}))
    assert kube.writes() == []  # idempotent

    ADAPTER.reactivate(ctx, {"kind": "group", "name": "guest-x"}, snap, rec)
    for name in ("keep", "sa-admin", "guest-x-admin", "system:deployers"):
        key = (tla_kube.normalize_kind("rolebinding"), WS, name)
        assert strip_server(kube.get("rolebinding", name, WS)) == original[key], name
    assert sorted(s["name"] for s in kube.get("rolebinding", "system:image-pullers", WS)["subjects"]) == [
        "carol", "system:serviceaccounts:" + WS]


def test_group_deactivate_retry_still_finds_the_workspace_after_its_admin_binding_is_gone():
    kube = cluster(extra=guest_made())
    ctx = ctx_for(kube)
    rec = record(ctx, "group", "guest-x")
    snap = {"bindings": [{"action": "deleted", "subjects": [subj("Group", "guest-x")],
                          "object": tla_openshift.clean_object(kube.get("rolebinding", "guest-x-admin", WS))}],
            "tokens_deleted": 0}
    kube.delete("rolebinding", "guest-x-admin", WS)  # removed by an earlier, failed attempt
    rec["snapshot"] = {"openshift": snap}
    ADAPTER.deactivate(ctx, {"kind": "group", "name": "guest-x"}, rec)
    assert kube.get("rolebinding", "keep", WS) is None and kube.get("rolebinding", "sa-admin", WS) is None


@pytest.mark.parametrize("delete_ws", [False, True])
def test_group_delete_with_kept_workspace_removes_guest_made_grants(delete_ws):
    kube = cluster(extra=guest_made())
    ctx = ctx_for(kube)
    rec = record(ctx, "group", "guest-x", delete_workspace=delete_ws)
    ADAPTER.delete(ctx, {"kind": "group", "name": "guest-x"}, rec)
    if delete_ws:
        assert kube.get("namespace", WS) is None
        return
    assert kube.get("namespace", WS) is not None  # D7: kept
    assert names(kube, "rolebinding", WS) == ["system:deployers", "system:image-pullers"]
    assert kube.get("rolebinding", "everyone-view", "cpd") is not None


def test_workspace_sweep_never_runs_in_a_system_namespace():
    kube = cluster(extra=[rb("guest-x-admin", "openshift-config", [subj("Group", "guest-x")], role="admin",
                             labels=GL),
                          rb("cluster-thing", "openshift-config", [subj("Group", "system:authenticated")])])
    kube.delete("rolebinding", "guest-x-admin", WS)
    ctx = ctx_for(kube)
    ADAPTER.deactivate(ctx, {"kind": "group", "name": "guest-x"}, record(ctx, "group", "guest-x"))
    assert kube.get("rolebinding", "cluster-thing", "openshift-config") is not None


def test_user_deactivate_takes_every_logged_in_user_out_of_their_group_workspace():
    kube = cluster(extra=guest_made(extra_keep_subjects=[subj("User", "zoe")]))
    ctx = ctx_for(kube)
    rec = record(ctx, "user", "carol")
    snap = ADAPTER.deactivate(ctx, {"kind": "user", "name": "carol"}, rec)

    assert kube.get("rolebinding", "keep", WS)["subjects"] == [subj("User", "zoe")]
    assert kube.get("rolebinding", "everyone-view", "cpd") is not None  # not a guest workspace
    assert kube.get("rolebinding", "guest-x-admin", WS) is not None      # the group keeps its workspace
    assert kube.get("rolebinding", "sa-admin", WS) is not None           # reported, not removed
    warn = logs(ctx, "WARN")
    assert "sa-admin" in warn and "deactivate or delete group guest-x" in warn
    assert "every logged-in user" in warn
    by = {e["object"]["metadata"]["name"]: e for e in snap["bindings"]}
    assert by["keep"]["action"] == "subject_removed"
    assert by["keep"]["subjects"] == [subj("Group", "system:authenticated:oauth")]
    assert "carol" not in kube.get("group", "guest-x")["users"]

    ADAPTER.reactivate(ctx, {"kind": "user", "name": "carol"}, snap, rec)
    assert sorted(s["name"] for s in kube.get("rolebinding", "keep", WS)["subjects"]) == [
        "system:authenticated:oauth", "zoe"]


def test_user_delete_also_closes_broad_grants_in_the_group_workspace():
    kube = cluster(extra=guest_made())
    ctx = ctx_for(kube)
    ADAPTER.delete(ctx, {"kind": "user", "name": "carol"}, record(ctx, "user", "carol"))
    assert kube.get("rolebinding", "keep", WS) is None
    assert kube.get("rolebinding", "guest-x-admin", WS) is not None


# ---------------------------------------------------------------------------------------------------------------
# regression: bindings removed earlier in a run stay in the partial snapshot when a later binding step raises
# ---------------------------------------------------------------------------------------------------------------
class _FailOnceKube(FakeKube):
    """Raises a transient KubeError on the first delete of one named object."""

    def __init__(self, fail_on, **kw):
        super().__init__(**kw)
        self.fail_on = fail_on  # (resource, namespace, name)

    def delete(self, kind, name, namespace=None):
        if self.fail_on and (tla_kube.normalize_kind(kind), namespace or "", name) == self.fail_on:
            self.fail_on = None
            raise tla_kube.KubeError("etcdserver: request timed out")
        return super().delete(kind, name, namespace)


def _fail_once_cluster(fail_on):
    base = cluster()
    return _FailOnceKube(fail_on, objects=list(base.store.values()))


def test_user_bindings_removed_before_a_failing_step_stay_in_the_snapshot():
    kube = _fail_once_cluster((tla_kube.normalize_kind("clusterrolebinding"), "", "alice-view"))
    original = snapshot_world(kube)
    ctx = ctx_for(kube)
    rec = record(ctx, "user", "alice")
    with pytest.raises(tla_kube.KubeError):
        ADAPTER.deactivate(ctx, {"kind": "user", "name": "alice"}, rec)
    stored = tla_store.get_record(ctx, "user", "alice")["snapshot"]["openshift"]
    assert sorted(e["object"]["metadata"]["name"] for e in stored["bindings"]) == ["alice-edit", "shared"]

    # the retry finishes and keeps the first attempt's entries
    rec = tla_store.get_record(ctx, "user", "alice")
    snap = ADAPTER.deactivate(ctx, {"kind": "user", "name": "alice"}, rec)
    assert sorted(e["object"]["metadata"]["name"] for e in snap["bindings"]) == ["alice-edit", "alice-view",
                                                                                 "shared"]
    ADAPTER.reactivate(ctx, {"kind": "user", "name": "alice"}, snap, rec)
    key = (tla_kube.normalize_kind("rolebinding"), "ns1", "alice-edit")
    assert strip_server(kube.get("rolebinding", "alice-edit", "ns1")) == original[key]
    assert sorted(s["name"] for s in kube.get("rolebinding", "shared", "ns1")["subjects"]) == ["alice", "bob"]
    assert kube.get("clusterrolebinding", "alice-view") is not None


def test_group_bindings_removed_before_a_failing_step_stay_in_the_snapshot():
    kube = _fail_once_cluster((tla_kube.normalize_kind("clusterrolebinding"), "", "guest-x-cluster-reader"))
    ctx = ctx_for(kube)
    rec = record(ctx, "group", "guest-x")
    with pytest.raises(tla_kube.KubeError):
        ADAPTER.deactivate(ctx, {"kind": "group", "name": "guest-x"}, rec)
    stored = tla_store.get_record(ctx, "group", "guest-x")["snapshot"]["openshift"]
    got = sorted(e["object"]["metadata"]["name"] for e in stored["bindings"])
    assert got == ["guest-x-admin", "guest-x-edit", "mixed", "team-access"]
    snap = ADAPTER.deactivate(ctx, {"kind": "group", "name": "guest-x"}, tla_store.get_record(ctx, "group",
                                                                                               "guest-x"))
    assert len(snap["bindings"]) == 5
