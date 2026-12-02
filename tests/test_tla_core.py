"""Core tests for the time-limited-access engine (tla.py and its store, time, kube, swh and adapter modules).

Everything runs against FakeKube and in-memory adapters (tests/fakes/tla); nothing reaches a cluster or the network.
"Now" is fixed with --now-override, so nothing sleeps.
"""
import ast
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import textwrap
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tests"))

from fakes.tla import (ENGINE_DIR, NOW, FakeKube, FakeSwh, RecordingAdapter, cli, engine,  # noqa: E402
                       group_obj, make_ctx)

E = engine()
tla, tla_time, tla_store, tla_kube, tla_swh, tla_adapters = (E.tla, E.tla_time, E.tla_store, E.tla_kube, E.tla_swh,
                                                             E.tla_adapters)
T0 = tla_time.parse_iso(NOW)


def at(**delta):
    return tla_time.iso(T0 + timedelta(**delta))


def rec_of(kube, name, kind="user"):
    return tla_store.get_record(make_ctx(kube), kind, name)


def put(kube, kind, name, **fields):
    """Stores a record directly (bypassing set)."""
    r = tla_store.new_record(kind, name, T0, "local:test")
    r.update(fields)
    kube.create(tla_store.to_configmap(r, "time-limited-access"))
    return r


# ---------------------------------------------------------------------------------------------------------------
# time
# ---------------------------------------------------------------------------------------------------------------
def test_durations_parse_and_format():
    p = tla_time.parse_duration
    assert p("14d") == timedelta(days=14)
    assert p("2w") == timedelta(weeks=2)
    assert p("12h") == timedelta(hours=12)
    assert p("1d12h") == timedelta(hours=36)
    assert p("-5d") == timedelta(days=-5)
    for bad in ("14", "abc", "5y", ""):
        with pytest.raises(ValueError):
            p(bad)
    with pytest.raises(ValueError):
        p("-5d", allow_negative=False)
    f = tla_time.format_duration
    assert (f(timedelta(days=30), signed=True), f(timedelta(hours=36)), f(timedelta(days=-5), signed=True)) == \
           ("+30d", "36h", "-5d")
    assert p(f(timedelta(minutes=90))) == timedelta(minutes=90)


def test_date_only_means_end_of_day_in_zone(monkeypatch):
    end = tla_time.parse_end
    assert tla_time.iso(end("2026-12-31", tla_time.resolve_tz("UTC"))) == "2026-12-31T23:59:59Z"
    assert tla_time.iso(end("2026-12-31", tla_time.resolve_tz("+02:00"))) == "2026-12-31T21:59:59Z"
    assert tla_time.iso(end("2026-12-31 18:00", tla_time.resolve_tz("UTC"))) == "2026-12-31T18:00:00Z"
    assert tla_time.iso(end("2026-12-31T18:00:00Z", tla_time.resolve_tz("+05:00"))) == "2026-12-31T18:00:00Z"
    assert tla_time.iso(end("2026-12-31T18:00+0100", None)) == "2026-12-31T17:00:00Z"     # no colon in the offset
    # local zone = the system's own rules (DST included), no zoneinfo needed
    monkeypatch.setenv("TZ", "EST5EDT,M3.2.0,M11.1.0")
    time.tzset()
    try:
        assert tla_time.iso(end("2026-12-31", None)) == "2027-01-01T04:59:59Z"   # EST, UTC-5
        assert tla_time.iso(end("2026-07-01", None)) == "2026-07-02T03:59:59Z"   # EDT, UTC-4
    finally:
        monkeypatch.delenv("TZ")
        time.tzset()
    with pytest.raises(ValueError):
        end("2026-02-30", None)


def test_now_override_env_and_cli_tz(capsys):
    assert tla_time.iso(tla_time.now("2026-01-02T03:04:05.123Z")) == "2026-01-02T03:04:05Z"
    assert tla_time.iso(tla_time.now(env={"TLA_NOW": "2026-05-05T00:00:00+02:00"})) == "2026-05-04T22:00:00Z"
    kube = FakeKube()
    rc, _out, _err = cli(["--tz", "+01:00", "set", "user", "bob", "--expires-on", "2026-12-24"], kube, capsys=capsys)
    assert rc == 0
    assert rec_of(kube, "bob")["expires_at"] == "2026-12-24T22:59:59Z"


# ---------------------------------------------------------------------------------------------------------------
# records
# ---------------------------------------------------------------------------------------------------------------
def test_record_names_slug_hash_and_length():
    n = tla_store.cm_name
    assert re.fullmatch(r"tla-u-alice-ibm-com-[0-9a-f]{5}", n("user", "Alice@IBM.com"))
    assert n("user", "Alice") != n("user", "alice")              # same slug, different hash
    assert n("group", "x").startswith("tla-g-x-")
    long = n("user", "a" * 300 + "@example.com")
    assert len(long) <= 63 and re.fullmatch(r"[a-z0-9]([-a-z0-9]*[a-z0-9])?", long)
    assert n("user", "___").startswith("tla-u-x-")


def test_store_round_trip_labels_mirror_and_conflict_retry(tmp_path):
    kube = FakeKube()
    mirror = tmp_path / "mirror"
    ctx = make_ctx(kube, env={"TLA_LOCAL_MIRROR_DIR": str(mirror)})
    r = tla_store.new_record("user", "alice@ibm.com", T0, ctx.actor)
    r["expires_at"] = at(days=14)
    tla_store.create_record(ctx, r)
    cm = kube.objects("configmap", "time-limited-access")[0]
    labels = cm["metadata"]["labels"]
    assert labels[tla_store.LABEL_KIND] == "user" and labels[tla_store.LABEL_STATE] == "active"
    assert labels[tla_store.LABEL_EXPIRES] == str(int((T0 + timedelta(days=14)).timestamp()))
    assert cm["metadata"]["annotations"][tla_store.ANNOTATION_SUBJECT] == "alice@ibm.com"
    assert tla_store.get_record(ctx, "user", "alice@ibm.com")["expires_at"] == at(days=14)
    assert kube.objects("namespace")  # created on first write

    kube.inject_conflicts = 2   # two other writers get in first; the third try wins
    out = tla_store.mutate(ctx, "user", "alice@ibm.com", lambda x: x.update(expires_at=None))
    assert out["expires_at"] is None
    assert [c[0] for c in kube.calls].count("replace") == 3
    assert tla_store.get_record(ctx, "user", "alice@ibm.com")["expires_at"] is None
    assert kube.objects("configmap")[0]["metadata"]["labels"][tla_store.LABEL_EXPIRES] == "never"

    kube.inject_conflicts = 10
    with pytest.raises(tla_store.RecordError):
        tla_store.mutate(ctx, "user", "alice@ibm.com", lambda x: None)

    f = mirror / (tla_store.cm_name("user", "alice@ibm.com") + ".json")
    assert json.loads(f.read_text())["subject"]["name"] == "alice@ibm.com"
    assert stat.S_IMODE(mirror.stat().st_mode) == 0o700 and stat.S_IMODE(f.stat().st_mode) == 0o600

    for i in range(105):
        tla_store.add_history(r, {"i": i})
    assert len(r["history"]) == 100 and r["history"][-1]["i"] == 104


def test_held_login_secret_helpers():
    kube = FakeKube()
    ctx = make_ctx(kube)
    tla_store.held_login_put(ctx, "tla-u-a-12345", "a:$2y$05$hash")
    tla_store.held_login_put(ctx, "tla-u-b-12345", "b:$2y$05$hash")
    assert tla_store.held_login_get(ctx, "tla-u-a-12345") == "a:$2y$05$hash"
    tla_store.held_login_delete(ctx, "tla-u-a-12345")
    assert tla_store.held_login_get(ctx, "tla-u-a-12345") is None
    assert tla_store.held_login_get(ctx, "tla-u-b-12345") == "b:$2y$05$hash"
    assert not [c for c in kube.objects("configmap") if "hash" in json.dumps(c)]


# ---------------------------------------------------------------------------------------------------------------
# state machine through sweep
# ---------------------------------------------------------------------------------------------------------------
def test_sweep_deactivates_then_deletes_after_delay(capsys):
    kube, a = FakeKube(), RecordingAdapter("ocp")
    a.active.add("guest1")
    run = lambda argv, now=NOW: cli(argv, kube, adapters=[a], now=now, capsys=capsys)  # noqa: E731
    assert run(["set", "user", "guest1", "--expires-in", "1h", "--delete-after", "2h"])[0] == 0
    assert run(["sweep"], now=at(minutes=30))[0] == 0
    assert rec_of(kube, "guest1")["state"] == "active" and not a.called("deactivate")

    rc, out, _ = run(["sweep"], now=at(hours=1))
    assert rc == 0 and "[1/1] user guest1: deactivate" in out
    r = rec_of(kube, "guest1")
    assert r["state"] == "deactivated" and r["pending"] == [] and r["snapshot"] == {"ocp": {"removed": ["guest1"]}}
    assert r["deactivated_at"] == at(hours=1) and "guest1" not in a.active

    assert run(["sweep"], now=at(hours=2))[0] == 0
    assert rec_of(kube, "guest1")["state"] == "deactivated" and not a.called("delete")
    assert run(["sweep"], now=at(hours=3, minutes=1))[0] == 0
    r = rec_of(kube, "guest1")
    assert r["state"] == "deleted" and a.called("delete") == ["guest1"]
    assert [h["action"] for h in r["history"]] == ["set", "start-deactivate", "deactivate", "start-delete", "delete"]


def test_sweep_keeps_failed_adapter_pending_and_retries(capsys):
    kube = FakeKube()
    ocp, swh = RecordingAdapter("openshift"), RecordingAdapter("softwarehub", fail={"deactivate"})
    derived = RecordingAdapter("kubecost", derived_from="openshift")
    put(kube, "user", "u1", expires_at=at(minutes=-1))
    rc, out, _ = cli(["sweep"], kube, adapters=[ocp, swh, derived], capsys=capsys)
    r = rec_of(kube, "u1")
    assert rc == 3 and r["state"] == "deactivating" and r["pending"] == ["softwarehub"]
    assert "kept pending" in out and "softwarehub" in r["last_errors"]
    assert not derived.called("deactivate")                       # derived adapters only report

    swh.fail.clear()
    rc, _out, _ = cli(["sweep"], kube, adapters=[ocp, swh, derived], now=at(minutes=15), capsys=capsys)
    r = rec_of(kube, "u1")
    assert rc == 0 and r["state"] == "deactivated" and r["pending"] == [] and r["last_errors"] == {}
    assert ocp.called("deactivate") == ["u1"] and swh.called("deactivate") == ["u1", "u1"]


def test_tombstones_are_purged_after_retention(capsys):
    kube = FakeKube()
    put(kube, "user", "old", state="deleted", deleted_at=at(days=-31))
    put(kube, "user", "recent", state="deleted", deleted_at=at(days=-29))
    assert cli(["sweep"], kube, capsys=capsys)[0] == 0
    assert rec_of(kube, "old") is None and rec_of(kube, "recent")["state"] == "deleted"


