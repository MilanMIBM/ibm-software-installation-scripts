"""Shell side of time-limited access: the six wrapper scripts and the in-cluster watcher (install_watcher.zsh).

The wrappers run in a private copy of the repo (env_bootstrap.sh, source_env_setup.sh, src/helpers, the
time_limited_access_utils folder) against a throwaway config, with a fake `oc` on PATH and a fake engine
(TLA_PYTHON) that records its argv and environment. Nothing reaches a cluster or the network.
"""
import os
import shutil
import stat
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
TLA = REPO / "src/utilities/time_limited_access_utils"
ENGINE = TLA / "engine"
FIX_HELPERS = "scripts/install_cloud_pak_for_data/x_clean_or_debug_cp4d/cluster_fixes/in_cluster_fix_helpers.zsh"
WRAPPERS = ["manage_time_limited_access.sh", "extend_access.sh", "shorten_access.sh", "set_access_expiry.sh",
            "remove_access_expiry.sh", "list_access_expiry.sh"]
URL = "https://api.test.example:6443"
LABEL = "time-limited-access.ibm-install-scripts/component"

# Fake oc. Every call goes to $FAKE_DIR/calls; `apply` stdin is appended to $FAKE_DIR/applied.
#   FAKE_NOT_ADMIN=1    can-i answers no
#   FAKE_HTPW_IDP=name  the OAuth CR has an HTPasswd IdP using secret <name>
#   FAKE_CRON=1         the CronJob exists (watcher-status)
#   FAKE_JOB_STATUS=s   the last job's '{.status.failed}|<Failed reason>' (default: it succeeded)
#   FAKE_LOG=text       the job log (default '[INFO] sweep: 0 due')
#   FAKE_CRON_IV=d      the CronJob's sweep-interval annotation
#   FAKE_ENGINE_CM=s    the engine ConfigMap's '<name>|<engine-sha256>' (unset: it is missing)
FAKE_OC = r"""#!/bin/sh
printf '%s\n' "oc $*" >> "$FAKE_DIR/calls"
case "$*" in
  "whoami --show-server") echo "https://api.test.example:6443" ;;
  whoami) echo kube:admin ;;
  "auth can-i * * --all-namespaces") [ -n "${FAKE_NOT_ADMIN:-}" ] && echo no || echo yes ;;
  *"get oauth cluster"*) [ -n "${FAKE_HTPW_IDP:-}" ] && printf '%s\n' "$FAKE_HTPW_IDP" ;;
  *"get zenservices"*) printf 'cpd-operands\n' ;;
  *"get namespace cpd-operands"*) echo namespace/cpd-operands ;;
  *"get namespace time-limited-access"*) echo namespace/time-limited-access ;;
  *"get imagestream cli"*) echo image-registry.openshift-image-registry.svc:5000/openshift/cli ;;
  *"get cronjob tla-sweeper"*"jsonpath={.metadata.annotations"*) printf '%s' "${FAKE_CRON_IV:-}" ;;
  *"get cronjob tla-sweeper"*) [ -n "${FAKE_CRON:-}" ] && printf '%s' "*/15 * * * *|false|2026-11-30T10:00:00Z|2026-11-30T10:00:05Z|${FAKE_CRON_IV:-}" ;;
  *"get configmap tla-sweeper-script"*) printf '%s' "${FAKE_ENGINE_CM:-}" ;;
  *"get configmaps -l"*) printf 'tla-u-a-1 1 1d active\ntla-u-b-2 1 1d deactivated\ntla-u-c-3 1 1d active\n' ;;
  *"get jobs -l"*) [ -n "${FAKE_CRON:-}" ] && echo job.batch/tla-sweeper-29000000 ;;
  *"get job.batch/"*) printf '%s' "${FAKE_JOB_STATUS:-|}" ;;
  *" logs "*) printf '%s\n' "${FAKE_LOG:-[INFO] sweep: 0 due}" ;;
  *apply*) cat >> "$FAKE_DIR/applied"; printf -- '---\n' >> "$FAKE_DIR/applied" ;;
  *delete*) : ;;
  *get*) exit 1 ;;
esac
exit 0
"""
# Fake engine: records argv (one per line) and the environment, exits $FAKE_PY_RC.
FAKE_PY = r"""#!/bin/sh
: > "$FAKE_DIR/argv"
for a in "$@"; do printf '%s\n' "$a" >> "$FAKE_DIR/argv"; done
env > "$FAKE_DIR/env"
exit "${FAKE_PY_RC:-0}"
"""


