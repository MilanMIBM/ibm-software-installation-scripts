"""Confluent CLI Job helper + x.6 utility (contract .claude/plans/confluent-addons-wave2/README.md section 4.2).

ccj_render / ccj_run are called from zsh with the repo's helper sourced and the fake oc of tests/fakes/confluent
first on PATH. x.6 runs in a temp copy of the repo with a generated confluent_vars.sh. Nothing reaches a cluster.
"""

import json
import os
import shutil
import subprocess
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
FAKE_TOOL = REPO / "tests/fakes/confluent/fake_tool.py"
HELPER = REPO / "src/helpers/confluent_cli_job.sh"
F = "scripts/install_confluent_platform/install_confluent_platform_flink_addon"
X6 = f"{F}/utility_scripts_confluent_flink/x.6_flink_cli_job.sh"
CLI_IMAGE = "confluentinc/confluent-cli:4.84.0"
WRITE_VERBS = {"apply", "create", "delete", "patch", "label", "annotate", "adm", "secrets", "exec", "rollout",
               "wait", "set", "scale", "replace"}


def _env(home, **extra):
    env = {"HOME": str(home), "PATH": f"{home / 'bin'}:/usr/bin:/bin", "TMPDIR": f"{home / 'tmp'}/",
           "LANG": "en_US.UTF-8", "TZ": "UTC", "PYTHONDONTWRITEBYTECODE": "1", "FAKE_LOG": str(home / "calls.log")}
    env.update(extra)
    return env


@pytest.fixture
def zsh(tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "tmp").mkdir()
    for name in ("oc", "kubectl", "sleep"):
        (tmp_path / "bin" / name).symlink_to(FAKE_TOOL)

    def _run(body, responses=None, **extra):
        log = tmp_path / "calls.log"
        if log.exists():
            log.unlink()
        env = _env(tmp_path, **extra)
        if responses is not None:
            path = tmp_path / "responses.json"
            path.write_text(json.dumps(responses))
            counts = Path(str(path) + ".counts")
            if counts.exists():
                counts.unlink()
            env["FAKE_RESPONSES"] = str(path)
        r = subprocess.run(["zsh", "-c", f"set -euo pipefail; source {HELPER}; {body}"], cwd=tmp_path, env=env,
                           capture_output=True, text=True, timeout=120, check=False)
        r.calls = log.read_text().splitlines() if log.exists() else []
        r.writes = [c for c in r.calls if c.split()[0] in ("oc", "kubectl") and c.split()[1] in WRITE_VERBS]
        return r

    _run.dir = tmp_path
    return _run


def _manifest(text):
    doc = json.loads(text)
    assert doc["kind"] == "List"
    cm, job = doc["items"]
    return cm, job