def test_group_cascade_only_touches_members_without_other_managed_group(capsys):
    kube = FakeKube()
    a = RecordingAdapter("openshift", members={"team": ["u1", "u2", "u3"], "other": ["u2"]})
    put(kube, "group", "other", expires_at=at(days=30))
    put(kube, "user", "u3", expires_at=at(days=30))
    run = lambda argv, now=NOW: cli(argv, kube, adapters=[a], now=now, capsys=capsys)  # noqa: E731
    assert run(["set", "group", "team", "--expires-in", "1h", "--on-expiry", "delete", "--cascade-members"])[0] == 0
    rc, out, _ = run(["sweep"], now=at(hours=2))
    assert rc == 0, out
    assert rec_of(kube, "team", "group")["state"] == "deleted"
    u1 = rec_of(kube, "u1")
    assert u1["state"] == "deleted" and u1["source"]["script"] == "cascade:team"
    assert rec_of(kube, "u2") is None and "kept (also in managed group other)" in out
    assert rec_of(kube, "u3")["state"] == "deleted"
    assert rec_of(kube, "team", "group")["cascade"]["done"] is True
    assert sorted(a.called("delete")) == ["team", "u1", "u3"]


class GroupDroppingAdapter(RecordingAdapter):
    """Like the openshift adapter: deactivating or deleting a user takes them out of every group."""

    def deactivate(self, ctx, subject, record):
        snap = RecordingAdapter.deactivate(self, ctx, subject, record)
        if subject["kind"] == "user" and not ctx.dry_run:
            for users in self.members.values():
                if subject["name"] in users:
                    users.remove(subject["name"])
        return snap


def test_two_stage_cascade_deletes_members_it_deactivated_and_with_members_finds_them(capsys):
    kube = FakeKube()
    a = GroupDroppingAdapter("openshift", members={"team": ["u1", "u2"]})
    run = lambda argv, now=NOW: cli(argv, kube, adapters=[a], now=now, capsys=capsys)  # noqa: E731
    assert run(["set", "group", "team", "--expires-in", "1h", "--delete-after", "1d", "--cascade-members"])[0] == 0
    assert run(["sweep"], now=at(hours=2))[0] == 0
    assert [rec_of(kube, n)["state"] for n in ("u1", "u2")] == ["deactivated", "deactivated"]
    assert a.members["team"] == []                                     # the live group no longer names them

    rc, out, _ = run(["--dry-run", "extend", "--group", "team", "--with-members", "--weeks", "2", "--reactivate"],
                     now=at(hours=3))
    assert rc == 0 and re.search(r"^u1\s+user", out, re.M) and re.search(r"^u2\s+user", out, re.M), out

    rc, out, _ = run(["sweep"], now=at(days=3))
    assert rc == 0, out
    assert rec_of(kube, "team", "group")["state"] == "deleted"
    assert [rec_of(kube, n)["state"] for n in ("u1", "u2")] == ["deleted", "deleted"]
    assert sorted(a.called("delete")) == ["team", "u1", "u2"]


def test_cascade_member_shared_by_two_expired_groups_is_handled(capsys):
    kube = FakeKube()
    a = RecordingAdapter("openshift", members={"ga": ["u"], "gb": ["u"]})
    for g in ("ga", "gb"):
        assert cli(["set", "group", g, "--expires-in", "1h", "--cascade-members"], kube, adapters=[a],
                   capsys=capsys)[0] == 0
    rc, out, _ = cli(["sweep"], kube, adapters=[a], now=at(hours=2), capsys=capsys)
    assert rc == 0, out
    assert "[1/1] user u: kept (also in managed group gb)" in out       # gb was still active then
    assert "kept (also in managed group ga)" not in out                 # ga was deactivated by then
    assert rec_of(kube, "u")["state"] == "deactivated" and a.called("deactivate") == ["ga", "gb", "u"]


def test_cascade_never_touches_yourself_or_cluster_admins(capsys):
    crb = {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRoleBinding",
           "metadata": {"name": "ocp-admins-ca"}, "roleRef": {"kind": "ClusterRole", "name": "cluster-admin"},
           "subjects": [{"kind": "Group", "name": "ocp-admins"}]}
    kube = FakeKube([group_obj("ocp-admins", ["carol"]), crb], whoami="alice", cluster_admins={"bob", "ocp-admins"})
    a = RecordingAdapter("openshift", members={"team": ["alice", "bob", "carol", "dave"], "team2": ["carol", "erin"]})
    run = lambda argv, **kw: cli(argv, kube, adapters=[a], capsys=capsys, **kw)  # noqa: E731

    # a cluster-admin only through a group is protected (impersonation needs the user's groups)
    rc, out, _ = run(["set", "user", "carol", "--expires-in", "1h"])
    assert rc == 1 and "cluster-admin" in out

    rc, out, _ = run(["set", "group", "team", "--expires-in", "1d", "--cascade-members"])
    assert rc == 0 and all("member %s of group team is protected" % m in out for m in ("alice", "bob", "carol"))
    rc, out, _ = run(["deactivate", "team", "--now"])
    assert rc == 0, out
    assert a.called("deactivate") == ["team", "dave"]
    assert all(rec_of(kube, m) is None for m in ("alice", "bob", "carol"))

    # in the pod there is no whoami / can-i: the cluster-admin bindings still protect carol
    assert run(["set", "group", "team2", "--expires-in", "1h", "--cascade-members"])[0] == 0
    rc, out, _ = run(["sweep", "--mode", "pod"], now=at(hours=2))
    assert rc == 0 and "user carol: skipped (protected: holds cluster-admin)" in out, out
    assert a.called("deactivate")[-2:] == ["team2", "erin"]


def test_scheduled_delete_during_a_pending_deactivation_still_deletes(capsys):
    kube, a = FakeKube(), RecordingAdapter("ocp", fail={"deactivate"})
    assert cli(["set", "user", "bob", "--expires-in", "1h"], kube, adapters=[a], capsys=capsys)[0] == 0
    assert cli(["sweep"], kube, adapters=[a], now=at(hours=2), capsys=capsys)[0] == 3
    assert rec_of(kube, "bob")["state"] == "deactivating"
    rc, out, _ = cli(["delete", "bob", "--yes"], kube, adapters=[a], now=at(hours=2), capsys=capsys)
    assert rc == 0 and "deleted at the next sweep" in out
    a.fail.clear()
    rc, out, _ = cli(["sweep"], kube, adapters=[a], now=at(hours=2, minutes=15), capsys=capsys)
    assert rc == 0, out
    assert rec_of(kube, "bob")["state"] == "deleted" and a.called("delete") == ["bob"]


def test_snapshot_survives_a_failed_save_and_partial_snapshots_are_kept(capsys):
    class SaveFails(RecordingAdapter):
        def deactivate(self, ctx, subject, record):
            ctx.kube.inject_conflicts = tla_store.CONFLICT_RETRIES + 1   # the save right after this fails
            return {"groups": ["g1", "g2"]}

    class HalfDone(RecordingAdapter):
        def deactivate(self, ctx, subject, record):
            raise tla_adapters.AdapterError("api down", partial_snapshot={"roles": ["r1"]})

    kube = FakeKube()
    put(kube, "user", "bob", expires_at=at(minutes=-1))
    rc, _out, _ = cli(["sweep"], kube, adapters=[SaveFails("openshift"), HalfDone("softwarehub")], capsys=capsys)
    r = rec_of(kube, "bob")
    assert rc == 3 and r["state"] == "deactivating"
    assert r["snapshot"] == {"openshift": {"groups": ["g1", "g2"]}, "softwarehub": {"roles": ["r1"]}}
    assert r["pending"] == ["softwarehub"]


def test_forget_force_drops_the_held_login_line(capsys):
    kube = FakeKube()
    r = put(kube, "user", "alice", state="deactivated", lock_login=True)
    ctx = make_ctx(kube)
    key = tla_store.record_cm_name(r)
    tla_store.held_login_put(ctx, key, "alice:$2y$05$hash")
    assert cli(["forget", "alice"], kube, capsys=capsys)[0] == 1          # would lose the way back
    rc, out, _ = cli(["forget", "alice", "--force"], kube, capsys=capsys)
    assert rc == 0 and "held htpasswd line" in out and "$2y$" not in out
    assert rec_of(kube, "alice") is None and tla_store.held_login_get(ctx, key) is None


def test_show_offline_reads_the_local_copy(tmp_path, capsys):
    kube = FakeKube()
    env = {"TLA_LOCAL_MIRROR_DIR": str(tmp_path / "mirror")}
    assert cli(["set", "user", "bob", "--expires-in", "1d"], kube, env=env, capsys=capsys)[0] == 0
    kube.fail[("get", "configmap")] = tla_kube.KubeError("no session")
    kube.fail[("list", "configmap")] = tla_kube.KubeError("no session")
    rc, out, _ = cli(["show", "bob", "--offline"], kube, env=env, capsys=capsys)
    assert rc == 0 and "Subject:      user bob" in out and "State:        active" in out
    assert cli(["show", "nobody", "--offline"], kube, env=env, capsys=capsys)[0] == 1


# ---------------------------------------------------------------------------------------------------------------
# duration verbs (plan §7.1)
# ---------------------------------------------------------------------------------------------------------------
def test_extend_shorten_history_sign_typo_and_past_confirmation(capsys):
    kube = FakeKube()
    put(kube, "user", "g1", expires_at=at(days=10))
    rc, out, _ = cli(["extend", "g1", "--days", "30"], kube, capsys=capsys, env={"TLA_SOURCE_SCRIPT": "extend.sh"})
    assert rc == 0 and "OLD END (UTC)" in out and "+30d" in out and "[1/1] user g1:" in out
    r = rec_of(kube, "g1")
    assert r["expires_at"] == at(days=40)
    h = r["history"][-1]
    assert (h["action"], h["old"], h["new"], h["detail"]["script"]) == ("extend", at(days=10), at(days=40),
                                                                        "extend.sh")
    assert cli(["shorten", "g1", "--by", "5d"], kube, capsys=capsys)[0] == 0
    assert rec_of(kube, "g1")["expires_at"] == at(days=35)
    assert cli(["shorten", "g1", "--by", "-5d"], kube, capsys=capsys)[0] == 0   # shorten takes either sign
    assert rec_of(kube, "g1")["expires_at"] == at(days=30)

    rc, _out, err = cli(["extend", "g1", "--by", "-5d"], kube, capsys=capsys)
    assert rc == 2 and rec_of(kube, "g1")["expires_at"] == at(days=30)

    rc, out, _ = cli(["shorten", "g1", "--days", "31"], kube, capsys=capsys)    # would end in the past
    assert rc == 1 and "add --yes" in out and rec_of(kube, "g1")["expires_at"] == at(days=30)
    assert cli(["shorten", "g1", "--days", "31", "--yes"], kube, capsys=capsys)[0] == 0
    assert rec_of(kube, "g1")["expires_at"] == at(days=-1) and rec_of(kube, "g1")["state"] == "active"

    a = RecordingAdapter()
    put(kube, "user", "g2", expires_at=at(days=1))
    assert cli(["shorten", "g2", "--days", "2", "--yes", "--apply-now"], kube, adapters=[a], capsys=capsys)[0] == 0
    assert rec_of(kube, "g2")["state"] == "deactivated" and a.called("deactivate") == ["g2"]

    assert cli(["extend", "nobody", "--days", "1"], kube, capsys=capsys)[0] == 1     # only set creates records