def _exe(path, body):
    path.write_text(body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


@pytest.fixture(scope="module")
def sandbox(tmp_path_factory):
    root = tmp_path_factory.mktemp("tla-shell")
    (root / "bin").mkdir()
    _exe(root / "bin/oc", FAKE_OC)
    _exe(root / "fake_python", FAKE_PY)
    repo = root / "repo"
    for rel in ("scripts/source_env_setup.sh", "pyproject.toml", FIX_HELPERS):
        (repo / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO / rel, repo / rel)
    # env_bootstrap.sh that also records the multi-cluster policy the script set before loading it.
    (repo / "env_bootstrap.sh").write_text(
        'print -r -- "${MCM_SCRIPT_POLICY:-unset}" > "${FAKE_DIR}/policy"\n' + (REPO / "env_bootstrap.sh").read_text())
    shutil.copytree(REPO / "src/helpers", repo / "src/helpers", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(TLA, repo / "src/utilities/time_limited_access_utils",
                    ignore=shutil.ignore_patterns("__pycache__"))
    (repo / "configs/cp4d_config").mkdir(parents=True)
    (repo / "configs/cp4d_config/README.txt").write_text("placeholder\n")
    (root / "t_vars.sh").write_text(textwrap.dedent(f"""\
        export OCP_URL="{URL}"
        export OC_LOGIN="true"
        export OCP_USERNAME="kubeadmin"
        CPD_URL="https://cpd.apps.test.example"
        CPD_USERNAME="cpadmin"
        CPD_PASSWORD="not-a-real-password"
        PROJECT_CPD_INST_OPERANDS="cpd-operands"
        TLA_MAX_DURATION="180d"
    """))
    return root, repo


@pytest.fixture
def run(sandbox, tmp_path):
    root, repo = sandbox
    fake = tmp_path / "fake"
    fake.mkdir()

    def _run(script, *args, python="fake", stdin=None, **env):
        full_env = {
            "PATH": f"{root}/bin:/usr/bin:/bin", "HOME": str(tmp_path), "FAKE_DIR": str(fake),
            "ENV_TARGET": str(root / "t_vars.sh"), "ENV_SETUP_QUIET": "1", "_CP4D_PREP_DONE": "1",
            "MCM_STATE_FILE": str(tmp_path / "multi_cluster_management.sh"),
            "TLA_PYTHON": str(root / "fake_python") if python == "fake" else python,
            **env,
        }
        path = repo / "src/utilities/time_limited_access_utils" / script
        r = subprocess.run(["zsh", str(path), *args], env=full_env, capture_output=True, text=True,
                           input=stdin, timeout=60)

        def read(name):
            p = fake / name
            return p.read_text() if p.exists() else ""

        r.argv = read("argv").splitlines()
        r.env = dict(line.split("=", 1) for line in read("env").splitlines() if "=" in line)
        r.calls = read("calls").splitlines()
        r.applied = read("applied")
        r.policy = read("policy").strip()
        r.repo = repo
        return r

    return _run


def watcher_zsh(body, tmp, engine=ENGINE, **env):
    """install_watcher.zsh sourced on its own, with the fake oc, then <body>; returns (rc, stdout, stderr)."""
    (tmp / "bin").mkdir(exist_ok=True)
    _exe(tmp / "bin/oc", FAKE_OC)
    full_env = {"PATH": f"{tmp}/bin:/usr/bin:/bin", "HOME": str(tmp), "FAKE_DIR": str(tmp),
                "TLA_PYTHON": sys.executable, **env}
    script = f'set -euo pipefail; source "{engine}/install_watcher.zsh"; {body}'
    r = subprocess.run(["zsh", "-c", script], env=full_env, capture_output=True, text=True, timeout=60)
    return r.returncode, r.stdout, r.stderr


def render(*args, **env):
    """tla_watcher_install --print <args>; returns (rc, stdout, stderr)."""
    tmp = env.pop("tmp")
    return watcher_zsh(f'tla_watcher_install --print {" ".join(args)}', tmp, **env)


def engine_stamp(tmp, engine=ENGINE):
    rc, out, err = watcher_zsh("_tla_engine_stamp", tmp, engine=engine)
    assert rc == 0 and len(out.strip()) == 64, err
    return out.strip()


def parses_in_engine(argv):
    """The engine's own parser accepts <argv> (what the wrapper hands to tla.py after '-I tla.py')."""
    sys.path.insert(0, str(ENGINE))
    try:
        import tla
        tla.build_parser().parse_args(tla._join_negative_values(list(argv)))
    finally:
        sys.path.remove(str(ENGINE))


def docs_of(text):
    return [d for d in yaml.safe_load_all(text) if d]


# ---------------------------------------------------------------------------------------------------------------
# syntax and help
# ---------------------------------------------------------------------------------------------------------------
def test_zsh_syntax():
    for f in [TLA / w for w in WRAPPERS] + [ENGINE / "install_watcher.zsh"]:
        r = subprocess.run(["zsh", "-n", str(f)], capture_output=True, text=True)
        assert r.returncode == 0, f"{f.name}: {r.stderr}"


@pytest.mark.parametrize("script", WRAPPERS)
def test_help_prints_header_without_login(run, script):
    r = run(script, "--help")
    assert r.returncode == 0, r.stderr
    first = (TLA / script).read_text().splitlines()[8]
    assert r.stdout.splitlines()[0] == first[2:]
    assert "set -euo pipefail" not in r.stdout and "SCRIPT_DIR" not in r.stdout
    assert r.calls == [] and r.argv == []
    if script == "manage_time_limited_access.sh":
        assert "exit 3" in r.stdout and "TLA_SWEEPER_CPU_LIMIT" in r.stdout


def test_engine_command_help_goes_to_engine_without_login(run):
    r = run("manage_time_limited_access.sh", "extend", "--help")
    assert r.returncode == 0, r.stderr
    assert r.argv[1:] == [str(r.repo / "src/utilities/time_limited_access_utils/engine/tla.py"), "extend", "--help"]
    assert r.calls == []


def test_unknown_command_is_a_usage_error(run):
    r = run("manage_time_limited_access.sh", "frobnicate")
    assert r.returncode == 2
    assert "Unknown command" in r.stderr and r.argv == []


# ---------------------------------------------------------------------------------------------------------------
# wrappers -> engine
# ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("script,args,verb,policy", [
    ("extend_access.sh", ["guestuser_8a3e", "--days", "30"], "extend", "confirm"),
    ("shorten_access.sh", ["guestuser_8a3e", "--by", "-5d"], "shorten", "confirm"),
    ("set_access_expiry.sh", ["guestuser_8a3e", "--on", "2027-01-15"], "set-expiry", "confirm"),
    ("remove_access_expiry.sh", ["--group", "guest-cp4d-editors", "--with-members"], "remove-expiry", "confirm"),
    ("list_access_expiry.sh", ["--expiring-within", "7d"], "list", "allow"),
])
def test_one_job_scripts_call_their_verb(run, script, args, verb, policy):
    r = run(script, *args)
    assert r.returncode == 0, r.stderr
    engine = str(r.repo / "src/utilities/time_limited_access_utils/engine/tla.py")
    assert r.argv == ["-I", engine, verb, *args]
    assert r.policy == policy
    assert r.env["TLA_SOURCE_SCRIPT"] == script
    assert r.env["TLA_LOCAL_MIRROR_DIR"] == str(r.repo / "configs/openshift_config/time_limited_access")
    # Config values the engine needs reach it even when the config did not export them.
    for k, v in {"CPD_URL": "https://cpd.apps.test.example", "CPD_USERNAME": "cpadmin",
                 "PROJECT_CPD_INST_OPERANDS": "cpd-operands", "OCP_USERNAME": "kubeadmin",
                 "TLA_MAX_DURATION": "180d"}.items():
        assert r.env.get(k) == v, k
    assert r.env.get("CPD_PASSWORD") == "not-a-real-password"
    assert "not-a-real-password" not in r.stdout + r.stderr
    assert "oc auth can-i * * --all-namespaces" in r.calls


