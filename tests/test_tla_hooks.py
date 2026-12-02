"""Time-limited access hooks in the user scripts (plan §7, contract owner HOOKS).

Each test runs real scripts from a temp copy of the repo, whose env_bootstrap.sh is a stub (repo root only), with a
fake `oc` (state in a JSON file), a fake `htpasswd` and a fake engine (TLA_PY) from tests/fakes/tla/hooks_fake_tools.py.
Nothing touches a cluster. The "unchanged" tests run the HEAD version of the same scripts next to the new one.
"""

import json
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
FAKE = REPO / "tests/fakes/tla/hooks_fake_tools.py"
U = "src/utilities/redhat_openshift_utils"
CHANGED = ["src/helpers/ocp_utils_helpers.sh", f"{U}/set_htpasswd_users.sh", f"{U}/create_guest_admin_users.sh",
           f"{U}/set_cluster_access_groups.sh", f"{U}/guest_user_templates/guest-admin.sh",
           "src/utilities/softwarehub_utils/grant_softwarehub_admin_to_ocp_admins.sh"]
STUB_BOOTSTRAP = 'export _CP4D_REPO_ROOT="${${(%):-%x}:A:h}"\n'
NS = "time-limited-access"
SECRET = "openshift-config/local-users-htpasswd"


def _make_tree(root, from_head=False):
    for rel in ("src/helpers/ocp_utils_helpers.sh", "src/helpers/cpd_api_helpers.sh"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / rel, root / rel)
    shutil.copytree(REPO / U, root / U, ignore=shutil.ignore_patterns("__pycache__"))
    if from_head:
        for rel in ("src/helpers/ocp_utils_helpers.sh", f"{U}/set_htpasswd_users.sh",
                    f"{U}/create_guest_admin_users.sh"):
            text = subprocess.run(["git", "show", f"HEAD:{rel}"], cwd=REPO, capture_output=True, text=True,
                                  check=True).stdout
            (root / rel).write_text(text)
    (root / "env_bootstrap.sh").write_text(STUB_BOOTSTRAP)
    for p in root.rglob("*.sh"):
        p.chmod(p.stat().st_mode | stat.S_IXUSR)
    return root


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    return _make_tree(tmp_path_factory.mktemp("hooks-repo"))


# In front of the shared fake `oc` (tests/fakes/tla/hooks_fake_tools.py, run as bin/real/oc): what the guarded
# htpasswd write needs (`get secret <name> -o json` with a resourceVersion, `replace -f -` that refuses a stale one),
# a watcher acting during the run (FAKE_OC_RACE, once), and the self-provisioners binding (FAKE_OC_SELF_PROVISIONERS:
# unset/missing = NotFound, exists, patch-fails). Everything else goes to the shared fake.
OC_WRAPPER = r'''#!/usr/bin/env python3
import base64, json, os, sys
args = sys.argv[1:]
real = os.path.join(os.path.dirname(os.path.abspath(__file__)), "real", "oc")
path = os.environ["FAKE_OC_STATE"]


def opt(name):
    for i, a in enumerate(args):
        if a == name and i + 1 < len(args):
            return args[i + 1]
    return None


def load():
    with open(path) as f:
        return json.load(f)


def save(st):
    with open(path, "w") as f:
        json.dump(st, f, indent=1, sort_keys=True)


def log():
    if os.environ.get("FAKE_OC_LOG"):
        with open(os.environ["FAKE_OC_LOG"], "a") as f:
            f.write(" ".join(args) + "\n")


def race(point):
    spec = json.loads(os.environ.get("FAKE_OC_RACE") or "{}")
    marker = path + ".raced"
    if spec.get("at") != point or os.path.exists(marker):
        return
    open(marker, "w").close()
    st = load()
    key = spec["secret"]
    lines = [x for x in st["secrets"].get(key, "").splitlines() if x and x.split(":")[0] not in spec.get("remove", [])]
    st["secrets"][key] = "".join(x + "\n" for x in lines + spec.get("add", []))
    st.setdefault("secret_rv", {})[key] = st.get("secret_rv", {}).get(key, 1) + 1
    save(st)


if args[:2] == ["get", "secret"] and opt("-o") == "json":
    log()
    race("get-json")
    st = load()
    ns = opt("-n") or ""
    key = "%s/%s" % (ns, args[2])
    if key not in st.get("secrets", {}):
        sys.stderr.write('Error from server (NotFound): secrets "%s" not found\n' % args[2])
        sys.exit(1)
    print(json.dumps({"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
                      "metadata": {"name": args[2], "namespace": ns, "labels": {"keep": "me"},
                                   "resourceVersion": str(st.get("secret_rv", {}).get(key, 1))},
                      "data": {"htpasswd": base64.b64encode(st["secrets"][key].encode()).decode()}}))
    sys.exit(0)
if args[:1] == ["replace"]:
    log()
    race("replace")
    obj = json.loads(sys.stdin.read())
    md = obj["metadata"]
    st = load()
    key = "%s/%s" % (md["namespace"], md["name"])
    cur = str(st.get("secret_rv", {}).get(key, 1))
    if md.get("resourceVersion") != cur:
        sys.stderr.write('Error from server (Conflict): Operation cannot be fulfilled on secrets "%s": the object '
                         'has been modified; please apply your changes to the latest version and try again\n'
                         % md["name"])
        sys.exit(1)
    st["secrets"][key] = base64.b64decode(obj["data"]["htpasswd"]).decode()
    st.setdefault("secret_rv", {})[key] = int(cur) + 1
    st.setdefault("replaced", []).append(md)
    save(st)
    sys.exit(0)
crb = os.environ.get("FAKE_OC_SELF_PROVISIONERS") or "missing"
if args[:3] == ["get", "clusterrolebinding.rbac", "self-provisioners"] and crb != "missing":
    log()
    sys.exit(0)
if args[:3] == ["patch", "clusterrolebinding.rbac", "self-provisioners"] and crb != "exists":
    log()
    sys.stderr.write('Error from server (NotFound): clusterrolebindings.rbac.authorization.k8s.io '
                     '"self-provisioners" not found\n')
    sys.exit(1)
os.execv(real, [real] + args)
'''