def test_extend_on_deactivated_moves_deletion_date_and_reactivate(capsys):
    kube, a = FakeKube(), RecordingAdapter()
    put(kube, "user", "d1", state="deactivated", expires_at=at(days=-2), deactivated_at=at(days=-2),
        delete_after="30d", snapshot={"fake": {"removed": ["d1"]}})
    rc, out, _ = cli(["extend", "d1", "--days", "10"], kube, adapters=[a], capsys=capsys)
    r = rec_of(kube, "d1")
    # the deletion date itself is stored (delete_at); the relative delete_after stays as it was
    assert rc == 0 and r["state"] == "deactivated" and r["delete_at"] == at(days=38) and "(deletion)" in out
    assert r["delete_after"] == "30d" and tla.delete_due_at(r) == T0 + timedelta(days=38)
    assert not a.called("reactivate")
    assert cli(["extend", "d1", "--days", "3", "--stage", "expiry"], kube, adapters=[a], capsys=capsys)[0] == 1

    rc, _out, _ = cli(["extend", "d1", "--days", "7", "--reactivate"], kube, adapters=[a], capsys=capsys)
    r = rec_of(kube, "d1")
    assert rc == 0 and r["state"] == "active" and r["expires_at"] == at(days=7) and r["snapshot"] is None
    assert a.called("reactivate") == ["d1"]


def test_set_expiry_creates_and_remove_expiry_keeps_everything(capsys):
    kube = FakeKube()
    assert cli(["set-expiry", "newbie", "--on", "2027-01-15"], kube, capsys=capsys)[0] == 0
    r = rec_of(kube, "newbie")
    assert r["expires_at"] == "2027-01-15T23:59:59Z" and r["state"] == "active"
    assert cli(["set-expiry", "newbie", "--in", "45d", "--on-expiry", "delete"], kube, capsys=capsys)[0] == 0
    r = rec_of(kube, "newbie")
    assert r["expires_at"] == at(days=45) and r["on_expiry"] == "delete"
    assert cli(["set-expiry", "a,b", "--in", "5d"], kube, capsys=capsys)[0] == 1      # creates for one name only

    put(kube, "user", "dd", state="deactivated", deactivated_at=at(days=-1), delete_after="30d")
    assert cli(["remove-expiry", "newbie,dd"], kube, capsys=capsys)[0] == 0
    assert rec_of(kube, "newbie")["expires_at"] is None and rec_of(kube, "newbie")["state"] == "active"
    dd = rec_of(kube, "dd")
    assert dd["delete_after"] is None and dd["state"] == "deactivated"
    rc, out, _ = cli(["list"], kube, capsys=capsys)
    assert rc == 0 and "no expiry" in out and "no deletion" in out


def test_max_duration_and_force(capsys):
    kube = FakeKube()
    put(kube, "user", "m1", expires_at=at(days=10))
    env = {"TLA_MAX_DURATION": "30d"}
    rc, out, _ = cli(["extend", "m1", "--days", "60"], kube, env=env, capsys=capsys)
    assert rc == 1 and "TLA_MAX_DURATION" in out and rec_of(kube, "m1")["expires_at"] == at(days=10)
    assert cli(["extend", "m1", "--days", "60", "--force"], kube, env=env, capsys=capsys)[0] == 0
    assert cli(["set", "user", "m2", "--expires-in", "31d"], kube, env=env, capsys=capsys)[0] == 1
    put(kube, "user", "m3", expires_at=at(days=300))                     # set with --force, or before the cap
    assert cli(["shorten", "m3", "--days", "30"], kube, env=env, capsys=capsys)[0] == 0
    assert rec_of(kube, "m3")["expires_at"] == at(days=270)


def test_selectors_group_members_template_and_filters(capsys):
    kube = FakeKube()
    a = RecordingAdapter(members={"guests": ["g1", "g2", "norecord"]})
    put(kube, "group", "guests", expires_at=at(days=5), source={"template": "cp4d-editor"})
    put(kube, "user", "g1", expires_at=at(days=5), source={"template": "cp4d-editor"})
    put(kube, "user", "g2", expires_at=at(days=20))
    put(kube, "user", "solo", expires_at=at(days=3))
    rc, out, _ = cli(["extend", "--group", "guests", "--with-members", "--weeks", "2"], kube, adapters=[a],
                     capsys=capsys)
    assert rc == 0 and "member norecord of group guests has no record" in out and "[3/3]" in out
    assert [rec_of(kube, n, k)["expires_at"] for n, k in (("guests", "group"), ("g1", "user"), ("g2", "user"))] == \
           [at(days=19), at(days=19), at(days=34)]
    assert rec_of(kube, "solo")["expires_at"] == at(days=3)

    assert cli(["extend", "--template", "cp4d-editor", "--days", "1"], kube, capsys=capsys)[0] == 0
    assert rec_of(kube, "g1")["expires_at"] == at(days=20) and rec_of(kube, "g2")["expires_at"] == at(days=34)

    assert cli(["extend", "--expiring-within", "7d", "--days", "1"], kube, capsys=capsys)[0] == 0
    assert rec_of(kube, "solo")["expires_at"] == at(days=4) and rec_of(kube, "g1")["expires_at"] == at(days=20)

    assert cli(["extend", "--all", "--days", "1"], kube, capsys=capsys)[0] == 1          # --all alone asks
    put(kube, "group", "solo", expires_at=at(days=3))
    rc, out, _ = cli(["extend", "solo", "--days", "1"], kube, capsys=capsys)
    assert rc == 2 and "--user or --group" in out
    assert cli(["extend", "solo", "--user", "--days", "1"], kube, capsys=capsys)[0] == 0


def test_dry_run_changes_nothing(capsys):
    kube, a = FakeKube(), RecordingAdapter()
    put(kube, "user", "x", expires_at=at(minutes=-5))
    a.active.add("x")
    before = len(kube.writes())
    rc, out, _ = cli(["--dry-run", "extend", "x", "--days", "3"], kube, adapters=[a], capsys=capsys)
    assert rc == 0 and "NEW END" in out and "[DRY-RUN] nothing changed" in out
    rc, out, _ = cli(["sweep", "--dry-run"], kube, adapters=[a], capsys=capsys)
    assert rc == 0 and a.called("deactivate") == ["x"] and "x" in a.active
    assert len(kube.writes()) == before and rec_of(kube, "x")["state"] == "active"


# ---------------------------------------------------------------------------------------------------------------
# protection, pod mode, guard
# ---------------------------------------------------------------------------------------------------------------
def test_protected_subjects(capsys):
    kube = FakeKube(whoami="me", cluster_admins={"boss", "admins-group"})
    env = {"CPD_USERNAME": "cpd-super"}
    for name in ("kubeadmin", "cpadmin", "cpd-super", "boss"):
        rc, out, _ = cli(["set", "user", name, "--expires-in", "1d"], kube, env=env, capsys=capsys)
        assert rc == 1 and "protected" in out, name
    assert cli(["set", "group", "admins-group", "--expires-in", "1d"], kube, capsys=capsys)[0] == 1
    for name in ("system:admin", "me"):                                    # never, even with --force
        assert cli(["set", "user", name, "--expires-in", "1d", "--force"], kube, capsys=capsys)[0] == 1
    assert cli(["set", "user", "boss", "--expires-in", "1d", "--force"], kube, capsys=capsys)[0] == 0
    assert rec_of(kube, "boss")["forced"] is True

    put(kube, "user", "cpadmin", expires_at=at(hours=-1))                  # a record made by hand
    a = RecordingAdapter()
    rc, out, _ = cli(["sweep"], kube, adapters=[a], env=env, capsys=capsys)
    assert rc == 3 and "protected" in out and "cpadmin" not in a.called("deactivate")


def test_pod_mode_only_sweeps_and_never_reactivates(capsys):
    kube, a = FakeKube(), RecordingAdapter()
    put(kube, "user", "p1", expires_at=at(hours=-1))
    rc, out, _ = cli(["--mode", "pod", "extend", "p1", "--days", "1"], kube, adapters=[a], capsys=capsys)
    assert rc == 2 and "only sweep" in out
    assert cli(["--mode", "pod", "reactivate", "p1"], kube, adapters=[a], capsys=capsys)[0] == 2
    assert cli(["sweep", "--mode", "pod"], kube, adapters=[a], capsys=capsys)[0] == 0
    r = rec_of(kube, "p1")
    assert r["state"] == "deactivated" and r["history"][-1]["by"].startswith("pod:")
    ctx = make_ctx(kube, adapters=[a], mode="pod")
    with pytest.raises(tla_adapters.LocalOnly):
        tla.reactivate_record(ctx, "user", "p1", new_expires=None)
    with pytest.raises(tla_adapters.LocalOnly):
        a.reactivate(ctx, {"kind": "user", "name": "p1"}, {}, r)
    assert not a.called("reactivate")


def test_reactivate_needs_new_date_when_past(capsys):
    kube, a = FakeKube(), RecordingAdapter()
    put(kube, "user", "r1", state="deactivated", expires_at=at(days=-1), deactivated_at=at(days=-1),
        snapshot={"fake": {}})
    rc, out, _ = cli(["reactivate", "r1"], kube, adapters=[a], capsys=capsys)
    assert rc == 1 and "--expires-in" in out
    assert cli(["reactivate", "r1", "--expires-in", "7d"], kube, adapters=[a], capsys=capsys)[0] == 0
    assert rec_of(kube, "r1")["state"] == "active" and rec_of(kube, "r1")["expires_at"] == at(days=7)


def test_guard_json_for_shell_hooks(capsys):
    kube = FakeKube()
    put(kube, "user", "act", expires_at=at(days=1))
    put(kube, "user", "off", state="deactivated")
    put(kube, "user", "locked", state="deactivated", lock_login=True)
    put(kube, "user", "gone", state="deleted")
    rc, out, err = cli(["guard", "--names", "act,off", "--names", "locked,gone,new", "--json"], kube, capsys=capsys)
    assert rc == 0 and err == ""
    assert json.loads(out) == {"act": "active", "off": "deactivated", "locked": "deactivated_locked",
                               "gone": "deleted", "new": "none"}
    put(kube, "user", "going", state="deleting", pending=["softwarehub"])
    put(kube, "group", "going", state="deleting", pending=["softwarehub"])
    rc, out, _ = cli(["guard", "--names", "going", "--json"], kube, capsys=capsys)
    assert json.loads(out) == {"going": "deleted"}                         # hooks skip the user
    rc, out, _ = cli(["guard", "--kind", "group", "--names", "going"], kube, capsys=capsys)
    assert out == "going deactivated\n"   # not "deleted": a hook would recreate it and the sweep delete it again
    kube.fail[("list", "configmap")] = tla_kube.KubeError("forbidden")
    rc, out, _ = cli(["guard", "--names", "act", "--json"], kube, capsys=capsys)
    assert rc == 0 and json.loads(out) == {"act": "unknown"}