@pytest.mark.parametrize("args,policy", [
    (["delete", "guestuser_8a3e", "--now", "--yes"], "confirm"),
    (["show", "guestuser_8a3e"], "allow"),
])
def test_manage_passes_args_through_with_per_command_policy(run, args, policy):
    r = run("manage_time_limited_access.sh", *args)
    assert r.returncode == 0, r.stderr
    assert r.argv[2:] == args
    assert r.policy == policy
    assert r.env["TLA_SOURCE_SCRIPT"] == "manage_time_limited_access.sh"


@pytest.mark.parametrize("args,engine_argv", [
    (["--dry-run", "sweep"], ["sweep", "--dry-run"]),
    (["--yes", "delete", "guestuser_x"], ["delete", "guestuser_x", "--yes"]),
    (["--force", "set", "user", "x", "--expires-in", "14d"], ["set", "user", "x", "--expires-in", "14d", "--force"]),
    (["--yes", "--days", "3", "extend", "a,b"], ["extend", "a,b", "--yes", "--days", "3"]),
    (["--group", "g", "--yes", "extend", "--days", "3"], ["extend", "--days", "3", "--group", "g", "--yes"]),
    (["--by", "-5d", "shorten", "guestuser_x"], ["shorten", "guestuser_x", "--by", "-5d"]),
    (["--tz", "UTC", "-q", "list", "--state", "active"], ["list", "--state", "active", "--tz", "UTC", "-q"]),
])
def test_options_before_the_command_reach_the_engine_after_it(run, args, engine_argv):
    # Regression: options before the command went to tla.py before the command, where argparse only
    # takes the global ones: '--yes delete x' logged in, synced the credentials files, then exit 2.
    r = run("manage_time_limited_access.sh", *args)
    assert r.returncode == 0, r.stderr
    assert r.argv[2:] == engine_argv
    parses_in_engine(engine_argv)


def test_offline_before_the_command_needs_no_login(run):
    r = run("manage_time_limited_access.sh", "--offline", "list")
    assert r.returncode == 0, r.stderr
    assert r.argv[2:] == ["list", "--offline"]
    assert r.calls == [] and "Offline" in r.stderr