@pytest.fixture
def env(tmp_path):
    """A runner: run(cmd, oc_state=..., tla_states=..., tree=...) -> CompletedProcess with .oc, .tla, .state."""
    bin_dir = tmp_path / "bin"
    (bin_dir / "real").mkdir(parents=True)
    for name in ("real/oc", "htpasswd"):
        shutil.copy2(FAKE, bin_dir / name)
        (bin_dir / name).chmod(0o755)
    (bin_dir / "oc").write_text(OC_WRAPPER)
    (bin_dir / "oc").chmod(0o755)
    (bin_dir / "python3").symlink_to(sys.executable)
    (bin_dir / "sleep").write_text("#!/bin/sh\nexit 0\n")   # the login-pod rollout wait polls with sleep
    (bin_dir / "sleep").chmod(0o755)
    for tool in ("jq", "openssl"):
        found = shutil.which(tool)
        if not found:
            pytest.skip(f"{tool} not installed")
        (bin_dir / tool).symlink_to(found)
    fake_tla = tmp_path / "fake_tla.py"
    shutil.copy2(FAKE, fake_tla)
    configs = tmp_path / "configs"
    (configs / "openshift_config").mkdir(parents=True)

    def run(cmd, oc_state=None, tla_states=None, cwd=None, extra=None):
        state_file, oc_log, tla_log = tmp_path / "oc_state.json", tmp_path / "oc.log", tmp_path / "tla.log"
        state_file.write_text(json.dumps(oc_state or {}))
        (tmp_path / "tla_states.json").write_text(json.dumps(tla_states or {}))
        for f in (oc_log, tla_log, tmp_path / "oc_state.json.raced"):
            f.unlink(missing_ok=True)
        full = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
                "CONFIGS_ROOT": str(configs), "FAKE_OC_STATE": str(state_file), "FAKE_OC_LOG": str(oc_log),
                "FAKE_TLA_LOG": str(tla_log), "FAKE_TLA_STATES": str(tmp_path / "tla_states.json"),
                "TLA_PY": str(fake_tla), "LANG": "en_US.UTF-8"}
        full.update(extra or {})
        r = subprocess.run(["zsh", "-c", cmd], env=full, capture_output=True, text=True, timeout=120,
                           cwd=cwd or tmp_path)
        r.oc = oc_log.read_text().splitlines() if oc_log.exists() else []
        r.tla = [json.loads(x) for x in tla_log.read_text().splitlines()] if tla_log.exists() else []
        r.state = json.loads(state_file.read_text())
        r.out = r.stdout + r.stderr
        return r

    run.configs = configs / "openshift_config"
    run.tmp = tmp_path
    return run


def _source(tree, body):
    return f'set -euo pipefail; source "{tree}/src/helpers/ocp_utils_helpers.sh"; {body}'


def _creds(path, users):
    path.write_text("# username:password\n" + "".join(f"{u}:pw-{u}\n" for u in users))
    path.chmod(0o600)


def test_changed_scripts_parse():
    bad = [rel for rel in CHANGED if subprocess.run(["zsh", "-n", str(REPO / rel)], capture_output=True).returncode]
    assert bad == []


def test_guard_removes_deactivated_and_deleted_and_warns(tree, env):
    r = env(_source(tree, 'A=(alice bob carol dave); tla_guard_users A; print -r -- "KEPT=${A[*]}"; '
                          'print -r -- "LOCKED=${TLA_LOCKED_USERS} DEACT=${TLA_DEACTIVATED_USERS}"; '
                          'G=(team); tla_guard_users G group; print -r -- "GROUPS=${G[*]}"'),
            oc_state={"namespaces": [NS]},
            tla_states={"user": {"bob": "deactivated_locked", "carol": "deactivated", "dave": "deleted"},
                        "group": {"team": "deactivated"}})
    assert r.returncode == 0, r.out
    assert "KEPT=alice\n" in r.stdout
    assert "LOCKED=bob DEACT=carol" in r.stdout
    assert "GROUPS=\n" in r.stdout
    assert all(f"'{n}'" in r.stdout for n in ("bob", "carol", "dave", "team"))
    assert r.stdout.count("[WARN]") == 4
    assert [c[:3] for c in r.tla] == [["guard", "--kind", "user"], ["guard", "--kind", "group"]]