# ---------------------------------------------------------------------------------------------------------------
# registry, Software Hub client, real Kube on a fake oc
# ---------------------------------------------------------------------------------------------------------------
def test_registry_skips_missing_modules_and_reports_broken_ones(tmp_path, monkeypatch):
    (tmp_path / "tla_test_good.py").write_text(textwrap.dedent("""
        import tla_adapters
        class A(tla_adapters.Adapter):
            name = "good"
        ADAPTERS = [A()]
    """))
    (tmp_path / "tla_test_broken.py").write_text("import not_a_real_module_xyz\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.setattr(tla_adapters, "REGISTRY_ERRORS", {})
    got = tla_adapters.load_adapters(("tla_test_missing", "tla_test_good", "tla_test_broken"))
    assert [a.name for a in got] == ["good"]
    assert list(tla_adapters.REGISTRY_ERRORS) == ["tla_test_broken"]


def test_swh_client_sign_in_retry_dry_run_and_factory():
    fake = FakeSwh(users={"alice": {"current_account_status": "enabled"}})
    logs = []
    c = fake.client(log=lambda lvl, msg: logs.append(msg))
    assert c.request("GET", "/usermgmt/v1/user/alice")[0] == 200
    fake.expire_next_token = True
    assert c.request("GET", "/usermgmt/v1/user/alice")[0] == 200       # re-signs once on 401
    assert [r[1] for r in fake.requests].count("/icp4d-api/v1/authorize") == 2
    dry = fake.client(dry_run=True, log=lambda lvl, msg: logs.append(msg))
    body = {"username": "alice", "user_roles": [], "current_account_status": "disabled", "password": "pw"}
    assert dry.request("PUT", "/usermgmt/v1/user/alice?add_roles=true", body) == (200, {"dry_run": True})
    assert fake.users["alice"]["current_account_status"] == "enabled"
    assert "secret-pw" not in repr(c) and not any("pw\"" in m or "secret-pw" in m for m in logs)
    fake.down = True
    with pytest.raises(tla_swh.SwhError):
        fake.client().request("GET", "/usermgmt/v1/user/alice")

    kube = FakeKube([{"apiVersion": "v1", "kind": "Secret", "metadata": {"name": tla_swh.SECRET_NAME,
                                                                         "namespace": "cpd"},
                      "data": {"admin_username": "YWRtaW4=", "admin_password": "cHc="}}])
    ctx = make_ctx(kube, env={"PROJECT_CPD_INST_OPERANDS": "cpd"}, mode="pod")
    ctx.swh = tla_adapters._UNSET
    client = ctx.swh
    assert client.base_url == "https://ibm-nginx-svc.cpd.svc:443" and client.username == "admin"
    assert tla_swh.make_swh_client(make_ctx(FakeKube())) is None


def test_real_kube_on_fake_oc(tmp_path):
    oc = tmp_path / "oc"
    oc.write_text(textwrap.dedent("""\
        #!/bin/sh
        case "$1" in
          get) exit 0 ;;
          replace) cat >/dev/null; echo 'Error from server (Conflict): the object has been modified' >&2; exit 1 ;;
          create) cat >/dev/null; echo 'Error from server (AlreadyExists): configmaps "x" already exists' >&2; exit 1;;
          auth) echo no; exit 1 ;;
          whoami) echo kube:admin ;;
          delete) echo "error: the server doesn't have a resource type \"validatingadmissionpolicybinding\"" >&2; exit 1;;
        esac
    """))
    oc.chmod(0o755)
    k = tla_kube.Kube(oc=str(oc))
    cm = {"apiVersion": "v1", "kind": "ConfigMap", "metadata": {"name": "x", "namespace": "n"}}
    assert k.get("configmap", "x", "n") is None
    with pytest.raises(tla_kube.Conflict):
        k.replace(cm)
    with pytest.raises(tla_kube.AlreadyExists):
        k.create(cm)
    assert k.can_i("*", "*", as_user="bob") is False and k.whoami() == "kube:admin"
    assert k.delete("validatingadmissionpolicybinding", "g-no-secret-workloads") is False   # API not served


# ---------------------------------------------------------------------------------------------------------------
# Python 3.9 (the in-cluster openshift/cli image)
# ---------------------------------------------------------------------------------------------------------------
ENGINE_FILES = sorted(ENGINE_DIR.glob("*.py"))


def _py39_problems(path):
    src = path.read_text()
    tree = ast.parse(src, filename=str(path))
    future = any(isinstance(n, ast.ImportFrom) and n.module == "__future__" and
                 any(a.name == "annotations" for a in n.names) for n in tree.body)
    annotations = set()
    for node in ast.walk(tree):
        for ann in ([getattr(node, "returns", None), getattr(node, "annotation", None)]):
            if ann is not None:
                annotations.update(id(n) for n in ast.walk(ann))
    problems = []
    for node in ast.walk(tree):
        if type(node).__name__ in ("Match", "TryStar", "TypeAlias"):
            problems.append("%s:%d %s statement" % (path.name, node.lineno, type(node).__name__))
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
            if id(node) in annotations and not future:
                problems.append("%s:%d X | Y annotation without __future__ annotations" % (path.name, node.lineno))
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) in ("isinstance", "issubclass"):
            if any(isinstance(arg, ast.BinOp) and isinstance(arg.op, ast.BitOr) for arg in node.args[1:]):
                problems.append("%s:%d isinstance(x, A | B)" % (path.name, node.lineno))
    if not future:
        problems.append("%s: missing 'from __future__ import annotations'" % path.name)
    return problems


def test_engine_files_use_python39_syntax_only(tmp_path):
    assert {p.name for p in ENGINE_FILES} >= {"tla.py", "tla_time.py", "tla_kube.py", "tla_store.py", "tla_swh.py",
                                             "tla_adapters.py"}
    problems = [p for f in ENGINE_FILES for p in _py39_problems(f)]
    assert problems == []
    for f in ENGINE_FILES:
        compile(f.read_text(), str(f), "exec")


def _system_py39():
    for cand in ("/usr/bin/python3", shutil.which("python3.9"), shutil.which("python3")):
        if not cand or not os.path.exists(cand) or os.path.realpath(cand) == os.path.realpath(sys.executable):
            continue
        out = subprocess.run([cand, "-c", "import sys; print(sys.version_info[:2] >= (3, 9))"],
                             capture_output=True, text=True)
        if out.stdout.strip() == "True":
            return cand
    return None


def test_engine_runs_under_system_python39(tmp_path):
    py = _system_py39()
    if py is None:
        pytest.skip("no separate system python3 >= 3.9")
    files = ", ".join(repr(str(f)) for f in ENGINE_FILES)
    rc = subprocess.run([py, "-I", "-c", "import py_compile, sys\nfor f in [%s]:\n    py_compile.compile(f, "
                         "cfile=%r + '/x.pyc', doraise=True)" % (files, str(tmp_path))],
                        capture_output=True, text=True)
    assert rc.returncode == 0, rc.stderr
    assert subprocess.run([py, "-I", str(ENGINE_DIR / "tla.py"), "--help"], capture_output=True,
                          text=True).returncode == 0
    script = tmp_path / "scenario.py"
    script.write_text(textwrap.dedent("""
        import sys
        sys.path.insert(0, %r)
        import tla, tla_adapters, tla_kube
        class A(tla_adapters.Adapter):
            name = "ocp"
            def deactivate(self, ctx, subject, record):
                return {"done": subject["name"]}
        kube = tla_kube.FakeKube()
        env = {"TLA_TZ": "UTC"}
        n = ["--now-override", "2026-12-01T00:00:00Z"]
        assert tla.main(n + ["set", "user", "u", "--expires-on", "2026-12-01"], kube=kube, env=env, adapters=[A()]) == 0
        assert tla.main(["--now-override", "2026-12-02T00:00:00Z", "sweep"], kube=kube, env=env, adapters=[A()]) == 0
        assert tla.main(n + ["guard", "--names", "u", "--json"], kube=kube, env=env, adapters=[A()]) == 0
        import tla_time
        assert tla_time.iso(tla_time.parse_end("2026-12-31T18:00+0100", None)) == "2026-12-31T17:00:00Z"
    """ % str(ENGINE_DIR)))
    out = subprocess.run([py, "-I", str(script)], capture_output=True, text=True, env={"PATH": "/usr/bin:/bin"})
    assert out.returncode == 0, out.stdout + out.stderr
    assert '{"u": "deactivated"}' in out.stdout


# ---------------------------------------------------------------------------------------------------------------
# live-test fixes (itz-ds5ios round 2)
# ---------------------------------------------------------------------------------------------------------------
def test_durations_shown_to_people_use_at_most_two_units(capsys):
    h = tla_time.format_human
    assert h(timedelta(seconds=1849565), signed=True) == "+21d 9h"       # 21d 9h 46m 5s
    assert h(timedelta(seconds=-3582), signed=True) == "-59m 42s"
    assert h(timedelta(seconds=-3565), signed=True) == "-59m 25s"
    assert (h(timedelta(days=30), signed=True), h(timedelta(days=-5), signed=True), h(timedelta(hours=-1))) == \
           ("+30d", "-5d", "-1h")
    assert (h(timedelta(hours=36)), h(timedelta(minutes=90)), h(timedelta(days=21, minutes=46))) == \
           ("1d 12h", "1h 30m", "21d")
    assert tla_time.human_duration_text("1849565s") == "21d 9h" and tla_time.human_duration_text("30d") == "30d"

    kube = FakeKube()
    put(kube, "user", "u1", expires_at=at(days=10))
    put(kube, "user", "u2", expires_at=at(days=10), delete_after="1849565s")
    put(kube, "user", "d1", state="deactivated", deactivated_at=at(days=-1), delete_after="30d")
    raw = re.compile(r"[+-]?\d{3,}s\b")
    rc, out, _ = cli(["set-expiry", "u1", "--on", at(days=31, hours=9, minutes=46, seconds=5)], kube, capsys=capsys)
    assert rc == 0 and "+21d 9h" in out and not raw.search(out), out
    rc, out, _ = cli(["shorten", "u1", "--by", "3582s"], kube, capsys=capsys)
    assert rc == 0 and "-59m 42s" in out and "[1/1] user u1: access end" in out and not raw.search(out), out
    rc, out, _ = cli(["shorten", "d1", "--by", "3565s"], kube, capsys=capsys)
    assert rc == 0 and "-59m 25s (deletion)" in out and not raw.search(out), out
    rc, out, _ = cli(["list"], kube, capsys=capsys)
    assert "deactivate (delete +21d 9h)" in out and not raw.search(out), out


def test_set_expiry_stage_expiry_or_delete(capsys):
    kube = FakeKube()
    put(kube, "user", "a1", expires_at=at(days=10), delete_after="30d")
    put(kube, "user", "a2", expires_at=at(days=10), on_expiry="delete")
    put(kube, "user", "a3")                                                  # no expiry
    put(kube, "user", "d1", state="deactivated", expires_at=at(days=-1), deactivated_at=at(days=-1),
        delete_after="30d")
    run = lambda argv: cli(argv, kube, capsys=capsys)  # noqa: E731

    # active + --stage delete: the deletion date, kept relative to the end date
    rc, out, _ = run(["set-expiry", "a1", "--stage", "delete", "--in", "45d"])
    r = rec_of(kube, "a1")
    assert rc == 0 and r["expires_at"] == at(days=10) and r["delete_after"] == "35d" and r["delete_at"] is None
    assert "+5d (deletion)" in out and "deactivate (delete +35d)" in out, out
    assert run(["set-expiry", "a1", "--stage", "delete", "--in", "5d"])[0] == 1           # before the end date
    rc, out, _ = run(["set-expiry", "a2", "--stage", "delete", "--in", "20d"])
    assert rc == 1 and "on expiry: delete" in out
    assert run(["set-expiry", "a2", "--stage", "delete", "--in", "20d", "--on-expiry", "deactivate"])[0] == 0
    assert rec_of(kube, "a2")["delete_after"] == "10d" and rec_of(kube, "a2")["on_expiry"] == "deactivate"
    assert run(["set-expiry", "a3", "--stage", "delete", "--in", "20d"])[0] == 1            # no end date
    # active + --stage expiry: same as the default
    assert run(["set-expiry", "a1", "--stage", "expiry", "--in", "12d"])[0] == 0
    assert rec_of(kube, "a1")["expires_at"] == at(days=12)

    # deactivated: the default moves the deletion date; --stage expiry is refused (reactivate gives a new end)
    rc, out, _ = run(["set-expiry", "d1", "--stage", "expiry", "--in", "5d"])
    assert rc == 1 and "reactivate d1" in out and rec_of(kube, "d1")["state"] == "deactivated"
    assert run(["set-expiry", "d1", "--stage", "delete", "--in", "5d"])[0] == 0
    assert rec_of(kube, "d1")["delete_at"] == at(days=5)

    assert run(["set-expiry", "a1", "--stage", "delete"])[0] == 2                          # needs a date
    assert run(["set-expiry", "d1", "--stage", "delete", "--in", "5d", "--delete-after", "3d"])[0] == 2
    rc, out, _ = run(["set-expiry", "nobody", "--stage", "delete", "--in", "5d"])
    assert rc == 1 and rec_of(kube, "nobody") is None