def test_list_offline_needs_no_login(run):
    r = run("list_access_expiry.sh", "--offline")
    assert r.returncode == 0, r.stderr
    assert r.argv[2:] == ["list", "--offline"]
    assert r.calls == []
    assert "Offline" in r.stderr and r.stdout == ""


def test_engine_exit_code_is_kept(run):
    r = run("extend_access.sh", "guestuser_8a3e", "--days", "3", FAKE_PY_RC="3")
    assert r.returncode == 3


def test_not_cluster_admin_stops_before_the_engine(run):
    r = run("extend_access.sh", "guestuser_8a3e", "--days", "3", FAKE_NOT_ADMIN="1")
    assert r.returncode == 1
    assert "not a cluster-admin" in r.stderr
    assert r.argv == []


# ---------------------------------------------------------------------------------------------------------------
# watcher: rendering and RBAC
# ---------------------------------------------------------------------------------------------------------------
def test_render_objects_and_cronjob(tmp_path):
    rc, out, err = render(tmp=tmp_path, FAKE_HTPW_IDP="my-htpw", OCP_USERNAME="o'brien")
    assert rc == 0, err
    docs = docs_of(out)
    kinds = [(d["kind"], d["metadata"].get("namespace")) for d in docs]
    assert ("Namespace", None) in kinds and ("ServiceAccount", "time-limited-access") in kinds
    assert ("ClusterRole", None) in kinds and ("ClusterRoleBinding", None) in kinds
    for ns in ("time-limited-access", "openshift-config", "cpd-operands"):
        assert ("Role", ns) in kinds and ("RoleBinding", ns) in kinds
    for d in docs:
        if d["kind"] != "Namespace":
            assert d["metadata"]["labels"][LABEL] == "sweeper", d["kind"]

    cron = next(d for d in docs if d["kind"] == "CronJob")
    spec = cron["spec"]
    assert spec["schedule"] == "*/15 * * * *"
    assert (spec["concurrencyPolicy"], spec["startingDeadlineSeconds"]) == ("Forbid", 3600)
    assert (spec["successfulJobsHistoryLimit"], spec["failedJobsHistoryLimit"]) == (3, 3)
    job = spec["jobTemplate"]["spec"]
    assert job["ttlSecondsAfterFinished"] == 86400
    assert (job["backoffLimit"], job["activeDeadlineSeconds"]) == (0, 1500)
    pod = job["template"]["spec"]
    assert pod["serviceAccountName"] == "tla-sweeper" and pod["restartPolicy"] == "Never"
    c = pod["containers"][0]
    assert c["command"] == ["python3", "-I", "/fix/tla.py"]
    assert c["args"] == ["sweep", "--mode", "pod", "--namespace", "time-limited-access"]
    env = {e["name"]: e["value"] for e in c["env"]}
    assert env["TLA_SWH_NAMESPACE"] == "cpd-operands" and env["HTPASSWD_SECRET_NAME"] == "my-htpw"
    assert env["OCP_USERNAME"] == "o'brien"
    assert pod["volumes"][0]["configMap"]["name"] == "tla-sweeper-script"
    assert c["volumeMounts"][0]["mountPath"] == "/fix"
    # Its own resources, not cluster_fix_pod_spec's (10m/64Mi, 200m/256Mi), which other fixes keep.
    assert c["resources"] == {"requests": {"cpu": "50m", "memory": "128Mi"},
                              "limits": {"cpu": "1", "memory": "512Mi"}}
    assert "requests: {cpu: 10m, memory: 64Mi}" in (REPO / FIX_HELPERS).read_text()

    cm = next(d for d in docs if d["kind"] == "ConfigMap")
    assert cm["metadata"]["name"] == "tla-sweeper-script"
    assert sorted(cm["data"]) == sorted(p.name for p in ENGINE.glob("*.py"))
    assert cm["data"]["tla.py"] == (ENGINE / "tla.py").read_text()


def test_rbac_is_removal_only(tmp_path):
    rc, out, err = render(tmp=tmp_path)
    assert rc == 0, err
    roles = [d for d in docs_of(out) if d["kind"] in ("ClusterRole", "Role")]
    assert roles
    for role in roles:
        for rule in role["rules"]:
            verbs = set(rule["verbs"])
            assert not verbs & {"bind", "escalate", "impersonate", "*"}, rule
            assert "*" not in rule["resources"] and "*" not in rule.get("apiGroups", []), rule
    cluster = next(r for r in roles if r["kind"] == "ClusterRole")
    for rule in cluster["rules"]:
        assert not set(rule["verbs"]) & {"create", "patch"}, rule
    by_ns = {r["metadata"]["namespace"]: r for r in roles if r["kind"] == "Role"}
    htpw = by_ns["openshift-config"]["rules"][0]
    # No HTPasswd IdP on the cluster: scoped to the default secret name anyway.
    assert htpw["resourceNames"] == ["local-users-htpasswd"]
    assert set(htpw["verbs"]) == {"get", "update", "patch"}
    swh = by_ns["cpd-operands"]["rules"][0]
    assert swh["resourceNames"] == ["platform-auth-idp-credentials"] and swh["verbs"] == ["get"]