def test_guard_without_namespace_calls_no_engine(tree, env):
    r = env(_source(tree, 'A=(alice bob); tla_guard_users A; tla_sync_local; print -r -- "KEPT=${A[*]}"'),
            oc_state={"namespaces": []}, tla_states={"user": {"bob": "deleted"}})
    assert r.returncode == 0, r.out
    assert r.stdout == "KEPT=alice bob\n"
    assert r.tla == []
    assert r.oc == [f"get namespace {NS}"]   # checked once per run


def test_sync_local_moves_deleted_users_to_expired(tree, env):
    _creds(env.configs / "guest_admin_credentials.txt", ["guestuser_aaaa", "guestuser_bbbb"])
    _creds(env.configs / "htpasswd_credentials.txt", ["x@ibm.com", "guestuser_bbbb"])
    r = env(_source(tree, "tla_sync_local"), oc_state={"namespaces": [NS]},
            tla_states={"user": {"guestuser_bbbb": "deleted", "x@ibm.com": "deactivated"}})
    assert r.returncode == 0, r.out
    guest = env.configs / "guest_admin_credentials.txt"
    assert guest.read_text() == "# username:password\nguestuser_aaaa:pw-guestuser_aaaa\n"
    assert (env.configs / "guest_admin_credentials.txt.expired").read_text() == "guestuser_bbbb:pw-guestuser_bbbb\n"
    assert "x@ibm.com:pw-x@ibm.com" in (env.configs / "htpasswd_credentials.txt").read_text()
    for f in ("guest_admin_credentials.txt", "guest_admin_credentials.txt.expired",
              "htpasswd_credentials.txt.expired"):
        assert stat.S_IMODE((env.configs / f).stat().st_mode) == 0o600
    # A second run appends nothing new and keeps both files as they are.
    env(_source(tree, "tla_sync_local"), oc_state={"namespaces": [NS]},
        tla_states={"user": {"guestuser_bbbb": "deleted"}})
    assert (env.configs / "guest_admin_credentials.txt.expired").read_text().splitlines() == [
        "guestuser_bbbb:pw-guestuser_bbbb"]


def _htpw_state(lines, users=None):
    return {"namespaces": [NS], "secrets": {SECRET: "".join(f"{u}:$2y$10$old-{u}\n" for u in lines)},
            "users": users or {}, "identities": [i for ids in (users or {}).values() for i in ids],
            "oauth": {"metadata": {"name": "cluster"}, "spec": {"identityProviders": [
                {"name": "local-users", "type": "HTPasswd", "mappingMethod": "add",
                 "htpasswd": {"fileData": {"name": "local-users-htpasswd"}}}]}}}


def test_set_htpasswd_keeps_locked_user_out_without_new_password_or_prune(tree, env):
    creds = env.configs / "htpasswd_credentials.txt"
    _creds(creds, ["alice", "bob", "carol", "erin"])
    # erin's login is locked (her line is held, not in the secret). bob's record says locked but his line is still in
    # the secret (the engine never held it): dropping it would lose the hash, so it is kept with a warning.
    state = _htpw_state(["alice", "bob", "carol"], users={"bob": ["local-users:bob"]})
    r = env(f'"{tree}/{U}/set_htpasswd_users.sh" -u alice,bob,carol,dave,erin --prune --no-wait --no-print-passwords',
            oc_state=state, tla_states={"user": {"bob": "deactivated_locked", "carol": "deactivated",
                                                 "erin": "deactivated_locked"}})
    assert r.returncode == 0, r.out
    secret = r.state["secrets"][SECRET]
    assert "erin:" not in secret
    for u in ("alice", "bob", "carol"):
        assert f"{u}:$2y$10$old-{u}" in secret   # unchanged lines
    assert "dave:$2y$10$fake" in secret
    saved = dict(line.split(":", 1) for line in creds.read_text().splitlines() if not line.startswith("#"))
    assert saved["bob"] == "pw-bob" and saved["carol"] == "pw-carol" and saved["erin"] == "pw-erin"
    assert set(saved) == {"alice", "bob", "carol", "dave", "erin"}
    assert "local-users:bob" in r.state["identities"] and "bob" in r.state["users"]
    assert not any(c.startswith("delete ") for c in r.oc)
    assert "'erin' was deactivated" in r.out and "1 account(s) with a login locked" in r.out
    assert "'bob' is deactivated with a locked login, but its time limit has not taken the login out" in r.out


def test_set_htpasswd_expiry_flags_record_only_new_users(tree, env):
    _creds(env.configs / "htpasswd_credentials.txt", ["alice"])
    r = env(f'"{tree}/{U}/set_htpasswd_users.sh" -u alice,erin --expires-in 14d --lock-login --no-wait',
            oc_state=_htpw_state(["alice"]))
    assert r.returncode == 0, r.out
    sets = [c for c in r.tla if c[0] == "set"]
    assert sets == [["set", "user", "erin", "--expires-in", "14d", "--lock-login",
                     "--source-script", "set_htpasswd_users.sh"]]
    bad = env(f'"{tree}/{U}/set_htpasswd_users.sh" -u erin --on-expiry delete --no-wait', oc_state=_htpw_state([]))
    assert bad.returncode == 1 and "needs an end date" in bad.out and bad.oc == []