def test_deletion_date_reads_the_same_in_list_show_and_tables(capsys):
    kube = FakeKube()
    put(kube, "user", "d1", state="deactivated", expires_at=at(days=-1), deactivated_at=at(days=-1),
        delete_after="30d")
    put(kube, "user", "a1", expires_at=at(days=3), delete_after="2w")
    run = lambda argv, now=NOW: cli(argv, kube, capsys=capsys, now=now)  # noqa: E731

    rc, out, _ = run(["list"])
    assert re.search(r"^d1 .*delete 2026-12-30 12:00", out, re.M) and "deactivate (delete +14d)" in out, out
    # moving the deletion date to "a minute from now" no longer reads as "deactivate (delete +35s)"
    rc, out, _ = run(["set-expiry", "d1", "--on", "2026-12-01 12:01", "--yes"])
    r = rec_of(kube, "d1")
    assert rc == 0 and r["delete_at"] == "2026-12-01T12:01:00Z" and r["delete_after"] == "30d"
    assert re.search(r"^d1 .*delete 2026-12-01 12:01$", out, re.M) and "(delete +" not in out, out
    rc, out, _ = run(["list"])
    assert re.search(r"^d1 .*delete 2026-12-01 12:01", out, re.M), out
    rc, out, _ = run(["show", "d1"])
    assert "Deletes:      2026-12-01 12:01" in out and "On expiry:    delete 2026-12-01 12:01" in out, out
    rc, out, _ = run(["show", "a1"])
    assert "On expiry:    deactivate (delete +14d)" in out

    # sweep: due by delete_at
    a = RecordingAdapter()
    assert cli(["sweep"], kube, adapters=[a], now=at(seconds=30), capsys=capsys)[0] == 0
    assert rec_of(kube, "d1")["state"] == "deactivated"
    assert cli(["sweep"], kube, adapters=[a], now=at(minutes=1), capsys=capsys)[0] == 0
    assert rec_of(kube, "d1")["state"] == "deleted" and a.called("delete") == ["d1"]

    # remove-expiry drops both forms; --delete-after (the relative setting) replaces a date set directly
    put(kube, "user", "d2", state="deactivated", deactivated_at=at(days=-1), delete_at=at(days=4))
    assert run(["set-expiry", "d2", "--delete-after", "10d"])[0] == 0
    r = rec_of(kube, "d2")
    assert r["delete_at"] is None and r["delete_after"] == "10d" and tla.delete_due_at(r) == T0 + timedelta(days=9)
    assert run(["remove-expiry", "d2"])[0] == 0
    rc, out, _ = run(["list"])
    assert re.search(r"^d2 .*no deletion\s+-\s+no deletion", out, re.M), out

    # delete (scheduled) on a deactivated subject sets the date, and reactivate clears it
    put(kube, "user", "d3", state="deactivated", deactivated_at=at(days=-1), snapshot={"fake": {}})
    assert run(["delete", "d3", "--yes"])[0] == 0
    assert rec_of(kube, "d3")["delete_at"] == NOW
    put(kube, "user", "d4", state="deactivated", deactivated_at=at(days=-1), delete_at=at(days=4),
        snapshot={"fake": {}})
    assert run(["reactivate", "d4", "--expires-in", "3d"])[0] == 0
    r = rec_of(kube, "d4")
    assert r["state"] == "active" and r["delete_at"] is None and r["deactivated_via"] is None


def test_records_without_the_new_fields_still_work(capsys):
    kube = FakeKube()
    for name, d_at in (("old1", at(days=-31)), ("old2", at(days=-29))):
        r = tla_store.new_record("user", name, T0, "local:test")
        r.update(state="deactivated", deactivated_at=d_at, delete_after="30d")
        for k in ("delete_at", "deactivated_via"):
            del r[k]
        kube.create(tla_store.to_configmap(r, "time-limited-access"))
    rc, out, _ = cli(["list"], kube, capsys=capsys)
    assert rc == 0 and "delete 2026-12-02 12:00" in out, out
    assert cli(["sweep"], kube, capsys=capsys)[0] == 0
    assert rec_of(kube, "old1")["state"] == "deleted" and rec_of(kube, "old2")["state"] == "deactivated"
    assert tla.delete_due_at(rec_of(kube, "old2")) == T0 + timedelta(days=1)


def test_reactivate_group_with_members_brings_back_what_its_cascade_deactivated(capsys):
    kube = FakeKube()
    a = GroupDroppingAdapter("fake", members={"team": ["u1", "u2"], "other": ["x1"]})
    run = lambda argv, now=NOW: cli(argv, kube, adapters=[a], now=now, capsys=capsys)  # noqa: E731
    assert run(["set", "user", "u2", "--expires-in", "30d"])[0] == 0                 # u2 has its own end date
    assert run(["set", "group", "team", "--expires-in", "1h", "--cascade-members"])[0] == 0
    assert run(["set", "user", "solo", "--expires-in", "1h"])[0] == 0                  # deactivated by itself
    put(kube, "user", "x1", state="deactivated", deactivated_at=at(hours=-1), snapshot={"fake": {}},
        source={"script": "cascade:other"})                                            # another group's cascade
    assert run(["sweep"], now=at(hours=2))[0] == 0
    assert [rec_of(kube, n)["state"] for n in ("u1", "u2", "solo")] == ["deactivated"] * 3
    assert [rec_of(kube, n)["deactivated_via"] for n in ("u1", "u2", "solo")] == ["cascade:team", "cascade:team",
                                                                                  "self"]

    # without --with-members: the group only, plus the exact command for the members
    rc, out, _ = run(["reactivate", "team", "--expires-in", "7d"], now=at(hours=3))
    assert rc == 0 and rec_of(kube, "team", "group")["state"] == "active"
    assert "2 member(s) are still deactivated by its cascade: u1, u2" in out, out
    assert "manage_time_limited_access.sh reactivate team --kind group --with-members" in out
    assert [rec_of(kube, n)["state"] for n in ("u1", "u2")] == ["deactivated", "deactivated"]

    # the command it printed works on the (now active) group
    rc, out, _ = run(["reactivate", "team", "--kind", "group", "--with-members"], now=at(hours=3))
    assert rc == 0 and "[1/2] user u1: reactivated" in out and "[2/2] user u2: reactivated" in out, out
    u1, u2 = rec_of(kube, "u1"), rec_of(kube, "u2")
    assert u1["state"] == u2["state"] == "active"
    assert u1["expires_at"] == at(hours=3, days=7)                  # the group's new end date
    assert u2["expires_at"] == at(days=30)                          # its own, still ahead
    assert rec_of(kube, "solo")["state"] == "deactivated" and rec_of(kube, "x1")["state"] == "deactivated"
    assert sorted(a.called("reactivate")) == ["team", "u1", "u2"]

    # in one go, with a record from before deactivated_via existed (source.script cascade:<group>)
    put(kube, "group", "other", state="deactivated", deactivated_at=at(hours=-1), snapshot={"fake": {}},
        expires_at=at(hours=-1))
    rc, out, _ = run(["reactivate", "other", "--with-members", "--no-expiry"], now=at(hours=3))
    assert rc == 0 and "[1/1] user x1: reactivated, ends never" in out, out
    assert rec_of(kube, "x1")["state"] == "active" and rec_of(kube, "x1")["expires_at"] is None
    assert run(["reactivate", "solo", "--with-members"], now=at(hours=3))[0] == 2      # a user has no members


def _ocp_cluster_with_group_and_two_members():
    def rb(name, ns, subjects, kind="RoleBinding", role="edit"):
        md = {"name": name} if kind == "ClusterRoleBinding" else {"name": name, "namespace": ns}
        return {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": kind, "metadata": md,
                "roleRef": {"kind": "ClusterRole", "name": role}, "subjects": subjects}
    objs = [group_obj("team", ["u1", "u2"]), group_obj("ocp-admins", ["carol"]),
            rb("ca", None, [{"kind": "Group", "name": "ocp-admins"}], kind="ClusterRoleBinding", role="cluster-admin")]
    objs += [{"apiVersion": "user.openshift.io/v1", "kind": "User", "metadata": {"name": u}} for u in ("u1", "u2")]
    for i in range(30):
        objs.append(rb("rb%d" % i, "ns%d" % i, [{"kind": "Group", "name": "team"}] if i < 3 else
                       [{"kind": "User", "name": "someone"}]))
    objs.append(rb("u1-direct", "ns0", [{"kind": "User", "name": "u1"}]))
    return FakeKube(objs)


@pytest.mark.parametrize("mode", ["pod", "local"])
def test_cascade_sweep_lists_each_cluster_wide_kind_once(mode, capsys):
    import collections
    import tla_openshift
    kube = _ocp_cluster_with_group_and_two_members()
    adapters = [tla_openshift.OpenShiftAdapter()]
    assert cli(["set", "group", "team", "--expires-in", "1h", "--cascade-members"], kube, adapters=adapters,
               capsys=capsys)[0] == 0
    kube.calls.clear()
    rc, out, _ = cli(["sweep", "--mode", mode], kube, adapters=adapters, now=at(hours=2), capsys=capsys)
    assert rc == 0, out
    calls = list(kube.calls)
    assert [rec_of(kube, n)["state"] for n in ("u1", "u2")] == ["deactivated", "deactivated"]
    lists = collections.Counter(c[1] for c in calls if c[0] == "list")
    # OAuth access tokens are listed again before each token deletion on purpose (the openshift adapter: a session
    # started during a long sweep must end too), so they are not part of the "once per run" rule.
    tokens = lists.pop(tla_kube.normalize_kind("oauthaccesstoken"), 0)
    assert tokens <= 3, tokens
    # before the fix: 9 lists (groups and ClusterRoleBindings twice); configmap: the sweep's records + one read of
    # every record for the group's member list and the cascade's look at the other group records. The group's own
    # cluster-admin check (also in the pod) shares the openshift adapter's lists.
    assert all(n == 1 for k, n in lists.items() if k != "configmap"), lists
    assert lists["configmap"] <= 2 and sum(lists.values()) <= 7, lists
    # record saves reuse the resourceVersion of their own last write instead of reading the record again
    assert [c[1] for c in calls if c[0] == "get"].count("configmap") <= 5