# ---------------------------------------------------------------------------------------------------------------
# ccj_render
# ---------------------------------------------------------------------------------------------------------------
def test_render_job_shape_is_restricted_v2_compatible(zsh):
    (zsh.dir / "pool.json").write_text('{"a": 1}\n')
    r = zsh("ccj_render team-ns --name pool-list --command 'confluent flink compute-pool list' --file pool.json "
            "--env A=b --env TOKEN=secret:cmf-creds/token --timeout 120",
            PROJECT_CONFLUENT_FLINK="confluent-flink")
    assert r.returncode == 0, r.stderr
    assert r.calls == []
    cm, job = _manifest(r.stdout)
    labels = {"app.kubernetes.io/part-of": "confluent", "app.kubernetes.io/name": "confluent-cli",
              "confluent.ibm-scripts/addon": "cli-job"}
    assert cm["metadata"] == {"name": "pool-list-files", "namespace": "team-ns", "labels": labels}
    assert cm["data"] == {"run.sh": "set -e\nconfluent flink compute-pool list\n", "pool.json": '{"a": 1}\n'}
    assert job["apiVersion"] == "batch/v1" and job["metadata"]["labels"] == labels
    spec = job["spec"]
    assert spec["backoffLimit"] == 0 and spec["ttlSecondsAfterFinished"] == 3600
    assert spec["activeDeadlineSeconds"] == 120
    pod = spec["template"]["spec"]
    assert pod["restartPolicy"] == "Never" and pod["automountServiceAccountToken"] is False
    assert "imagePullSecrets" not in pod
    c = pod["containers"][0]
    assert c["image"] == CLI_IMAGE
    assert c["command"] == ["/bin/sh", "-c"] and c["args"] == ["exec /bin/sh /work/run.sh"]
    assert c["workingDir"] == "/work"
    sc = c["securityContext"]
    assert sc == {"allowPrivilegeEscalation": False, "runAsNonRoot": True, "capabilities": {"drop": ["ALL"]},
                  "seccompProfile": {"type": "RuntimeDefault"}}
    assert "runAsUser" not in json.dumps(job)
    assert c["env"] == [
        {"name": "HOME", "value": "/tmp"},
        {"name": "CONFLUENT_CMF_URL", "value": "http://cmf-service.confluent-flink.svc.cluster.local:80"},
        {"name": "A", "value": "b"},
        {"name": "TOKEN", "valueFrom": {"secretKeyRef": {"name": "cmf-creds", "key": "token"}}}]
    assert pod["volumes"] == [{"name": "work", "configMap": {"name": "pool-list-files", "defaultMode": 0o555}}]
    assert c["volumeMounts"] == [{"name": "work", "mountPath": "/work", "readOnly": True}]


def test_render_cmf_url_image_override_script_and_binary_file(zsh):
    (zsh.dir / "run-me.sh").write_text("confluent flink environment list\nconfluent flink compute-pool list\n")
    (zsh.dir / "blob.bin").write_bytes(b"\xff\x00\xfe")
    r = zsh("ccj_render ns1 --name s --script run-me.sh --file blob.bin --pull-secret pull",
            CONFLUENT_CLI_IMAGE="mirror.local/confluent-cli:4.84.0", FLINK_CMF_SERVICE="cmf", FLINK_CMF_PORT="8080")
    assert r.returncode == 0, r.stderr
    cm, job = _manifest(r.stdout)
    assert cm["data"]["run.sh"].startswith("confluent flink environment list\n")
    assert cm["binaryData"] == {"blob.bin": "/wD+"}
    pod = job["spec"]["template"]["spec"]
    assert pod["containers"][0]["image"] == "mirror.local/confluent-cli:4.84.0"
    assert pod["imagePullSecrets"] == [{"name": "pull"}]
    assert {"name": "CONFLUENT_CMF_URL", "value": "http://cmf.ns1.svc.cluster.local:8080"} in pod["containers"][0]["env"]


@pytest.mark.parametrize("args, message", [
    ("ns --command x", "--name '' must be a lowercase DNS label"),
    ("ns --name Bad --command x", "must be a lowercase DNS label"),
    ("ns --name a", "exactly one of --command or --script"),
    ("ns --name a --command x --script y", "exactly one of --command or --script"),
    ("ns --name a --script missing.sh", "is not readable"),
    ("ns --name a --command x --timeout 0", "positive number"),
    ("ns --name a --command x --file nope", "is not a readable file"),
    ("ns --name a --command x --env 1A=b", "must look like NAME=value"),
    ("ns --name a --command x --env A=secret:Bad", "secret:<secret-name>/<key>"),
    ("ns --name a --command x --wat", "unknown option '--wat'"),
    ("ns --name", "--name requires a value"),
    ("'' --name a --command x", "no namespace given"),
])
def test_render_rejects_bad_input(zsh, args, message):
    r = zsh(f"ccj_render {args}")
    assert r.returncode == 1
    assert message in r.stderr
    assert r.stdout == ""