@pytest.mark.parametrize("state, hint", [("deactivated", "reactivate"), ("deleted", "forget")])
def test_create_guest_refuses_deactivated_or_deleted_group(tree, env, state, hint):
    r = env(f'"{tree}/{U}/create_guest_admin_users.sh" -n 1 --template cp4d-editor',
            oc_state={"namespaces": [NS]}, tla_states={"group": {"guest-cp4d-editors": state}}, extra=CPD_ENV)
    assert r.returncode == 1, r.out
    assert f"manage_time_limited_access.sh {hint} guest-cp4d-editors" in r.stderr
    writes = [c for c in r.oc if c.split()[0] in ("apply", "create", "delete", "patch", "adm")]
    assert writes == []


CPD_ENV = {"CPD_URL": "https://cpd.invalid", "CPD_USERNAME": "admin", "CPD_PASSWORD": "not-a-real-password"}


def _guest_state():
    st = _htpw_state([])
    st["secrets"] = {}
    return st


def test_create_guest_records_new_guests_and_group(tree, env):
    flags = "--expires-in 14d --delete-after 30d --group-expires-on 2026-12-31 --group-on-expiry delete"
    dry = env(f'"{tree}/{U}/create_guest_admin_users.sh" -n 2 --template cp4d-editor --skip-softwarehub '
              f'--dry-run {flags}', oc_state=_guest_state())
    assert dry.returncode == 0, dry.out
    assert dry.stdout.count("Would set a time limit for guest guestuser_") == 2
    assert "ends in 14d, then deactivate (delete 30d later)" in dry.stdout
    assert "Would set a time limit for group guest-cp4d-editors: ends on 2026-12-31, then delete" in dry.stdout
    assert [c for c in dry.tla if c[0] == "set"] == []

    r = env(f'"{tree}/{U}/create_guest_admin_users.sh" -n 1 --template cp4d-editor --skip-softwarehub {flags}',
            oc_state=_guest_state())
    assert r.returncode == 0, r.out
    sets = [c for c in r.tla if c[0] == "set"]
    guest = r.state["groups"]["guest-cp4d-editors"][0]
    tail = ["--source-script", "create_guest_admin_users.sh", "--source-template", "cp4d-editor"]
    assert sets == [["set", "user", guest, "--expires-in", "14d", "--delete-after", "30d", *tail],
                    ["set", "group", "guest-cp4d-editors", "--expires-on", "2026-12-31", "--on-expiry", "delete",
                     *tail]]
    assert "[INFO] Time limits:  done" in r.stdout


def test_create_guest_list_templates_shows_expiry_defaults(tree, env):
    tpl = tree / U / "guest_user_templates" / "zz-temp.sh"
    tpl.write_text('TEMPLATE_DESCRIPTION="temp"\nGUEST_GROUP="guest-temp"\nEXPIRES_IN="14d"\n'
                   'DELETE_AFTER="30d"\nGROUP_EXPIRES_IN="60d"\nGROUP_ON_EXPIRY="delete"\n')
    try:
        r = env(f'"{tree}/{U}/create_guest_admin_users.sh" --list-templates')
    finally:
        tpl.unlink()
    assert r.returncode == 0, r.out
    assert ("expiry: guests end 14d after creation, then deactivate (delete 30d later); "
            "group ends 60d after its record is made, then delete") in r.stdout


def _cluster_access_script(tree):
    src = (tree / U / "set_cluster_access_groups.sh").read_text()
    edited = (src.replace('    # "user1@ibm.com"\n', '    "a@ibm.com" "b@ibm.com"\n', 1)
                 .replace('    # "student@example.com"\n', '    "c@ibm.com"\n', 1)
                 .replace('TEAM_EXPIRES_ON=""', 'TEAM_EXPIRES_ON="2026-12-31"')
                 .replace('STUDENT_EXPIRES_ON=""', 'STUDENT_EXPIRES_ON="2026-12-31"'))
    script = tree / U / "zz_set_cluster_access_groups_test.sh"
    script.write_text(edited)
    script.chmod(0o755)
    return script


def test_cluster_access_groups_guards_and_group_expiry(tree, env):
    script = _cluster_access_script(tree)
    try:
        r = env(f'"{script}"', oc_state={"namespaces": [NS], "groups": {"dca-team": [], "dca-students": []}},
                tla_states={"user": {"b@ibm.com": "deactivated"}, "group": {"dca-students": "deactivated"}})
        # A re-run once the team has a record: the edit-block date is not put back (an extend may have moved it),
        # and a group its time limit deleted is not created again.
        again = env(f'"{script}"', oc_state={"namespaces": [NS], "groups": {"dca-team": []}},
                    tla_states={"group": {"dca-team": "active", "dca-students": "deleted"}})
    finally:
        script.unlink()
    assert r.returncode == 0, r.out
    assert "adm groups add-users dca-team a@ibm.com" in r.oc
    assert not any("dca-students" in c for c in r.oc if c.startswith(("adm", "patch")))
    assert [c for c in r.tla if c[0] == "set"] == [
        ["set", "group", "dca-team", "--expires-on", "2026-12-31", "--source-script", "set_cluster_access_groups.sh"]]
    assert again.returncode == 0, again.out
    assert [c for c in again.tla if c[0] == "set"] == []
    assert "'dca-team' already has a time limit; TEAM_EXPIRES_ON is not applied again" in again.out
    assert "manage_time_limited_access.sh forget dca-students" in again.out
    assert not any("dca-students" in c for c in again.oc if c.startswith(("adm", "patch")))