def test_rbac_covers_what_the_adapters_read(tmp_path):
    rc, out, err = render(tmp=tmp_path)
    assert rc == 0, err
    cluster = next(d for d in docs_of(out) if d["kind"] == "ClusterRole")

    def verbs(group, resource):
        return {v for r in cluster["rules"] if group in r["apiGroups"] and resource in r["resources"]
                for v in r["verbs"]}
    # softwarehub.applies() runs 'oc get zenservice -A'.
    assert {"get", "list"} <= verbs("zen.cpd.ibm.com", "zenservices")
    for res in ("rolebindings", "clusterrolebindings"):
        assert {"get", "list", "delete"} <= verbs("rbac.authorization.k8s.io", res)
        # Shared-binding edits are meant to fail in the pod and wait for a local run.
        assert not verbs("rbac.authorization.k8s.io", res) & {"update", "patch"}
    assert {"get", "list", "delete"} <= verbs("", "namespaces")
    assert {"get", "list"} <= verbs("user.openshift.io", "identities")
    assert {"get"} <= verbs("admissionregistration.k8s.io", "validatingadmissionpolicies")
    # An expired group record runs 'oc delete group' before its policy, workspace and member
    # cascade, so without delete on groups none of those ever run in the pod.
    assert {"get", "list", "update", "delete"} <= verbs("user.openshift.io", "groups")


def test_rbac_grants_delete_on_every_kind_the_openshift_adapter_deletes(tmp_path):
    """Every literal kind tla_openshift.py passes to a delete call must be deletable by the
    sweeper's ClusterRole, or the pod leaves that record pending forever (Forbidden)."""
    import re
    src = (ENGINE / "tla_openshift.py").read_text()
    kinds = set(re.findall(r'(?:self\._delete|ctx\.kube\.delete)\(\s*(?:ctx,\s*)?"([a-z]+)"', src))
    assert {"group", "user", "identity", "namespace", "oauthaccesstoken",
            "validatingadmissionpolicy", "validatingadmissionpolicybinding"} <= kinds, kinds
    resource = {
        "group": ("user.openshift.io", "groups"),
        "user": ("user.openshift.io", "users"),
        "identity": ("user.openshift.io", "identities"),
        "namespace": ("", "namespaces"),
        "oauthaccesstoken": ("oauth.openshift.io", "oauthaccesstokens"),
        "validatingadmissionpolicy": ("admissionregistration.k8s.io", "validatingadmissionpolicies"),
        "validatingadmissionpolicybinding": ("admissionregistration.k8s.io",
                                             "validatingadmissionpolicybindings"),
    }
    assert kinds <= set(resource), "map the new kind(s) to a resource: %s" % (kinds - set(resource))
    rc, out, err = render(tmp=tmp_path)
    assert rc == 0, err
    cluster = next(d for d in docs_of(out) if d["kind"] == "ClusterRole")
    missing = [k for k in sorted(kinds)
               if not any(resource[k][0] in r["apiGroups"] and resource[k][1] in r["resources"]
                          and "delete" in r["verbs"] for r in cluster["rules"])]
    assert not missing, "ClusterRole lacks delete on: %s" % missing


def test_render_options(tmp_path):
    rc, out, err = render("--schedule", "'0 * * * *'", "--no-workspace-delete", tmp=tmp_path,
                          HTPASSWD_SECRET_NAME="team-htpw")
    assert rc == 0, err
    docs = docs_of(out)
    assert next(d for d in docs if d["kind"] == "CronJob")["spec"]["schedule"] == "0 * * * *"
    cluster = next(d for d in docs if d["kind"] == "ClusterRole")
    ns_rule = next(r for r in cluster["rules"] if r["resources"] == ["namespaces"])
    assert "delete" not in ns_rule["verbs"]
    role = next(d for d in docs if d["kind"] == "Role" and d["metadata"]["namespace"] == "openshift-config")
    assert role["rules"][0]["resourceNames"] == ["team-htpw"]
    rc, _, err = render("--schedule", "'every 15 minutes'", tmp=tmp_path)
    assert rc == 2 and "five cron fields" in err


def test_render_resource_overrides(tmp_path):
    rc, out, err = render(tmp=tmp_path, TLA_SWEEPER_CPU_LIMIT="1500m", TLA_SWEEPER_MEMORY_LIMIT="1Gi")
    assert rc == 0, err
    cron = next(d for d in docs_of(out) if d["kind"] == "CronJob")
    res = cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]["resources"]
    assert res == {"requests": {"cpu": "50m", "memory": "128Mi"}, "limits": {"cpu": "1500m", "memory": "1Gi"}}
    for var, bad in (("TLA_SWEEPER_CPU_LIMIT", "1 cpu"), ("TLA_SWEEPER_MEMORY_LIMIT", "512Mi}")):
        rc, out, err = render(tmp=tmp_path, **{var: bad})
        assert rc != 0 and var in err, (var, err)
        assert "kind: CronJob" not in out