def test_render_rejects_duplicate_file_names_and_oversize(zsh):
    (zsh.dir / "a").mkdir()
    (zsh.dir / "a" / "x.json").write_text("1")
    (zsh.dir / "x.json").write_text("2")
    r = zsh("ccj_render ns --name d --command x --file x.json --file a/x.json")
    assert r.returncode == 1 and "used twice" in r.stderr
    (zsh.dir / "big").write_text("x" * 950000)
    big = zsh("ccj_render ns --name d --command x --file big")
    assert big.returncode == 1 and "at most ~1 MiB" in big.stderr


def test_sourcing_prints_nothing_and_keeps_reply(zsh):
    r = zsh("REPLY=keep; ccj_render ns --name a --command x >/dev/null; print -r -- \"$REPLY\"")
    assert r.returncode == 0 and r.stdout == "keep\n"
    quiet = subprocess.run(["zsh", "-c", f"source {HELPER}; source {HELPER}"], capture_output=True, text=True)
    assert quiet.stdout == "" and quiet.stderr == ""


# ---------------------------------------------------------------------------------------------------------------
# ccj_run (fake oc)
# ---------------------------------------------------------------------------------------------------------------
def test_run_dry_run_makes_no_cluster_call(zsh):
    r = zsh("ccj_run ns --name a --command 'confluent version' --dry-run", CONFLUENT_PULL_SECRET="pull")
    assert r.returncode == 0, r.stderr
    assert r.calls == []
    head, _, body = r.stdout.partition("\n")
    assert head.startswith("[DRY-RUN] would run Job a in ns (image confluentinc/confluent-cli:4.84.0")
    _, job = _manifest(body)
    assert job["spec"]["template"]["spec"]["imagePullSecrets"] == [{"name": "pull"}]


def test_run_success_prints_log_cleans_up_and_returns_0(zsh):
    responses = [
        {"tool": "oc", "match": r"^get job j1 -n ns -o name --ignore-not-found", "stdout": ""},
        {"tool": "oc", "match": r"^get job j1 -n ns -o jsonpath=\{\.status\.succeeded\}", "stdout": "", "max": 1},
        {"tool": "oc", "match": r"^get job j1 -n ns -o jsonpath=\{\.status\.succeeded\}", "stdout": "1"},
        {"tool": "oc", "match": r"^logs job/j1", "stdout": "environments: cp-env\n"},
    ]
    r = zsh("ccj_run ns --name j1 --command 'confluent flink environment list'", responses=responses,
            CCJ_POLL_INTERVAL="1")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "environments: cp-env" in r.stdout
    assert "[OK] CLI Job j1 completed." in r.stdout
    assert "oc apply -f -" in r.calls
    assert "oc delete job j1 -n ns --ignore-not-found --cascade=background --wait=false" in r.calls
    assert "oc delete configmap j1-files -n ns --ignore-not-found --wait=false" in r.calls


def test_run_failure_returns_the_container_exit_code_and_keep_keeps(zsh):
    responses = [
        {"tool": "oc", "match": r"^get job j2 -n ns -o name --ignore-not-found", "stdout": ""},
        {"tool": "oc", "match": r"jsonpath=\{\.status\.failed\}", "stdout": "1"},
        {"tool": "oc", "match": r"terminated\.exitCode", "stdout": "3"},
        {"tool": "oc", "match": r"^logs job/j2", "stdout": "Error: not found\n"},
    ]
    r = zsh("ccj_run ns --name j2 --command 'confluent x' --keep", responses=responses)
    assert r.returncode == 3, r.stdout + r.stderr
    assert "[ERROR] CLI Job j2 failed (exit 3)." in r.stderr
    assert "Kept Job j2" in r.stdout
    assert not any(c.startswith("oc delete") for c in r.calls)