def test_cluster_admin_check_lists_once_per_cascade_and_again_after_adapter_writes(capsys):
    import collections
    crb = {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRoleBinding", "metadata": {"name": "ca"},
           "roleRef": {"kind": "ClusterRole", "name": "cluster-admin"},
           "subjects": [{"kind": "Group", "name": "ocp-admins"}]}
    kube = FakeKube([group_obj("ocp-admins", ["carol"]), crb])
    a = RecordingAdapter("fake", members={"team": ["u1", "u2", "u3", "carol"]})
    assert cli(["set", "group", "team", "--expires-in", "1h", "--cascade-members"], kube, adapters=[a],
               capsys=capsys)[0] == 0
    kube.calls.clear()
    rc, out, _ = cli(["sweep", "--mode", "pod"], kube, adapters=[a], now=at(hours=2), capsys=capsys)
    assert rc == 0 and "user carol: skipped (protected: holds cluster-admin)" in out, out
    lists = collections.Counter(c[1] for c in kube.calls if c[0] == "list")
    # ClusterRoleBindings: once for the group's own check before its adapters run, once for the cascade after them
    # (adapter actions drop the engine's lists; without the openshift adapter there is no shared list to reuse)
    assert lists[tla_kube.normalize_kind("group")] == 1 and lists[tla_kube.normalize_kind("clusterrolebinding")] == 2

    # the cache lives in ctx.cache and an adapter action drops it (the next check reads again)
    ctx = make_ctx(kube, mode="pod")
    n_lists = lambda: sum(1 for c in kube.calls if c[0] == "list")  # noqa: E731
    before = n_lists()
    assert tla.admin_by_bindings(ctx, "user", "carol") and tla.admin_by_bindings(ctx, "user", "carol")
    assert n_lists() == before + 2 and set(ctx.cache) >= set(tla.CORE_CACHE.values())
    kube.replace(dict(kube.objects("group")[0], users=[]))                       # carol leaves ocp-admins
    tla.forget_cluster_lists(ctx)
    assert not tla.admin_by_bindings(ctx, "user", "carol") and n_lists() == before + 4


# ---------------------------------------------------------------------------------------------------------------
# round-2 regressions
# ---------------------------------------------------------------------------------------------------------------
class GroupSnapshotAdapter(GroupDroppingAdapter):
    """Like the openshift adapter: a user's snapshot names the groups their deactivation took them out of."""

    def deactivate(self, ctx, subject, record):
        groups = sorted(g for g, users in self.members.items() if subject["name"] in users)
        GroupDroppingAdapter.deactivate(self, ctx, subject, record)
        return {"groups": groups} if subject["kind"] == "user" else {"removed": [subject["name"]]}


def test_cascade_ignores_members_who_left_the_group_after_set(capsys):
    kube = FakeKube()
    a = GroupSnapshotAdapter("openshift", members={"team": ["alice", "bob"], "perm": []})
    run = lambda argv, now=NOW: cli(argv, kube, adapters=[a], now=now, capsys=capsys)  # noqa: E731
    assert run(["set", "group", "team", "--expires-in", "1d", "--on-expiry", "delete", "--cascade-members"])[0] == 0
    assert run(["set", "user", "bob", "--expires-in", "30d"])[0] == 0
    assert rec_of(kube, "team", "group")["access"]["openshift"]["members"] == ["alice", "bob"]
    a.members["team"].remove("bob")                          # an admin moves bob out of team on purpose
    a.members["perm"].append("bob")

    rc, out, _ = run(["--dry-run", "extend", "--group", "team", "--with-members", "--days", "1"], now=at(hours=1))
    assert rc == 0 and not re.search(r"^bob\s", out, re.M), out           # --with-members no longer picks bob

    rc, out, _ = run(["sweep"], now=at(days=2))
    assert rc == 0, out
    assert rec_of(kube, "team", "group")["cascade"]["members"] == ["alice"]
    assert sorted(a.called("delete")) == ["alice", "team"] and "bob" not in a.called("deactivate")
    assert rec_of(kube, "bob")["state"] == "active" and rec_of(kube, "alice")["state"] == "deleted"


def test_cascade_keeps_a_deactivated_member_of_another_active_group(capsys):
    kube = FakeKube()
    a = GroupSnapshotAdapter("openshift", members={"g1": ["alice"], "g2": ["alice"]})
    run = lambda argv, now=NOW: cli(argv, kube, adapters=[a], now=now, capsys=capsys)  # noqa: E731
    assert run(["set", "group", "g1", "--expires-in", "3h", "--on-expiry", "delete", "--cascade-members"])[0] == 0
    assert run(["set", "group", "g2", "--expires-in", "30d"])[0] == 0
    assert run(["set", "user", "alice", "--expires-in", "1h"])[0] == 0
    assert run(["sweep"], now=at(hours=2))[0] == 0
    alice = rec_of(kube, "alice")
    assert alice["state"] == "deactivated" and alice["snapshot"]["openshift"]["groups"] == ["g1", "g2"]
    assert a.members == {"g1": [], "g2": []}

    rc, out, _ = run(["sweep"], now=at(hours=4))
    assert rc == 0, out
    assert "user alice: kept (also in managed group g2)" in out
    assert rec_of(kube, "alice")["state"] == "deactivated" and a.called("delete") == ["g1"]


def test_cascade_deactivation_keeps_the_members_own_deletion(capsys):
    kube = FakeKube()
    a = GroupDroppingAdapter("openshift", members={"team": ["u1", "u2"]})
    run = lambda argv, now=NOW: cli(argv, kube, adapters=[a], now=now, capsys=capsys)  # noqa: E731
    assert run(["set", "user", "u1", "--expires-in", "3h", "--on-expiry", "delete"])[0] == 0
    assert run(["set", "user", "u2", "--expires-in", "90m", "--on-expiry", "delete"])[0] == 0
    assert run(["set", "group", "team", "--expires-in", "1h", "--cascade-members"])[0] == 0

    rc, out, _ = run(["sweep"], now=at(hours=1))
    assert rc == 0, out
    u1 = rec_of(kube, "u1")
    assert u1["state"] == "deactivated" and u1["deactivated_via"] == "cascade:team"
    assert u1["delete_at"] == u1["expires_at"] == at(hours=3)
    assert tla.describe_action(u1, tla_time.resolve_tz("UTC")).startswith("delete 2026-12-01")
    rc, out, _ = run(["show", "u1"], now=at(hours=1))
    assert "no deletion" not in out

    # u2's own end date passes while it is cascade-deactivated: the same sweep finishes the delete
    rc, out, _ = run(["sweep"], now=at(hours=2))
    assert rc == 0, out
    assert rec_of(kube, "u2")["state"] == "deleted" and rec_of(kube, "u1")["state"] == "deactivated"
    rc, out, _ = run(["sweep"], now=at(hours=3, minutes=5))
    assert rc == 0, out
    assert rec_of(kube, "u1")["state"] == "deleted" and sorted(a.called("delete")) == ["u1", "u2"]

    # a cascade on a member whose own end date has already passed deletes it in the same call
    kube2 = FakeKube()
    b = GroupDroppingAdapter("openshift", members={"crew": ["u3"]})
    put(kube2, "user", "u3", expires_at=at(minutes=-5), on_expiry="delete")
    put(kube2, "group", "crew", expires_at=at(minutes=-10), cascade_members=True)
    rc, out, _ = cli(["deactivate", "crew", "--now"], kube2, adapters=[b], capsys=capsys)
    assert rc == 0, out
    assert rec_of(kube2, "u3")["state"] == "deleted" and b.called("delete") == ["u3"]


def test_deactivate_refuses_a_record_that_is_being_deleted(capsys):
    kube, a = FakeKube(), RecordingAdapter("ocp")
    put(kube, "user", "bob", state="deleting", pending=["ocp"], expires_at=at(hours=-1), on_expiry="delete")
    for argv in (["deactivate", "bob", "--now"], ["deactivate", "bob"]):
        rc, out, _ = cli(argv, kube, adapters=[a], capsys=capsys)
        assert rc == 1 and "being deleted" in out and "can't stop a delete" in out, out
    r = rec_of(kube, "bob")
    assert r["state"] == "deleting" and r["on_expiry"] == "delete" and r["expires_at"] == at(hours=-1)
    assert not a.calls and r["history"] == []


def _carol_cluster_admin_via_group():
    crb = {"apiVersion": "rbac.authorization.k8s.io/v1", "kind": "ClusterRoleBinding", "metadata": {"name": "ca"},
           "roleRef": {"kind": "ClusterRole", "name": "cluster-admin"},
           "subjects": [{"kind": "Group", "name": "ocp-admins"}]}
    return FakeKube([group_obj("ocp-admins", ["carol"]), crb])


def test_sweep_and_apply_now_refuse_cluster_admins_like_deactivate_now(capsys):
    # carol got her record as a normal user; she was added to a cluster-admin group afterwards
    kube, a = _carol_cluster_admin_via_group(), RecordingAdapter("openshift")
    put(kube, "user", "carol", expires_at=at(minutes=-1))
    rc, out, _ = cli(["sweep", "--mode", "pod"], kube, adapters=[a], capsys=capsys)
    assert rc == 3 and "user carol is protected (holds cluster-admin)" in out, out
    assert not a.called("deactivate") and rec_of(kube, "carol")["state"] == "active"
    rc, out, _ = cli(["sweep"], kube, adapters=[a], capsys=capsys)            # a local sweep too
    assert rc == 3 and not a.called("deactivate")

    put(kube, "user", "dave", expires_at=at(days=5))
    kube.store[[k for k in kube.store if k[0] == tla_kube.normalize_kind("group")][0]]["users"].append("dave")
    rc, out, _ = cli(["shorten", "dave", "--days", "10", "--yes", "--apply-now"], kube, adapters=[a], capsys=capsys)
    assert rc == 3 and "protected (holds cluster-admin)" in out and not a.called("deactivate"), out
    rc, out, _ = cli(["deactivate", "dave", "--now"], kube, adapters=[a], capsys=capsys)
    assert rc == 1 and "protected (holds cluster-admin)" in out and not a.called("deactivate")

    # a record set with --force goes ahead (the group binding is a soft reason)
    tla_store.mutate(make_ctx(kube), "user", "carol", lambda r: r.update(forced=True))
    rc, out, _ = cli(["sweep", "--mode", "pod"], kube, adapters=[a], capsys=capsys)
    assert a.called("deactivate") == ["carol"] and rec_of(kube, "carol")["state"] == "deactivated", out