# --- Records that can't be read: the guards stop instead of letting everyone through -------------------------------
def _fake_engine(tmp_path, body):
    p = tmp_path / "broken_tla.py"
    p.write_text("import sys\n" + body)
    return str(p)


@pytest.mark.parametrize("engine", ["sys.exit(3)", "print('alice none'); print('bob unknown')"])
def test_guard_stops_when_records_cannot_be_read(tree, env, tmp_path, engine):
    r = env(_source(tree, 'A=(alice bob); tla_guard_users A; print -r -- "KEPT=${A[*]}"'),
            oc_state={"namespaces": [NS]}, extra={"TLA_PY": _fake_engine(tmp_path, engine)})
    assert r.returncode == 1, r.out
    assert "KEPT=" not in r.stdout
    assert "[ERROR] Could not read the time-limited access records" in r.stderr and "Stopped" in r.stderr


def test_guard_stops_when_namespace_check_fails_but_sync_is_soft(tree, env, tmp_path):
    oc_dir = tmp_path / "brokenbin"
    oc_dir.mkdir()
    (oc_dir / "oc").write_text("#!/bin/sh\necho 'Unable to connect to the server: timeout' >&2\nexit 1\n")
    (oc_dir / "oc").chmod(0o755)
    _creds(env.configs / "htpasswd_credentials.txt", ["alice"])
    path = f"{oc_dir}:{tmp_path / 'bin'}:/usr/bin:/bin"
    soft = env(_source(tree, 'tla_sync_local || print -r -- "SYNC=1"; print -r -- "GO ON"'), extra={"PATH": path})
    assert soft.returncode == 0, soft.out
    assert "SYNC=1\nGO ON\n" in soft.stdout and "Unable to connect" in soft.stderr
    hard = env(_source(tree, 'A=(alice); tla_guard_users A; print -r -- "KEPT=${A[*]}"'), extra={"PATH": path})
    assert hard.returncode == 1 and "KEPT=" not in hard.stdout and "Stopped" in hard.stderr
    assert hard.tla == []


def test_set_htpasswd_stops_on_unknown_state_without_issuing(tree, env, tmp_path):
    _creds(env.configs / "htpasswd_credentials.txt", ["alice"])
    r = env(f'"{tree}/{U}/set_htpasswd_users.sh" -u alice --no-wait --no-print-passwords',
            oc_state=_htpw_state([]), extra={"TLA_PY": _fake_engine(tmp_path, "print('alice unknown')")})
    assert r.returncode == 1, r.out
    assert r.state["secrets"][SECRET] == ""   # unchanged
    assert "[ERROR] Could not read the time-limited access records" in r.stderr
    assert not any(c.startswith(("apply", "patch")) for c in r.oc)


# --- Deleted users whose record the watcher already removed: the local copy still says so ------------------------
def _mirror_copy(dirpath, name, **fields):
    dirpath.mkdir(parents=True, exist_ok=True)
    rec = {"version": 1, "subject": {"kind": "user", "name": name}, "state": "active", "on_expiry": "deactivate",
           "delete_after": None, "expires_at": None, "deactivated_at": None}
    rec.update(fields)
    (dirpath / f"tla-u-{name.replace('_', '-')}-abcde.json").write_text(json.dumps(rec))


def test_sync_local_moves_users_whose_purged_record_was_due_for_deletion(tree, env):
    mirror = env.configs / "time_limited_access"
    _mirror_copy(mirror, "guestuser_ab12", expires_at="2026-11-01T23:59:59Z", on_expiry="delete")
    _mirror_copy(mirror, "guestuser_cd34", expires_at="2026-11-01T23:59:59Z", delete_after="14d")
    _mirror_copy(mirror, "guestuser_ef56", expires_at="2026-12-20T23:59:59Z", on_expiry="delete")    # not yet due
    _mirror_copy(mirror, "guestuser_gh78", expires_at="2026-11-25T23:59:59Z", delete_after="30d")    # not yet due
    users = ["guestuser_ab12", "guestuser_cd34", "guestuser_ef56", "guestuser_gh78", "guestuser_none"]
    _creds(env.configs / "guest_admin_credentials.txt", users)
    r = env(_source(tree, "tla_sync_local"), oc_state={"namespaces": [NS]},
            extra={"TLA_NOW": "2026-11-30T12:00:00Z"})
    assert r.returncode == 0, r.out
    left = [x.split(":")[0] for x in (env.configs / "guest_admin_credentials.txt").read_text().splitlines()[1:]]
    assert left == ["guestuser_ef56", "guestuser_gh78", "guestuser_none"]
    moved = (env.configs / "guest_admin_credentials.txt.expired").read_text().splitlines()
    assert [x.split(":")[0] for x in moved] == ["guestuser_ab12", "guestuser_cd34"]
    assert "'guestuser_ab12' has no record on the cluster any more" in r.stdout


# --- No records namespace: same output and calls as before the hooks ----------------------------------------------
@pytest.fixture(scope="module")
def head_tree(tmp_path_factory):
    return _make_tree(tmp_path_factory.mktemp("hooks-head"), from_head=True)