def test_run_refuses_to_replace_a_foreign_job_and_replaces_its_own(zsh):
    foreign = [{"tool": "oc", "match": r"^get job j3 -n ns -o name", "stdout": "job.batch/j3"},
               {"tool": "oc", "match": r"^get job j3 -n ns -o jsonpath=\{\.metadata\.labels", "stdout": ""}]
    r = zsh("ccj_run ns --name j3 --command x", responses=foreign)
    assert r.returncode == 1 and "was not created by the CLI Job helper" in r.stderr
    assert r.writes == []
    own = [{"tool": "oc", "match": r"^get job j3 -n ns -o name", "stdout": "job.batch/j3"},
           {"tool": "oc", "match": r"^get job j3 -n ns -o jsonpath=\{\.metadata\.labels", "stdout": "cli-job"},
           {"tool": "oc", "match": r"jsonpath=\{\.status\.succeeded\}", "stdout": "1"}]
    ok = zsh("ccj_run ns --name j3 --command x", responses=own)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "Replacing the earlier CLI Job j3." in ok.stdout
    assert ok.calls.index("oc delete job j3 -n ns --ignore-not-found --cascade=foreground --wait=true --timeout=60s") \
        < ok.calls.index("oc apply -f -")


def test_run_fails_fast_on_image_pull_errors_and_times_out(zsh):
    stuck = [{"tool": "oc", "match": r"^get job j4 -n ns -o name", "stdout": ""},
             {"tool": "oc", "match": r"state\.waiting\.reason", "stdout": "ImagePullBackOff"}]
    r = zsh("ccj_run ns --name j4 --command x", responses=stuck, CCJ_POLL_INTERVAL="1")
    assert r.returncode == 1
    assert "the pod cannot start (ImagePullBackOff)" in r.stderr
    t = zsh("ccj_run ns --name j5 --command x --timeout 2", responses=[], CCJ_POLL_INTERVAL="1")
    assert t.returncode == 1
    assert "did not finish within 2s" in t.stderr
    assert "oc delete configmap j5-files -n ns --ignore-not-found --wait=false" in t.calls


def test_run_uses_the_pull_secret_only_when_it_exists(zsh):
    absent = [{"tool": "oc", "match": r"^get secret pull -n ns", "rc": 1},
              {"tool": "oc", "match": r"jsonpath=\{\.status\.succeeded\}", "stdout": "1"}]
    r = zsh("ccj_run ns --name j6 --command x", responses=absent, CONFLUENT_PULL_SECRET="pull")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "oc get secret pull -n ns -o name" in r.calls


# ---------------------------------------------------------------------------------------------------------------
# x.6 utility
# ---------------------------------------------------------------------------------------------------------------
def _base_env(home):
    return {"HOME": str(home), "PATH": f"{home / 'bin'}:/usr/bin:/bin", "TMPDIR": f"{home / 'tmp'}/",
            "_CP4D_PREP_DONE": "1", "ENV_SETUP_QUIET": "1", "LANG": "en_US.UTF-8", "TZ": "UTC",
            "MCM_STATE_FILE": str(home / "mcm" / "multi_cluster_management.sh"), "PYTHONDONTWRITEBYTECODE": "1"}


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    root = tmp_path_factory.mktemp("cli-job-repo")
    ignore = shutil.ignore_patterns("__pycache__", "confluent_platform_vars", "flink_vars")
    shutil.copytree(REPO / "scripts", root / "scripts", ignore=ignore, symlinks=True)
    shutil.copytree(REPO / "src/helpers", root / "src/helpers", ignore=ignore)
    for name in ("env_bootstrap.sh", "pyproject.toml"):
        shutil.copy2(REPO / name, root / name)
    (root / ".venv").symlink_to(REPO / ".venv")
    home = tmp_path_factory.mktemp("cli-job-gen-home")
    (home / "tmp").mkdir()
    env = _base_env(home)
    env["PATH"] = "/usr/bin:/bin"
    for cmd in (["zsh", "scripts/install_confluent_platform/0_confluent_prepare_template_config.sh", "--size", "small",
                 "--cluster-id", "AAAAAAAAAAAAAAAAAAAAAA"],
                ["zsh", f"{F}/0_flink_prepare_template_config.sh", "--size", "small"]):
        subprocess.run(cmd, cwd=root, env=env, check=True, capture_output=True, text=True, timeout=120)
    cfg = root / "configs/confluent_platform_config/confluent_vars.sh"
    cfg.write_text(cfg.read_text() + '\nexport OC_LOGIN="true"\n')
    return types.SimpleNamespace(root=root)