def test_cluster_admin_check_fails_closed_when_bindings_cannot_be_listed(capsys):
    kube = _carol_cluster_admin_via_group()
    a = RecordingAdapter("fake", members={"team": ["carol", "u1"]})
    put(kube, "group", "team", state="deactivated", deactivated_at=at(hours=-1), cascade_members=True,
        cascade={"action": "deactivate", "members": ["carol", "u1"], "done": False})
    put(kube, "user", "boss", expires_at=at(minutes=-1))
    crb = tla_kube.normalize_kind("clusterrolebinding")
    kube.fail[("list", crb)] = tla_kube.KubeError("etcdserver: request timed out")
    rc, out, _ = cli(["sweep", "--mode", "pod"], kube, adapters=[a], capsys=capsys)
    assert rc == 3, out
    assert "user carol: not touched (could not check for cluster-admin" in out
    assert "user boss: could not check for cluster-admin" in out and "retried at the next sweep" in out
    assert a.called("deactivate") == []                           # nobody can be checked, nobody is touched
    assert rec_of(kube, "team", "group")["cascade"]["done"] is False
    assert rec_of(kube, "boss")["state"] == "active"
    ctx = make_ctx(kube, mode="pod")
    with pytest.raises(tla_kube.KubeError):
        tla.admin_by_bindings(ctx, "user", "carol")
    assert tla.CORE_CACHE[crb] not in ctx.cache                   # a failed list is not cached as empty

    del kube.fail[("list", crb)]
    rc, out, _ = cli(["sweep", "--mode", "pod"], kube, adapters=[a], capsys=capsys)
    assert "user carol: skipped (protected: holds cluster-admin)" in out, out
    assert rec_of(kube, "team", "group")["cascade"]["done"] is True and a.called("deactivate") == ["u1", "boss"]
    assert rec_of(kube, "boss")["state"] == "deactivated"


def test_held_login_line_never_goes_through_patch():
    kube = FakeKube()
    ctx = make_ctx(kube)
    tla_store.held_login_put(ctx, "tla-u-a-12345", "a:$2y$05$hash")      # creates the secret
    kube.inject_conflicts = 1                                              # someone writes in between
    tla_store.held_login_put(ctx, "tla-u-b-12345", "b:$2y$05$hash")
    assert tla_store.held_login_get(ctx, "tla-u-a-12345") == "a:$2y$05$hash"
    assert tla_store.held_login_get(ctx, "tla-u-b-12345") == "b:$2y$05$hash"
    assert not [c for c in kube.calls if c[0] == "patch"]


def test_swh_client_gives_up_for_the_run_after_one_failure():
    import socket

    class Hanging:
        attempts = 0

        def open(self, req, timeout=None):
            Hanging.attempts += 1
            raise socket.timeout("timed out")

    logs = []
    c = tla_swh.SwhClient("https://swh.fake", "admin", "secret-pw", opener=Hanging(),
                          log=lambda lvl, msg: logs.append(msg))
    for _ in range(5):
        with pytest.raises(tla_swh.SwhError):
            c.request("GET", "/usermgmt/v1/user/alice")
    assert Hanging.attempts == 1 and c.unreachable
    assert not any("secret-pw" in m for m in logs)
    # a failed sign-in (bad credentials) also counts
    fake = FakeSwh(admin=("admin", "right"))
    bad = tla_swh.SwhClient(FakeSwh.BASE, "admin", "wrong", opener=fake)
    for _ in range(3):
        with pytest.raises(tla_swh.SwhError):
            bad.request("GET", "/usermgmt/v1/user/alice")
    assert [r[1] for r in fake.requests].count("/icp4d-api/v1/authorize") == 1
    # each run starts fresh: tla.main resets a client it is handed
    assert cli(["list"], FakeKube(), swh=c)[0] == 0 and c.unreachable is None


# ---------------------------------------------------------------------------------------------------------------
# round 3: concurrency, partial reactivation, cascades, dates, guard, local copy, watcher
# ---------------------------------------------------------------------------------------------------------------
class MembershipAdapter(RecordingAdapter):
    """Like the openshift adapter: deactivating a user takes them out of every group and the snapshot names those
    groups (empty when nothing is left to take); reactivating puts them back into the groups of the snapshot."""

    def deactivate(self, ctx, subject, record):
        RecordingAdapter.deactivate(self, ctx, subject, record)
        groups = sorted(g for g, users in self.members.items() if subject["name"] in users)
        if subject["kind"] == "user" and not ctx.dry_run:
            for g in groups:
                self.members[g].remove(subject["name"])
        return {"groups": groups}

    def reactivate(self, ctx, subject, snapshot, record):
        RecordingAdapter.reactivate(self, ctx, subject, snapshot, record)
        for g in (snapshot or {}).get("groups") or []:
            if subject["name"] not in self.members.setdefault(g, []):
                self.members[g].append(subject["name"])


def test_sweep_start_never_overwrites_a_deactivation_or_extend_made_meanwhile(monkeypatch, capsys):
    # (a) deactivate --now reads alice, then (during its seconds of protected checks) the CronJob deactivates her
    kube = FakeKube()
    a = MembershipAdapter("openshift", members={"team": ["alice"], "ibm-sync": ["alice"]})
    put(kube, "user", "alice", expires_at=at(minutes=-5))
    orig = tla.protected_reason
    fired = []

    def cron_runs_first(ctx, *args, **kw):
        if ctx.mode == "local" and not fired:
            fired.append(1)
            assert tla.process_record(make_ctx(kube, adapters=[a], mode="pod"), "user", "alice") == "done"
        return orig(ctx, *args, **kw)

    monkeypatch.setattr(tla, "protected_reason", cron_runs_first)
    assert tla.process_record(make_ctx(kube, adapters=[a]), "user", "alice", action="deactivate") == "skipped"
    r = rec_of(kube, "alice")
    assert r["state"] == "deactivated" and r["snapshot"] == {"openshift": {"groups": ["ibm-sync", "team"]}}
    assert a.called("deactivate") == ["alice"]
    assert [h["action"] for h in r["history"]] == ["start-deactivate", "deactivate"]

    # (b) the CronJob reads bob as overdue; an extend lands while it checks him: the extend wins
    fired.clear()
    put(kube, "user", "bob", expires_at=at(minutes=-2))

    def extend_lands(ctx, *args, **kw):
        if ctx.mode == "pod" and not fired:
            fired.append(1)
            assert cli(["extend", "bob", "--days", "7"], kube, adapters=[a])[0] == 0
        return orig(ctx, *args, **kw)

    monkeypatch.setattr(tla, "protected_reason", extend_lands)
    assert tla.sweep(make_ctx(kube, adapters=[a], mode="pod")) == 0
    r = rec_of(kube, "bob")
    assert r["state"] == "active" and r["expires_at"] == at(days=7) and "bob" not in a.called("deactivate")
    assert [h["action"] for h in r["history"]] == ["extend"]


def test_per_adapter_save_keeps_the_result_another_run_stored_first(capsys):
    # two runs resume the same deactivation: the second finds nothing left and must not blank the first's snapshot
    kube = FakeKube()
    a = MembershipAdapter("openshift", members={"team": ["carl"]})
    put(kube, "user", "carl", state="deactivating", pending=["openshift"], snapshot={})
    ctx_late = make_ctx(kube, adapters=[a])
    late = tla_store.get_record(ctx_late, "user", "carl")                       # read before the other run
    assert tla.process_record(make_ctx(kube, adapters=[a], mode="pod"), "user", "carl") == "done"
    with pytest.raises(tla.Superseded):
        tla._run_pending_adapters(ctx_late, late, "deactivate", {"kind": "user", "name": "carl"})
    r = rec_of(kube, "carl")
    assert r["state"] == "deactivated" and r["snapshot"] == {"openshift": {"groups": ["team"]}}


def test_changes_are_not_written_onto_a_record_the_sweep_moved_on(monkeypatch, capsys):
    kube, a = FakeKube(), RecordingAdapter("openshift")
    put(kube, "user", "late", expires_at=at(minutes=-1))
    put(kube, "user", "fine", expires_at=at(days=3))

    def sweep_while_reading_the_prompt(ctx, args, question):
        assert tla.sweep(make_ctx(kube, adapters=[a], mode="pod")) == 0
        return True

    monkeypatch.setattr(tla, "confirm", sweep_while_reading_the_prompt)
    rc, out, _ = cli(["extend", "--all", "--days", "7"], kube, adapters=[a], capsys=capsys)
    assert rc == 1 and "user late: not changed: changed since it was read (now deactivated" in out, out
    late = rec_of(kube, "late")
    assert late["state"] == "deactivated" and late["expires_at"] == at(minutes=-1)
    assert "extend" not in [h["action"] for h in late["history"]]
    assert rec_of(kube, "fine")["expires_at"] == at(days=10)

    # set refuses a record in the middle of a deactivation, and never writes onto a state that changed meanwhile
    monkeypatch.undo()
    put(kube, "user", "mid", state="deactivating", pending=["softwarehub"], expires_at=at(minutes=-1))
    rc, out, _ = cli(["set", "user", "mid", "--expires-in", "3d"], kube, adapters=[a], capsys=capsys)
    assert rc == 1 and "in progress" in out and rec_of(kube, "mid")["expires_at"] == at(minutes=-1)

    # reactivate stops when the sweep starts deleting the record meanwhile; state and pending stay the sweep's
    class SweepDeletesMeanwhile(RecordingAdapter):
        def reactivate(self, ctx, subject, snapshot, record):
            RecordingAdapter.reactivate(self, ctx, subject, snapshot, record)
            tla_store.mutate(make_ctx(kube, mode="pod"), "user", subject["name"],
                             lambda r: r.update(state="deleting", pending=["openshift"]))

    b = SweepDeletesMeanwhile("openshift")
    put(kube, "user", "gone", state="deactivated", deactivated_at=at(days=-1), snapshot={"openshift": {}},
        expires_at=at(days=-1))
    rc, out, _ = cli(["reactivate", "gone", "--expires-in", "7d"], kube, adapters=[b], capsys=capsys)
    assert rc == 1 and "is deleting now" in out, out
    r = rec_of(kube, "gone")
    assert r["state"] == "deleting" and r["pending"] == ["openshift"] and r["expires_at"] == at(days=-1)


def test_partial_reactivate_takes_back_what_it_restored(capsys):
    kube = FakeKube()
    ocp = MembershipAdapter("openshift", members={"team": ["g1"]})
    swh = RecordingAdapter("softwarehub")
    adapters = [ocp, swh]
    assert cli(["set", "user", "g1", "--expires-in", "1h", "--delete-after", "30d"], kube, adapters=adapters)[0] == 0
    assert cli(["sweep", "--mode", "pod"], kube, adapters=adapters, now=at(hours=2))[0] == 0
    before = rec_of(kube, "g1")
    swh.fail.add("reactivate")
    rc, out, _ = cli(["reactivate", "g1", "--expires-in", "7d"], kube, adapters=adapters, now=at(days=1),
                     capsys=capsys)
    assert rc == 3 and "taken away again" in out, out
    r = rec_of(kube, "g1")
    assert r["state"] == "deactivated" and r["pending"] == [] and ocp.members["team"] == []
    assert sorted(r["snapshot"]) == ["openshift", "softwarehub"]
    assert r["snapshot"]["openshift"] == {"groups": ["team"]}
    assert r["expires_at"] == before["expires_at"] and r["deactivated_at"] == before["deactivated_at"]
    assert tla.delete_due_at(r) == tla.delete_due_at(before)                   # the deletion date did not move
    assert {"action": "reactivate", "result": "partial"}.items() <= r["history"][-2].items()

    swh.fail.clear()
    assert cli(["reactivate", "g1", "--expires-in", "7d"], kube, adapters=adapters, now=at(days=1))[0] == 0
    r = rec_of(kube, "g1")
    assert r["state"] == "active" and r["expires_at"] == at(days=8) and ocp.members["team"] == ["g1"]