# ---------------------------------------------------------------------------------------------------------------
# watcher: install, uninstall, status through the wrapper
# ---------------------------------------------------------------------------------------------------------------
def test_install_watcher_applies_and_warns(run):
    r = run("manage_time_limited_access.sh", "install-watcher", python=sys.executable)
    assert r.returncode == 0, r.stderr
    assert r.policy == "confirm"
    applies = [c for c in r.calls if " apply " in c]
    assert len(applies) == 2 and "--server-side" in applies[1]
    kinds = {d["kind"] for d in docs_of(r.applied)}
    assert {"CronJob", "ClusterRole", "ConfigMap", "Namespace"} <= kinds
    assert "ADD members" in r.stdout  # the blast-radius note
    assert "not-a-real-password" not in r.applied + r.stdout + r.stderr


def test_uninstall_keeps_records_unless_purged(run):
    r = run("manage_time_limited_access.sh", "uninstall-watcher")
    assert r.returncode == 0, r.stderr
    assert r.policy == "confirm"
    deletes = [c for c in r.calls if " delete " in c]
    assert any("cronjob,job,configmap,serviceaccount" in c and f"-l {LABEL}=sweeper" in c for c in deletes)
    assert any("clusterrole,clusterrolebinding" in c for c in deletes)
    assert not any("delete namespace" in c for c in deletes)

    # The fake's call log is per test: only look at what each run added.
    seen = len(r.calls)
    r = run("manage_time_limited_access.sh", "uninstall-watcher", "--purge-records", stdin="")
    assert r.returncode == 1 and "--yes" in r.stderr
    assert not any(" delete " in c for c in r.calls[seen:])

    seen = len(r.calls)
    r = run("manage_time_limited_access.sh", "uninstall-watcher", "--purge-records", "--yes")
    assert r.returncode == 0, r.stderr
    assert any("delete namespace time-limited-access" in c for c in r.calls[seen:])


def test_dry_run_before_watcher_command_is_kept(run):
    # Regression: options before the command word used to be dropped for watcher commands, so
    # '--dry-run uninstall-watcher --purge-records --yes' deleted the namespace for real.
    r = run("manage_time_limited_access.sh", "--dry-run", "uninstall-watcher", "--purge-records", "--yes")
    assert r.returncode == 0, r.stderr
    deletes = [c for c in r.calls if " delete " in c]
    assert any("delete namespace time-limited-access" in c for c in deletes)
    assert deletes and all("--dry-run=server" in c for c in deletes), deletes

    seen = len(r.calls)
    r = run("manage_time_limited_access.sh", "--dry-run", "install-watcher", python=sys.executable)
    assert r.returncode == 0, r.stderr
    applies = [c for c in r.calls[seen:] if " apply " in c]
    assert len(applies) == 2 and all("--dry-run=server" in c for c in applies), applies

    # An option the watcher command doesn't know, before or after the command, stops it before the login.
    for args in (["--bogus", "uninstall-watcher", "--purge-records", "--yes"],
                 ["uninstall-watcher", "--purge-records", "--yes", "--schedule", "x"],
                 ["install-watcher", "--schedule"]):
        seen = len(r.calls)
        r = run("manage_time_limited_access.sh", *args)
        assert r.returncode == 2 and "[ERROR]" in r.stderr, (args, r.stderr)
        assert r.calls[seen:] == [], args


def test_engine_globals_before_a_watcher_command(run):
    # Regression: --namespace, --tz and -q before a watcher command were rejected after the login.
    r = run("manage_time_limited_access.sh", "-q", "--tz", "UTC", "watcher-status")
    assert r.returncode == 0, r.stderr
    seen = len(r.calls)
    r = run("manage_time_limited_access.sh", "--namespace", "other-tla", "uninstall-watcher")
    assert r.returncode == 0, r.stderr
    deletes = [c for c in r.calls[seen:] if " delete " in c]
    assert any(c.startswith("oc -n other-tla delete cronjob,job,configmap,serviceaccount") for c in deletes), deletes
    assert not any("-n time-limited-access" in c for c in deletes)


def test_install_watcher_help_lists_every_option(run):
    r = run("manage_time_limited_access.sh", "install-watcher", "--help")
    assert r.returncode == 0 and r.calls == []
    for opt in ("--schedule", "--no-workspace-delete", "--print", "--dry-run", "--purge-records", "--dry-sweep"):
        assert opt in r.stdout, opt
    assert "No deactivated user or group can be" in r.stdout