def test_no_namespace_set_htpasswd_unchanged(tree, head_tree, env):
    outs = []
    for t in (head_tree, tree):
        _creds(env.configs / "htpasswd_credentials.txt", ["alice", "bob"])
        # No User objects: the htpw_remove_users fix (stale .identities) changes nothing here.
        st = _htpw_state(["alice", "bob"])
        st["namespaces"] = []
        r = env(f'"{t}/{U}/set_htpasswd_users.sh" -u alice,carol --prune --no-wait --no-print-passwords',
                oc_state=st)
        assert r.returncode == 0, r.out
        calls = [re.sub(r"tmp\.\w+", "tmp.X", c) for c in r.oc if c != f"get namespace {NS}"]
        outs.append((r.out, calls, sorted(r.state["users"])))
        assert r.tla == []
    assert outs[0][0] == outs[1][0]
    assert outs[0][1] == outs[1][1]
    assert outs[0][2] == outs[1][2]


def test_no_namespace_list_templates_unchanged(tree, head_tree, env):
    a = env(f'"{head_tree}/{U}/create_guest_admin_users.sh" --list-templates')
    b = env(f'"{tree}/{U}/create_guest_admin_users.sh" --list-templates')
    assert a.returncode == b.returncode == 0
    assert a.stdout == b.stdout


def test_remove_users_deletes_user_with_stale_identity_only(tree, env):
    body = ('IDP_NAME=local-users; REMOVED=(stale both); htpw_remove_users >/dev/null')
    r = env(_source(tree, body), oc_state={"users": {"stale": ["local-users:stale"],
                                                     "both": ["local-users:both", "IBMid:both"]},
                                           "identities": ["local-users:stale", "local-users:both", "IBMid:both"]})
    assert r.returncode == 0, r.out
    assert sorted(r.state["users"]) == ["both"]
    assert r.state["identities"] == ["IBMid:both"]


# --- Regression tests for the round-2 review findings -------------------------------------------------------------
ENGINE = REPO / "src/utilities/time_limited_access_utils/engine"
WRITE_VERBS = ("apply", "create", "delete", "patch", "adm", "replace", "annotate")


def _writes(r):
    return [c for c in r.oc if c.split()[0] in WRITE_VERBS]


def test_sync_local_honours_delete_at_in_the_local_copy(tree, env):
    # A deletion date set directly (delete without --now, extend --stage delete) is only in delete_at.
    mirror = env.configs / "time_limited_access"
    _mirror_copy(mirror, "guestuser_aa11", state="deactivated", expires_at="2026-10-01T00:00:00Z",
                 deactivated_at="2026-10-01T00:05:00Z", delete_at="2026-10-20T00:00:00Z")
    _mirror_copy(mirror, "guestuser_bb22", state="deactivated", expires_at="2026-10-01T00:00:00Z",
                 deactivated_at="2026-10-01T00:05:00Z", delete_at="2026-12-20T00:00:00Z")    # not yet due
    # delete_at wins over delete_after, as in the engine's delete_due_at.
    _mirror_copy(mirror, "guestuser_cc33", state="deactivated", expires_at="2026-10-01T00:00:00Z",
                 deactivated_at="2026-10-01T00:05:00Z", delete_after="7d", delete_at="2026-12-20T00:00:00Z")
    _creds(env.configs / "guest_admin_credentials.txt", ["guestuser_aa11", "guestuser_bb22", "guestuser_cc33"])
    r = env(_source(tree, "tla_sync_local"), oc_state={"namespaces": [NS]}, extra={"TLA_NOW": "2026-11-30T12:00:00Z"})
    assert r.returncode == 0, r.out
    moved = (env.configs / "guest_admin_credentials.txt.expired").read_text().splitlines()
    assert [x.split(":")[0] for x in moved] == ["guestuser_aa11"]


def test_sync_local_deletion_due_from_deactivation_before_end_or_without_end(tree, env):
    # Deactivated with --now before the end date (bob) or with no end date (carol): the engine deletes at
    # deactivated_at + delete_after whatever expires_at says, so the local copy must say deleted then too.
    mirror = env.configs / "time_limited_access"
    _mirror_copy(mirror, "bob", state="deactivated", expires_at="2027-06-01T00:00:00Z",
                 deactivated_at="2026-11-01T00:00:00Z", delete_after="7d")
    _mirror_copy(mirror, "carol", state="deactivated", expires_at=None,
                 deactivated_at="2026-11-01T00:00:00Z", delete_after="7d")
    _mirror_copy(mirror, "dave", state="deactivated", expires_at=None,                # not yet due
                 deactivated_at="2026-11-28T00:00:00Z", delete_after="7d")
    _mirror_copy(mirror, "erin", state="deactivated", expires_at="2027-06-01T00:00:00Z",   # no deletion set
                 deactivated_at="2026-11-01T00:00:00Z")
    _mirror_copy(mirror, "frank", state="active", expires_at="2027-06-01T00:00:00Z",       # active: end date rules
                 deactivated_at="2026-11-01T00:00:00Z", delete_after="7d")
    _creds(env.configs / "htpasswd_credentials.txt", ["bob", "carol", "dave", "erin", "frank"])
    r = env(_source(tree, "tla_sync_local"), oc_state={"namespaces": [NS]}, extra={"TLA_NOW": "2026-11-30T12:00:00Z"})
    assert r.returncode == 0, r.out
    moved = (env.configs / "htpasswd_credentials.txt.expired").read_text().splitlines()
    assert [x.split(":")[0] for x in moved] == ["bob", "carol"]
    left = [x.split(":")[0] for x in (env.configs / "htpasswd_credentials.txt").read_text().splitlines()[1:]]
    assert left == ["dave", "erin", "frank"]