def test_group_delete_cascade_keeps_a_member_reactivated_on_purpose(capsys):
    kube = FakeKube()
    a = MembershipAdapter("openshift", members={"guest-x": ["carol", "dave"]})
    run = lambda argv, now=NOW: cli(argv, kube, adapters=[a], now=now, capsys=capsys)  # noqa: E731
    assert run(["set", "group", "guest-x", "--expires-in", "1h", "--cascade-members", "--delete-after", "7d"])[0] == 0
    assert run(["sweep", "--mode", "pod"], now=at(hours=2))[0] == 0
    assert [rec_of(kube, n)["state"] for n in ("carol", "dave")] == ["deactivated", "deactivated"]
    assert run(["reactivate", "carol", "--expires-in", "30d"], now=at(hours=3))[0] == 0
    assert "carol" in a.members["guest-x"]                     # her snapshot put her back into the group
    rc, out, _ = run(["sweep", "--mode", "pod"], now=at(days=7, hours=3))
    assert rc == 0, out
    assert "user carol: kept (reactivated" in out
    assert rec_of(kube, "guest-x", "group")["state"] == "deleted" and rec_of(kube, "dave")["state"] == "deleted"
    carol = rec_of(kube, "carol")
    assert carol["state"] == "active" and carol["expires_at"] == at(days=30, hours=3)
    assert "carol" not in a.called("delete")


def test_date_with_a_zone_but_no_time_means_the_end_of_that_day():
    end = tla_time.parse_end
    assert tla_time.iso(end("2026-12-31Z", None)) == "2026-12-31T23:59:59Z"
    assert tla_time.iso(end("2026-12-31-05:00", None)) == "2027-01-01T04:59:59Z"
    assert tla_time.iso(end("2026-12-31+0100", None)) == "2026-12-31T22:59:59Z"
    assert tla_time.iso(end("2026-12-31 +01:00", tla_time.resolve_tz("UTC"))) == "2026-12-31T22:59:59Z"
    assert tla_time.iso(end("2026-12-31T05:00-05:00", None)) == "2026-12-31T10:00:00Z"   # a time still counts
    with pytest.raises(ValueError):
        end("2026-02-30Z", None)


def _zoneinfo_has(name):
    try:
        from zoneinfo import ZoneInfo
        ZoneInfo(name)
        return True
    except Exception:  # noqa: BLE001
        return False


@pytest.mark.skipif(not _zoneinfo_has("Europe/Berlin"), reason="no time zone data here")
def test_extend_by_days_keeps_the_end_of_day_across_a_dst_change(capsys):
    kube = FakeKube()
    run = lambda argv: cli(["--tz", "Europe/Berlin"] + argv, kube, capsys=capsys)  # noqa: E731
    assert run(["set", "user", "autumn", "--expires-on", "2027-10-20"])[0] == 0
    assert rec_of(kube, "autumn")["expires_at"] == "2027-10-20T21:59:59Z"            # 23:59:59 CEST
    assert run(["extend", "autumn", "--days", "14"])[0] == 0
    assert rec_of(kube, "autumn")["expires_at"] == "2027-11-03T22:59:59Z"            # 23:59:59 CET, same day end
    assert run(["shorten", "autumn", "--weeks", "2"])[0] == 0
    assert rec_of(kube, "autumn")["expires_at"] == "2027-10-20T21:59:59Z"
    assert run(["set", "user", "spring", "--expires-on", "2027-03-20"])[0] == 0
    assert run(["extend", "spring", "--by", "2w"])[0] == 0
    assert rec_of(kube, "spring")["expires_at"] == "2027-04-03T21:59:59Z"            # 23:59:59 CEST, not 00:59
    assert run(["extend", "spring", "--hours", "24"])[0] == 0                         # hours stay a fixed span
    assert rec_of(kube, "spring")["expires_at"] == "2027-04-04T21:59:59Z"


def test_set_expiry_on_a_group_name_tracks_the_group(capsys):
    kube = FakeKube([group_obj("guest-x", ["carol"])])
    rc, out, _ = cli(["set-expiry", "guest-x", "--in", "3d"], kube, capsys=capsys)
    assert rc == 0 and "tracking it as a group" in out
    assert rec_of(kube, "guest-x", "group")["expires_at"] == at(days=3) and rec_of(kube, "guest-x") is None
    assert cli(["set-expiry", "nobody", "--in", "3d"], kube)[0] == 0                # neither: a user, as before
    assert rec_of(kube, "nobody") is not None
    kube.create({"apiVersion": "user.openshift.io/v1", "kind": "User", "metadata": {"name": "both"}})
    kube.create(group_obj("both"))
    rc, out, _ = cli(["set-expiry", "both", "--in", "3d"], kube, capsys=capsys)
    assert rc == 2 and "--user or --group" in out
    assert cli(["set-expiry", "--group", "both", "--in", "3d"], kube)[0] == 0


def test_guard_counts_an_overdue_record_as_deactivated(capsys):
    kube = FakeKube()
    put(kube, "group", "guest-x", expires_at=at(minutes=-1))
    put(kube, "user", "late", expires_at=at(seconds=0), lock_login=True)
    put(kube, "user", "soon", expires_at=at(minutes=10))
    rc, out, err = cli(["guard", "--kind", "group", "--names", "guest-x"], kube, capsys=capsys)
    assert rc == 0 and out == "guest-x deactivated\n" and "extend it first" in err
    rc, out, _ = cli(["guard", "--names", "late,soon", "--json"], kube, capsys=capsys)
    # not deactivated_locked: the login is still in the htpasswd secret until the sweep holds it
    assert json.loads(out) == {"late": "deactivated", "soon": "active"}


def test_failing_sweeps_keep_one_partial_history_entry(capsys):
    kube = FakeKube()
    ocp, swh = RecordingAdapter("openshift"), RecordingAdapter("softwarehub", fail={"deactivate"})
    assert cli(["set", "user", "gx", "--expires-in", "1h"], kube, adapters=[ocp, swh])[0] == 0
    for i in range(6):
        assert cli(["sweep", "--mode", "pod"], kube, adapters=[ocp, swh], now=at(hours=2, minutes=15 * i))[0] == 3
    hist = rec_of(kube, "gx")["history"]
    assert [h["action"] for h in hist] == ["set", "start-deactivate", "deactivate"]
    assert hist[-1]["result"] == "partial" and hist[-1]["detail"]["repeats"] == 6
    assert hist[-1]["at"] == at(hours=3, minutes=15) and hist[-1]["detail"]["since"] == at(hours=2)
    swh.fail.clear()
    assert cli(["sweep", "--mode", "pod"], kube, adapters=[ocp, swh], now=at(hours=4))[0] == 0
    assert [(h["action"], h["result"]) for h in rec_of(kube, "gx")["history"]][-2:] == [
        ("deactivate", "partial"), ("deactivate", "ok")]


def test_an_unreadable_record_is_unknown_to_the_guard_and_keeps_its_local_copy(tmp_path, capsys):
    kube = FakeKube()
    mirror = tmp_path / "mirror"
    env = {"TLA_LOCAL_MIRROR_DIR": str(mirror)}
    put(kube, "user", "alice", state="deactivated", lock_login=True)
    put(kube, "user", "bob", expires_at=at(days=3))
    assert cli(["list"], kube, env=env)[0] == 0
    copy_file = mirror / (tla_store.cm_name("user", "alice") + ".json")
    assert copy_file.exists()
    cm = kube.get("configmap", tla_store.cm_name("user", "alice"), "time-limited-access")
    cm["data"]["record.json"] = '{"subject": {"kind": "user", "name": "alice"},}'      # a hand edit broke it
    kube.replace(cm)
    rc, out, _ = cli(["guard", "--names", "alice,bob,carl", "--json"], kube, capsys=capsys)
    assert json.loads(out) == {"alice": "unknown", "bob": "active", "carl": "none"}
    assert cli(["list"], kube, env=env)[0] == 0
    assert json.loads(copy_file.read_text())["state"] == "deactivated"                # the last good copy stays


def test_a_tombstone_with_an_unfinished_cascade_is_not_purged(capsys):
    kube, a = FakeKube(), RecordingAdapter("openshift", fail={"delete"})
    put(kube, "group", "g", state="deleted", deleted_at=at(days=-31),
        cascade={"action": "delete", "done": False, "members": ["m"]})
    put(kube, "user", "m", expires_at=at(days=30))
    put(kube, "user", "old", state="deleted", deleted_at=at(days=-31))
    rc, out, _ = cli(["sweep"], kube, adapters=[a], capsys=capsys)
    assert rc == 3 and "member cascade is not finished" in out and "no record for" not in out, out
    assert rec_of(kube, "g", "group")["cascade"]["done"] is False and rec_of(kube, "old") is None
    a.fail.clear()
    assert cli(["sweep"], kube, adapters=[a], now=at(minutes=15))[0] == 0
    assert rec_of(kube, "g", "group")["cascade"]["done"] is True and rec_of(kube, "m")["state"] == "deleted"
    assert cli(["sweep"], kube, adapters=[a], now=at(minutes=30))[0] == 0
    assert rec_of(kube, "g", "group") is None                                        # finished: purged now


def test_list_and_purge_keep_the_local_tombstone_copies(tmp_path, capsys):
    kube = FakeKube()
    mirror = tmp_path / "mirror"
    env = {"TLA_LOCAL_MIRROR_DIR": str(mirror)}
    put(kube, "user", "alice", state="deleted", deleted_at=at(days=-31))
    put(kube, "user", "due", state="deactivated", deactivated_at=at(days=-40), delete_after="30d")
    put(kube, "user", "bob", expires_at=at(days=3))
    assert cli(["list"], kube, env=env)[0] == 0
    files = lambda: sorted(p.name for p in mirror.iterdir())  # noqa: E731
    assert len(files()) == 3
    assert cli(["sweep"], kube, env=env)[0] == 0                       # purges alice's record, deletes "due"
    assert rec_of(kube, "alice") is None
    assert tla_store.cm_name("user", "alice") + ".json" in files()      # the purge keeps the local copy
    for n in ("due", "bob"):                                            # gone elsewhere (another machine's purge,
        kube.delete("configmap", tla_store.cm_name("user", n), "time-limited-access")   # forget)
    assert cli(["list"], kube, env=env)[0] == 0
    assert files() == sorted(tla_store.cm_name("user", n) + ".json" for n in ("alice", "due"))


def test_end_dates_warn_when_no_watcher_runs(capsys):
    kube = FakeKube()
    rc, out, _ = cli(["set", "user", "g", "--expires-in", "14d"], kube, capsys=capsys)
    assert rc == 0 and "no watcher is installed" in out and "install-watcher" in out
    rc, out, _ = cli(["deactivate", "g"], kube, capsys=capsys)
    assert rc == 0 and "within 15m" not in out and "no watcher is installed" in out
    cj = {"apiVersion": "batch/v1", "kind": "CronJob",
          "metadata": {"name": "tla-sweeper", "namespace": "time-limited-access"},
          "spec": {"schedule": "*/15 * * * *", "suspend": True}}
    kube.create(cj)
    rc, out, _ = cli(["extend", "g", "--days", "3"], kube, capsys=capsys)
    assert rc == 0 and "is suspended" in out
    cj = kube.get("cronjob.batch", "tla-sweeper", "time-limited-access")
    cj["spec"]["suspend"] = False
    kube.replace(cj)
    rc, out, _ = cli(["set", "user", "h", "--expires-in", "14d"], kube, capsys=capsys)
    assert rc == 0 and "watcher" not in out
    rc, out, _ = cli(["delete", "h", "--yes"], kube, capsys=capsys)
    assert rc == 0 and "within 15m" in out