def test_watcher_status(run):
    r = run("manage_time_limited_access.sh", "watcher-status")
    assert r.returncode == 0, r.stderr
    assert r.policy == "allow"
    assert "not installed" in r.stdout
    r = run("manage_time_limited_access.sh", "watcher-status", FAKE_CRON="1")
    assert r.returncode == 0, r.stderr
    assert "*/15 * * * *" in r.stdout and "2026-11-30T10:00:05Z" in r.stdout
    assert "2 active, 1 deactivated" in r.stdout
    assert "sweep: 0 due" in r.stdout
    assert "Failed" not in r.stderr and "kept pending" not in r.stderr

    # Exit 3 from a shared binding the pod may not change: the hint names the local sweep.
    log = "[ERROR]   openshift: deactivate failed: AdapterError: x (kept pending; retried at the next sweep)"
    r = run("manage_time_limited_access.sh", "watcher-status", FAKE_CRON="1", FAKE_JOB_STATUS="1|BackoffLimitExceeded",
            FAKE_LOG=log)
    assert r.returncode == 0, r.stderr
    assert "kept pending" in r.stdout
    assert "ended Failed (BackoffLimitExceeded)" in r.stderr
    assert "manage_time_limited_access.sh sweep" in r.stderr and "cluster-admin" in r.stderr

    # Failed for another reason: no pending hint; a deadline names the limit.
    r = run("manage_time_limited_access.sh", "watcher-status", FAKE_CRON="1", FAKE_JOB_STATUS="1|DeadlineExceeded")
    assert r.returncode == 0, r.stderr
    assert "ended Failed (DeadlineExceeded)" in r.stderr and "1500s" in r.stderr
    assert "kept pending" not in r.stdout + r.stderr


def test_purge_records_removes_the_local_copy(run, tmp_path):
    # Regression: a purge left the local copies, which the hooks later read as records the watcher
    # acted on once a new 'set' made the namespace again (live users treated as deleted).
    mirror = tmp_path / "mirror"
    mirror.mkdir()
    for name in ("tla-u-dave-1.json", "tla-u-erin-2.json", "tla-u-erin-2.json.tmp"):
        (mirror / name).write_text("{}")
    (mirror / "notes.txt").write_text("keep")
    r = run("manage_time_limited_access.sh", "uninstall-watcher", "--purge-records", "--yes", "--dry-run",
            TLA_LOCAL_MIRROR_DIR=str(mirror))
    assert r.returncode == 0, r.stderr
    assert "would remove 3 local record copies" in r.stdout
    assert len(list(mirror.iterdir())) == 4
    r = run("manage_time_limited_access.sh", "uninstall-watcher", "--purge-records", "--yes",
            TLA_LOCAL_MIRROR_DIR=str(mirror))
    assert r.returncode == 0, r.stderr
    assert sorted(p.name for p in mirror.iterdir()) == ["notes.txt"]
    assert "Removed 3 local record copies" in r.stdout
    # Without a purge the copies stay.
    (mirror / "tla-u-dave-1.json").write_text("{}")
    r = run("manage_time_limited_access.sh", "uninstall-watcher", TLA_LOCAL_MIRROR_DIR=str(mirror))
    assert r.returncode == 0, r.stderr
    assert (mirror / "tla-u-dave-1.json").exists()
    # The refusal without --yes says what is lost.
    r = run("manage_time_limited_access.sh", "uninstall-watcher", "--purge-records", stdin="",
            TLA_LOCAL_MIRROR_DIR=str(mirror))
    assert r.returncode == 1 and "local copy" in r.stderr
    assert (mirror / "tla-u-dave-1.json").exists()


def test_engine_configmap_is_stamped_and_status_compares(run, tmp_path):
    # Regression: nothing showed that the sweeper ran an older engine than the local code.
    stamp = engine_stamp(tmp_path)
    rc, out, err = render(tmp=tmp_path)
    assert rc == 0, err
    cm = next(d for d in docs_of(out) if d["kind"] == "ConfigMap")
    assert cm["metadata"]["annotations"]["time-limited-access.ibm-install-scripts/engine-sha256"] == stamp
    # The stamp follows the engine's content.
    rc, out, _ = watcher_zsh('TLA_WATCHER_ENGINE_DIR=$(mktemp -d); cp "' + str(ENGINE) + '"/*.py '
                             '"' + str(ENGINE) + '/install_watcher.zsh" $TLA_WATCHER_ENGINE_DIR/; '
                             'echo "# changed" >> $TLA_WATCHER_ENGINE_DIR/tla.py; _tla_engine_stamp', tmp_path)
    assert rc == 0 and out.strip() and out.strip() != stamp

    status = dict(python=sys.executable, FAKE_CRON="1")
    # The sandbox's copy of the code (the repo's may change while the tests run).
    sandbox_engine = run("manage_time_limited_access.sh", "--help").repo / "src/utilities/time_limited_access_utils/engine"
    stamp = engine_stamp(tmp_path, engine=sandbox_engine)
    r = run("manage_time_limited_access.sh", "watcher-status", FAKE_ENGINE_CM=f"tla-sweeper-script|{stamp}", **status)
    assert r.returncode == 0, r.stderr
    assert f"engine:        {stamp[:12]} (same as this checkout)" in r.stdout
    assert "[WARN]" not in r.stderr
    r = run("manage_time_limited_access.sh", "watcher-status", FAKE_ENGINE_CM="tla-sweeper-script|" + "0" * 64,
            **status)
    assert r.returncode == 0, r.stderr
    assert "other code than this checkout" in r.stderr and "install-watcher" in r.stderr
    r = run("manage_time_limited_access.sh", "watcher-status", FAKE_ENGINE_CM="tla-sweeper-script|", **status)
    assert "older version" in r.stderr and "not stamped" in r.stdout
    r = run("manage_time_limited_access.sh", "watcher-status", **status)
    assert "is missing" in r.stderr