@pytest.fixture
def x6(tree, tmp_path):
    (tmp_path / "bin").mkdir()
    (tmp_path / "tmp").mkdir()
    for name in ("oc", "kubectl", "sleep"):
        (tmp_path / "bin" / name).symlink_to(FAKE_TOOL)
    log = tmp_path / "calls.log"

    def _run(*args, responses=None):
        if log.exists():
            log.unlink()
        env = _base_env(tmp_path)
        env["FAKE_LOG"] = str(log)
        if responses is not None:
            (tmp_path / "r.json").write_text(json.dumps(responses))
            env["FAKE_RESPONSES"] = str(tmp_path / "r.json")
        r = subprocess.run(["zsh", X6, *args], cwd=tree.root, env=env, capture_output=True, text=True, timeout=120,
                           check=False)
        r.calls = log.read_text().splitlines() if log.exists() else []
        return r

    return _run


def test_x6_help(x6):
    r = x6("--help")
    assert r.returncode == 0
    for flag in ("--namespace NS", "--name N", "--script FILE", "--file F", "--env K=V", "--image", "--timeout S",
                 "--keep", "--dry-run", "-- <confluent args...>"):
        assert flag in r.stdout, flag
    assert r.calls == []


def test_x6_dry_run_quotes_the_confluent_args_for_sh(x6, tree):
    (tree.root / "pool.json").write_text("{}")
    r = x6("--name", "cli1", "--file", "pool.json", "--dry-run", "--", "confluent", "flink", "compute-pool",
           "create", "pool.json", "--environment", "cp-env", "--sql", "it's")
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.calls == []
    body = r.stdout[r.stdout.index("{"):r.stdout.rindex("}") + 1]
    cm, job = _manifest(body)
    assert cm["data"]["run.sh"] == ("set -e\nconfluent 'flink' 'compute-pool' 'create' 'pool.json' '--environment' "
                                    "'cp-env' '--sql' 'it'\\''s'\n")
    assert cm["data"]["pool.json"] == "{}"
    assert job["metadata"]["namespace"] == "confluent-flink"
    env = job["spec"]["template"]["spec"]["containers"][0]["env"]
    assert {"name": "CONFLUENT_CMF_URL", "value": "http://cmf-service.confluent-flink.svc.cluster.local:80"} in env
    sh = subprocess.run(["sh", "-c", "confluent() { printf '%s|' \"$@\"; }; " + cm["data"]["run.sh"]],
                        capture_output=True, text=True)
    assert sh.stdout == "flink|compute-pool|create|pool.json|--environment|cp-env|--sql|it's|"


def test_x6_runs_the_job_and_passes_its_exit_status(x6):
    responses = [{"tool": "oc", "match": r"jsonpath=\{\.status\.failed\}", "stdout": "1"},
                 {"tool": "oc", "match": r"terminated\.exitCode", "stdout": "2"}]
    r = x6("--namespace", "other", "--name", "cli2", "--", "flink", "environment", "list", responses=responses)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "oc get namespace other" in r.calls
    assert "oc apply -f -" in r.calls


@pytest.mark.parametrize("args, message", [
    ((), "Nothing to run"),
    (("--script", "a.sh", "--", "flink"), "not both"),
    (("--bogus",), "Unknown argument"),
])
def test_x6_argument_errors(x6, args, message):
    r = x6(*args)
    assert r.returncode == 1
    assert message in r.stderr
    assert r.calls == []


def test_helper_and_x6_parse_and_x6_is_executable():
    for path in (HELPER, REPO / X6):
        r = subprocess.run(["zsh", "-n", str(path)], capture_output=True, text=True, check=False)
        assert r.returncode == 0, r.stderr
    assert os.access(REPO / X6, os.X_OK)