@pytest.mark.parametrize("at", ["get-json", "replace"])
def test_set_htpasswd_keeps_watcher_changes_made_during_the_run(tree, env, at):
    # While the run works, the watcher locks bob's login (takes his line out) and a reactivate gives carol's back.
    _creds(env.configs / "htpasswd_credentials.txt", ["alice", "bob"])
    race = {"at": at, "secret": SECRET, "remove": ["bob"], "add": ["carol:$2y$10$held-carol"]}
    r = env(f'"{tree}/{U}/set_htpasswd_users.sh" -u alice,bob,dave --no-wait --no-print-passwords',
            oc_state=_htpw_state(["alice", "bob"]), extra={"FAKE_OC_RACE": json.dumps(race)})
    assert r.returncode == 0, r.out
    secret = r.state["secrets"][SECRET].splitlines()
    assert [x.split(":")[0] for x in secret] == ["alice", "carol", "dave"]
    assert "alice:$2y$10$old-alice" in secret and "carol:$2y$10$held-carol" in secret
    assert "'bob' left local-users-htpasswd while this run was working" in r.out
    assert r.state["replaced"][-1]["labels"] == {"keep": "me"}   # the rest of the Secret is kept
    if at == "replace":
        assert "changed while it was written; reading it again (1/5)" in r.out
        assert [c.split()[0] for c in r.oc].count("replace") == 2


def test_create_guest_stops_before_any_change_without_cpd_credentials(tree, env):
    r = env(f'"{tree}/{U}/create_guest_admin_users.sh" -n 1 --expires-in 7d', oc_state=_guest_state())
    assert r.returncode == 1, r.out
    assert "CPD_URL is not set" in r.stderr
    assert _writes(r) == [] and r.tla == []


def test_create_guest_records_guest_limit_before_a_later_step_aborts(tree, env, tmp_path):
    # The Software Hub step's guard stops the run (records unreadable by then); the guests' limit is already set.
    engine = _fake_engine(tmp_path, f"""import json, os
args = sys.argv[1:]
with open({str(tmp_path / 'tla.log')!r}, 'a') as f:
    f.write(json.dumps(args) + '\\n')
marker = {str(tmp_path / 'set-done')!r}
if args[0] == 'set':
    open(marker, 'w').close()
elif args[0] == 'guard':
    if os.path.exists(marker):
        sys.exit(3)
    names = args[args.index('--names') + 1].split(',')
    print('\\n'.join('%s none' % n for n in names if n))
""")
    # --keep-admin-groups: Software Hub isn't reachable here, so its dynamic-group check only warns.
    r = env(f'"{tree}/{U}/create_guest_admin_users.sh" -n 1 --template cp4d-editor --expires-in 7d --keep-admin-groups',
            oc_state=dict(_guest_state(), namespaces=[NS]), extra=dict(CPD_ENV, TLA_PY=engine))
    assert r.returncode == 1, r.out
    guest = r.state["groups"]["guest-cp4d-editors"][0]
    assert [c for c in r.tla if c[0] == "set"] == [
        ["set", "user", guest, "--expires-in", "7d", "--source-script", "create_guest_admin_users.sh",
         "--source-template", "cp4d-editor"]]
    assert "Stopped" in r.stderr


@pytest.mark.parametrize("case", ["missing", "present", "auto-off", "no-expiry", "install-fails"])
def test_recording_an_end_date_installs_a_missing_watcher_once(tree, env, tmp_path, case):
    stub = tmp_path / "stub_install_watcher.zsh"
    marker = tmp_path / "installed"
    stub.write_text("tla_watcher_install() { print -r -- x >> %s; %s }\n"
                    % (marker, "return 1;" if case == "install-fails" else "echo STUB-INSTALLED;"))
    extra = {"TLA_WATCHER_INSTALLER": str(stub)}
    if case == "auto-off":
        extra["TLA_AUTO_WATCHER"] = "false"
    args = "--no-expiry" if case == "no-expiry" else "--expires-in 7d"
    r = env(_source(tree, f"tla_cli set user alice {args}; tla_cli set user bob {args}"),
            oc_state={"namespaces": [NS], "cronjobs": ["tla-sweeper"] if case == "present" else []}, extra=extra)
    assert r.returncode == 0, r.out
    installs = marker.read_text().count("x") if marker.exists() else 0
    assert installs == (1 if case in ("missing", "install-fails") else 0)
    checks = [c for c in r.oc if " get cronjob tla-sweeper" in f" {c}"]
    assert len(checks) == (0 if case in ("auto-off", "no-expiry") else 1)
    assert [c[:2] for c in r.tla] == [["set", "user"], ["set", "user"]]
    if case == "install-fails":
        assert "Installing the watcher failed" in r.stderr