@pytest.mark.parametrize("schedule,gap", [
    ("*/15 * * * *", "15m"), ("0 */6 * * *", "6h"), ("5,35 * * * *", "30m"), ("0 9,17 * * *", "16h"),
    ("*/7 * * * *", "7m"), ("@hourly", "1h"), ("@daily", "1d"), ("30 2 * * *", "1d"),
    ("0 9 * * 1-5", ""), ("0 0 1 * *", ""), ("bad * * * *", ""),
])
def test_schedule_gap(tmp_path, schedule, gap):
    rc, out, err = watcher_zsh(f"_tla_schedule_gap '{schedule}'", tmp_path)
    assert rc == 0, err
    assert out.strip() == gap


def test_schedule_sets_the_engines_sweep_interval(tmp_path):
    # Regression: --schedule never reached TLA_SWEEP_INTERVAL, so the engine kept saying 'within 15 minutes'.
    def cron(out):
        return next(d for d in docs_of(out) if d["kind"] == "CronJob")

    def pod_env(c):
        cont = c["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][0]
        return {e["name"]: e["value"] for e in cont["env"]}
    key = "time-limited-access.ibm-install-scripts/sweep-interval"
    rc, out, err = render("--schedule", "'0 */6 * * *'", tmp=tmp_path)
    assert rc == 0, err
    assert cron(out)["metadata"]["annotations"][key] == "6h" and pod_env(cron(out))["TLA_SWEEP_INTERVAL"] == "6h"
    assert "[WARN]" not in err
    rc, out, err = render(tmp=tmp_path)
    assert cron(out)["metadata"]["annotations"][key] == "15m"
    # A day field: can't tell; the configured value is used, with a warning.
    rc, out, err = render("--schedule", "'0 9 * * 1-5'", tmp=tmp_path)
    assert rc == 0, err
    assert "annotations" not in cron(out)["metadata"] and "TLA_SWEEP_INTERVAL" not in pod_env(cron(out))
    assert "Can't tell how often" in err and "TLA_SWEEP_INTERVAL" in err
    rc, out, err = render("--schedule", "'0 9 * * 1-5'", tmp=tmp_path, TLA_SWEEP_INTERVAL="3d")
    assert cron(out)["metadata"]["annotations"][key] == "3d"
    # A configured value that disagrees with the schedule: warned; the pod gets the schedule's.
    rc, out, err = render("--schedule", "'0 * * * *'", tmp=tmp_path, TLA_SWEEP_INTERVAL="15m")
    assert rc == 0, err
    assert pod_env(cron(out))["TLA_SWEEP_INTERVAL"] == "1h"
    assert "TLA_SWEEP_INTERVAL is 15m" in err and "every 1h" in err


def test_engine_commands_read_the_sweep_interval_from_the_cronjob(run):
    r = run("extend_access.sh", "guestuser_8a3e", "--days", "3", FAKE_CRON_IV="6h")
    assert r.returncode == 0, r.stderr
    assert r.env.get("TLA_SWEEP_INTERVAL") == "6h"
    # The config (or environment) wins.
    r = run("extend_access.sh", "guestuser_8a3e", "--days", "3", FAKE_CRON_IV="6h", TLA_SWEEP_INTERVAL="30m")
    assert r.env.get("TLA_SWEEP_INTERVAL") == "30m"
    # No watcher, or a value that isn't a duration: the engine's default.
    r = run("extend_access.sh", "guestuser_8a3e", "--days", "3", FAKE_CRON_IV="6 hours")
    assert "TLA_SWEEP_INTERVAL" not in r.env
    r = run("manage_time_limited_access.sh", "watcher-status", FAKE_CRON="1", FAKE_CRON_IV="6h")
    assert "interval:      6h" in r.stdout


def test_install_watcher_print_has_clean_stdout(run):
    r = run("manage_time_limited_access.sh", "install-watcher", "--print", python=sys.executable)
    assert r.returncode == 0, r.stderr
    assert r.stdout.startswith("apiVersion: v1")
    assert {d["kind"] for d in docs_of(r.stdout)} >= {"CronJob", "ConfigMap"}
    assert not [c for c in r.calls if " apply " in c]