def test_create_guest_stops_before_any_change_when_admin_groups_cant_be_checked(tree, env):
    # Software Hub can't be reached, so its dynamic groups that give Administrator can't get the guest exclusion.
    r = env(f'"{tree}/{U}/create_guest_admin_users.sh" -n 1 --template cp4d-editor',
            oc_state=dict(_guest_state(), namespaces=[NS]), extra=CPD_ENV)
    assert r.returncode == 1, r.out
    assert "stopped before any change" in r.stderr
    assert "groups" not in r.state
    assert not any(c.startswith(("apply", "create", "adm", "patch", "label")) for c in r.oc)


@pytest.mark.parametrize("binding, rc", [("missing", 0), ("patch-fails", 1)])
def test_cluster_access_groups_records_group_limit_before_self_provisioners(tree, env, binding, rc):
    script = _cluster_access_script(tree)
    try:
        r = env(f'"{script}"', oc_state={"namespaces": [NS]}, extra={"FAKE_OC_SELF_PROVISIONERS": binding})
    finally:
        script.unlink()
    assert r.returncode == rc, r.out
    assert [c[:3] for c in r.tla if c[0] == "set"] == [["set", "group", "dca-team"], ["set", "group", "dca-students"]]
    if binding == "missing":
        assert "No self-provisioners ClusterRoleBinding on this cluster; nothing to disable." in r.out
        assert not any(c.startswith("patch") for c in r.oc)


@pytest.mark.parametrize("cmd", [
    f'"{{tree}}/{U}/create_guest_admin_users.sh" -n 2 --skip-softwarehub --expires-on 2026-02-30',
    f'"{{tree}}/{U}/create_guest_admin_users.sh" -n 0 --skip-softwarehub --group-expires-on 2026-13-01',
    f'"{{tree}}/{U}/set_htpasswd_users.sh" -u erin --expires-on 2026-02-30 --no-wait',
])
def test_preflight_engine_refuses_invalid_date_before_any_change(tree, env, cmd):
    # The real engine (dry run) reads the date; the shell check only looks at its form.
    r = env(cmd.format(tree=tree), oc_state=dict(_htpw_state(["alice"]), namespaces=[]),
            extra={"TLA_PY": str(ENGINE / "tla.py")})
    assert r.returncode == 1, r.out
    assert "The time-limit engine refuses this" in r.stderr and "not a valid date" in r.stderr
    assert _writes(r) == []
    assert r.state["secrets"][SECRET] == "alice:$2y$10$old-alice\n"


def test_preflight_refuses_end_in_the_past_without_a_terminal(tree, env):
    shutil.copy2(ENGINE / "tla_time.py", env.tmp / "tla_time.py")   # next to the fake engine (TLA_PY)
    r = env(f'"{tree}/{U}/create_guest_admin_users.sh" -n 1 --skip-softwarehub --expires-on 2025-12-31',
            oc_state=_guest_state(), extra={"TLA_NOW": "2026-11-30T12:00:00Z", "TLA_TZ": "UTC"})
    assert r.returncode == 1, r.out
    assert "ends 2025-12-31 23:59, in the past or before the next sweep" in r.stderr
    assert _writes(r) == []
    assert [c for c in r.tla if c[0] == "set"] == []
    ok = env(_source(tree, 'tla_end_soon 14d ""; tla_end_soon "" 2026-12-31; print -r -- END'),
             extra={"TLA_NOW": "2026-11-30T12:00:00Z", "TLA_TZ": "UTC"})
    assert ok.stdout == "END\n", ok.out


def test_tla_cli_exports_settings_the_config_did_not_export(tree, env, tmp_path):
    # The engine answers 'deactivated' only when it sees the same namespace and settings as the shell.
    engine = _fake_engine(tmp_path, """import os
args = sys.argv[1:]
seen = os.environ.get('TLA_NAMESPACE') == 'tla-prod' and os.environ.get('TLA_MAX_DURATION') == '90d' \\
    and os.environ.get('CPD_PASSWORD') == 'secret-pw'
names = args[args.index('--names') + 1].split(',')
print('\\n'.join('%s %s' % (n, 'deactivated' if seen else 'none') for n in names))
assert not any('secret-pw' in a for a in args)
""")
    body = ("TLA_NAMESPACE=tla-prod; TLA_MAX_DURATION=90d; CPD_PASSWORD=secret-pw; "
            'A=(alice); tla_guard_users A; print -r -- "KEPT=${A[*]}"')
    r = env(_source(tree, body), oc_state={"namespaces": ["tla-prod"]}, extra={"TLA_PY": engine})
    assert r.returncode == 0, r.out
    assert "KEPT=\n" in r.stdout and "'alice' was deactivated" in r.stdout


def test_guard_skips_user_whose_purged_record_the_local_copy_shows_deleted(tree, env):
    mirror = env.configs / "time_limited_access"
    _mirror_copy(mirror, "student1", state="deleted", expires_at="2026-09-01T00:00:00Z", on_expiry="delete")
    r = env(_source(tree, 'A=(student1 alice); tla_guard_users A; print -r -- "KEPT=${A[*]}"'),
            oc_state={"namespaces": [NS]}, extra={"TLA_NOW": "2026-11-30T12:00:00Z"})
    assert r.returncode == 0, r.out
    assert "KEPT=alice\n" in r.stdout
    assert "user 'student1' has no record on the cluster any more" in r.stdout
    assert f"delete {mirror / 'tla-u-student1-abcde.json'}" in r.stdout
