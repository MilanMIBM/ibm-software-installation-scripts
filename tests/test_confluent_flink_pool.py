"""Flink compute pool builder + x.5 utility (contract .claude/plans/confluent-addons-wave2/README.md section 4.1).

The builder is tested directly. x.5 runs in a temp copy of the repo (scripts/, src/helpers, env_bootstrap.sh; the
venv is symlinked) with the fake oc/helm/curl/confluent of tests/fakes/confluent first on PATH and a generated
confluent_vars.sh in the copy's configs/. Nothing reaches a cluster or the real configs/.
"""

import json
import os
import shutil
import subprocess
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src/helpers"))
import confluent_flink_pool as cfp  # noqa: E402

FAKE_TOOL = REPO / "tests/fakes/confluent/fake_tool.py"
F = "scripts/install_confluent_platform/install_confluent_platform_flink_addon"
FU = f"{F}/utility_scripts_confluent_flink"
X5 = f"{FU}/x.5_flink_compute_pool.sh"
IMG23 = "confluentinc/cp-flink-sql:2.3-cmf2.5-cp3"
WRITE_VERBS = {"apply", "create", "delete", "patch", "label", "annotate", "adm", "secrets", "exec", "rollout",
               "wait", "set", "scale", "replace"}
OVERRIDES = """
# --- test overrides -----------------------------------------------------------
export OC_LOGIN="true"
export FLINK_CMF_STORAGE_CLASS="blk"
export FLINK_STATE_STORAGE_CLASS="fil"
"""
CMF = "http://127.0.0.1:18080"


# ---------------------------------------------------------------------------------------------------------------
# Builder
# ---------------------------------------------------------------------------------------------------------------
def test_default_pool_is_a_flink_2_3_shared_pool_from_the_catalog():
    doc = cfp.build_pool("cp-pool-23")
    assert doc == {
        "apiVersion": "cmf.confluent.io/v1", "kind": "ComputePool", "metadata": {"name": "cp-pool-23"},
        "spec": {"type": "SHARED", "clusterSpec": {
            "flinkVersion": "v2_3", "image": IMG23,
            "flinkConfiguration": {"taskmanager.numberOfTaskSlots": "2", "execution.checkpointing.interval": "60s"},
            "jobManager": {"resource": {"cpu": 0.5, "memory": "1024m"}},
            "taskManager": {"resource": {"cpu": 1.0, "memory": "2048m"}}}}}


def test_1_19_pvc_pool_has_the_shape_1_1_writes_for_cp_pool():
    doc = cfp.build_pool("cp-pool", flink_version="1.19", image="confluentinc/cp-flink-sql:1.19-cmf2.5-cp1",
                         state_pvc="flink-state")
    cs = doc["spec"]["clusterSpec"]
    assert cs["flinkVersion"] == "v1_19"
    assert cs["flinkConfiguration"] == {
        "taskmanager.numberOfTaskSlots": "2", "execution.checkpointing.interval": "60s",
        "state.checkpoints.dir": "file:///flink-state/checkpoints",
        "state.savepoints.dir": "file:///flink-state/savepoints"}
    assert cs["podTemplate"] == {"spec": {
        "containers": [{"name": "flink-main-container",
                        "volumeMounts": [{"name": "flink-state", "mountPath": "/flink-state"}]}],
        "volumes": [{"name": "flink-state", "persistentVolumeClaim": {"claimName": "flink-state"}}]}}
    assert "apiVersion" not in cs["podTemplate"] and "kind" not in cs["podTemplate"]


def test_s3_adds_plugin_secret_refs_and_endpoint_without_key_values():
    doc = cfp.build_pool("ai", s3={"secret": "cmf-artifacts", "endpoint": "http://s3.openshift-storage.svc:80"},
                         extra_plugins=["flink-model-openai.jar", "flink-foo"])
    cs = doc["spec"]["clusterSpec"]
    env = cs["podTemplate"]["spec"]["containers"][0]["env"]
    assert env[0] == {"name": "ENABLE_BUILT_IN_PLUGINS",
                      "value": "flink-s3-fs-hadoop-2.3-cmf2.5-cp3.jar;flink-model-openai.jar;"
                               "flink-foo-2.3-cmf2.5-cp3.jar"}
    assert env[1:] == [
        {"name": "AWS_ACCESS_KEY_ID", "valueFrom": {"secretKeyRef": {"name": "cmf-artifacts", "key": "AWS_ACCESS_KEY_ID"}}},
        {"name": "AWS_SECRET_ACCESS_KEY",
         "valueFrom": {"secretKeyRef": {"name": "cmf-artifacts", "key": "AWS_SECRET_ACCESS_KEY"}}}]
    assert cs["flinkConfiguration"]["s3.endpoint"] == "http://s3.openshift-storage.svc:80"
    assert cs["flinkConfiguration"]["s3.path.style.access"] == "true"
    assert "volumes" not in cs["podTemplate"]["spec"]


def test_extra_plugins_alone_and_merged_with_pvc_in_one_container():
    doc = cfp.build_pool("p", extra_plugins=["flink-model-openai.jar", "flink-model-openai.jar"], state_pvc="st")
    c = doc["spec"]["clusterSpec"]["podTemplate"]["spec"]["containers"]
    assert len(c) == 1
    assert c[0]["env"] == [{"name": "ENABLE_BUILT_IN_PLUGINS", "value": "flink-model-openai.jar"}]
    assert c[0]["volumeMounts"][0]["mountPath"] == "/flink-state"


def test_image_tag_and_plugin_jar_derivation():
    assert cfp.image_tag("registry.local:5000/cf/cp-flink-sql:2.3-cmf2.5-cp3") == "2.3-cmf2.5-cp3"
    assert cfp.image_tag("registry.local:5000/cf/cp-flink-sql") == ""
    assert cfp.image_tag("x/y:2.3@sha256:abc") == "2.3"
    assert cfp.s3_plugin_jar(IMG23) == "flink-s3-fs-hadoop-2.3-cmf2.5-cp3.jar"
    with pytest.raises(cfp.PoolError, match="--s3-plugin-jar"):
        cfp.build_pool("p", image="x/y@sha256:abc", s3={"secret": "s"})
    doc = cfp.build_pool("p", image="x/y@sha256:abc", s3={"secret": "s", "plugin": "flink-s3-fs-hadoop-x.jar"})
    assert doc["spec"]["clusterSpec"]["podTemplate"]["spec"]["containers"][0]["env"][0]["value"] == \
        "flink-s3-fs-hadoop-x.jar"


@pytest.mark.parametrize("kwargs, message", [
    ({"name": "Bad_Name"}, "DNS label"),
    ({"name": "p", "pool_type": "big"}, "SHARED or DEDICATED"),
    ({"name": "p", "slots": 0}, "slots must be"),
    ({"name": "p", "jm_cpu": "x"}, "not a number"),
    ({"name": "p", "tm_cpu": 0}, "must be > 0"),
    ({"name": "p", "tm_memory": "lots"}, "memory size"),
    ({"name": "p", "flink_version": "1.20"}, "not supported"),
    ({"name": "p", "checkpoint_interval": ""}, "checkpoint interval"),
    ({"name": "p", "s3": {"endpoint": "http://x"}}, "Secret"),
    ({"name": "p", "s3": {"secret": "s", "endpoint": "s3.svc"}}, "http"),
    ({"name": "p", "extra_plugins": ["../evil.jar"]}, "plain jar"),
])
def test_invalid_input_is_refused(kwargs, message):
    with pytest.raises(cfp.PoolError, match=message):
        cfp.build_pool(**kwargs)


def test_dedicated_type_and_version_aliases():
    doc = cfp.build_pool("p", flink_version="v1_19", pool_type="dedicated")
    assert doc["spec"]["type"] == "DEDICATED"
    assert doc["spec"]["clusterSpec"]["flinkVersion"] == "v1_19"


def test_readers():
    stmts = {"items": [
        {"metadata": {"name": "a"}, "spec": {"computePoolName": "p"}, "status": {"phase": "RUNNING"}},
        {"metadata": {"name": "b"}, "spec": {"computePoolName": "p"}, "status": {"phase": "COMPLETED"}},
        {"metadata": {"name": "c"}, "spec": {"computePoolName": "other"}, "status": {"phase": "RUNNING"}}]}
    assert cfp.statements_using(stmts, "p") == [("a", "RUNNING", "active"), ("b", "COMPLETED", "done")]
    assert cfp.statements_using([{"name": "x", "computePoolName": "p", "phase": "STOPPED"}], "p") == \
        [("x", "STOPPED", "active")]
    assert cfp.pool_phase({"status": {"phase": "RUNNING"}}) == "RUNNING"
    assert cfp.pool_phase([]) == ""
    lines = cfp.pool_summary([cfp.build_pool("p")])
    assert len(lines) == 1 and "v2_3" in lines[0] and IMG23 in lines[0]
    env = {"spec": {"computePoolDefaults": {"clusterSpec": {"flinkVersion": "v1_19"}}}}
    assert cfp.env_overrides(env) == ["flinkVersion=v1_19"]
    assert cfp.env_overrides({"spec": {}}) == []


def test_cli_render_writes_the_file_and_errors_exit_1(tmp_path):
    out = tmp_path / "pool.json"
    py = str(REPO / ".venv/bin/python")
    r = subprocess.run([py, "-I", str(REPO / "src/helpers/confluent_flink_pool.py"), "render", "--name", "p",
                        "--s3-secret", "s", "--s3-endpoint", "http://e:80", "--extra-plugins", "a.jar,b.jar",
                        "--out", str(out)], capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr
    doc = json.loads(out.read_text())
    assert doc["spec"]["clusterSpec"]["podTemplate"]["spec"]["containers"][0]["env"][0]["value"] == \
        "flink-s3-fs-hadoop-2.3-cmf2.5-cp3.jar;a.jar;b.jar"
    bad = subprocess.run([py, "-I", str(REPO / "src/helpers/confluent_flink_pool.py"), "render", "--name", "P!"],
                         capture_output=True, text=True, check=False)
    assert bad.returncode == 1 and bad.stderr.startswith("[ERROR] compute pool:")


# ---------------------------------------------------------------------------------------------------------------
# x.5 utility
# ---------------------------------------------------------------------------------------------------------------
def _base_env(home):
    return {"HOME": str(home), "PATH": f"{home / 'bin'}:/usr/bin:/bin", "TMPDIR": f"{home / 'tmp'}/",
            "_CP4D_PREP_DONE": "1", "ENV_SETUP_QUIET": "1", "LANG": "en_US.UTF-8", "TZ": "UTC",
            "MCM_STATE_FILE": str(home / "mcm" / "multi_cluster_management.sh"), "PYTHONDONTWRITEBYTECODE": "1"}


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    root = tmp_path_factory.mktemp("flink-pool-repo")
    ignore = shutil.ignore_patterns("__pycache__", "confluent_platform_vars", "flink_vars")
    shutil.copytree(REPO / "scripts", root / "scripts", ignore=ignore, symlinks=True)
    shutil.copytree(REPO / "src/helpers", root / "src/helpers", ignore=ignore)
    for name in ("env_bootstrap.sh", "pyproject.toml"):
        shutil.copy2(REPO / name, root / name)
    (root / ".venv").symlink_to(REPO / ".venv")
    home = tmp_path_factory.mktemp("flink-pool-gen-home")
    (home / "tmp").mkdir()
    env = _base_env(home)
    env["PATH"] = "/usr/bin:/bin"
    for cmd in (["zsh", "scripts/install_confluent_platform/0_confluent_prepare_template_config.sh", "--size", "small",
                 "--cluster-id", "AAAAAAAAAAAAAAAAAAAAAA"],
                ["zsh", f"{F}/0_flink_prepare_template_config.sh", "--size", "small"]):
        subprocess.run(cmd, cwd=root, env=env, check=True, capture_output=True, text=True, timeout=120)
    cfg = root / "configs/confluent_platform_config/confluent_vars.sh"
    return types.SimpleNamespace(root=root, base_vars=cfg.read_text() + OVERRIDES)


@pytest.fixture
def run(tree, tmp_path):
    home = tmp_path
    (home / "bin").mkdir()
    (home / "tmp").mkdir()
    for name in ("oc", "kubectl", "helm", "curl", "confluent", "podman", "skopeo", "sleep"):
        (home / "bin" / name).symlink_to(FAKE_TOOL)
    log = home / "calls.log"
    cfg = tree.root / "configs/confluent_platform_config/confluent_vars.sh"

    def _run(script, *args, extra_vars="", env=None, responses=None, stdin=None):
        cfg.write_text(tree.base_vars + extra_vars)
        if log.exists():
            log.unlink()
        full = _base_env(home)
        full["FAKE_LOG"] = str(log)
        full["CMF_URL"] = CMF
        if responses is not None:
            path = home / "responses.json"
            path.write_text(json.dumps(responses))
            counts = Path(str(path) + ".counts")
            if counts.exists():
                counts.unlink()
            full["FAKE_RESPONSES"] = str(path)
        full.update(env or {})
        r = subprocess.run(["zsh", script, *args], cwd=tree.root, env=full, capture_output=True, text=True,
                           timeout=180, check=False, input=stdin if stdin is not None else "")
        r.calls = log.read_text().splitlines() if log.exists() else []
        r.writes = [c for c in r.calls if c.split()[0] in ("oc", "kubectl") and len(c.split()) > 1
                    and c.split()[1] in WRITE_VERBS]
        r.cli = [c for c in r.calls if c.startswith("confluent ")]
        return r

    return _run


def _rendered(tree, name):
    return json.loads((tree.root / F / f"flink_vars/rendered/compute-pool-{name}.json").read_text())


def _dry_run_spec(tree, name, stdout):
    """--dry-run prints the spec and must not leave it in the config tree."""
    assert not (tree.root / F / f"flink_vars/rendered/compute-pool-{name}.json").exists()
    lines = stdout.splitlines()
    start = lines.index("{")
    end = start + lines[start:].index("}")
    return json.loads("\n".join(lines[start:end + 1]))


def test_x5_help_lists_every_option(run):
    r = run(X5, "--help")
    assert r.returncode == 0
    for flag in ("--create NAME", "--delete NAME", "--list", "--status NAME", "--flink-version", "--image", "--type",
                 "--slots", "--jm-cpu", "--tm-memory", "--state pvc|none", "--s3-secret", "--s3-endpoint",
                 "--extra-plugins", "--wait", "--force", "--yes", "--dry-run"):
        assert flag in r.stdout, flag
    assert "set -euo" not in r.stdout and "[TIMER]" in r.stdout
    assert r.calls == []


def test_x5_dry_run_create_renders_2_3_pvc_pool_and_contacts_nothing(run, tree):
    r = run(X5, "--create", "cp-pool-23", "--dry-run", "--extra-plugins", "flink-model-openai.jar")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "[1/1] Render compute pool 'cp-pool-23' (Flink 2.3, SHARED, state pvc)" in r.stdout
    assert "--dry-run: nothing was changed." in r.stdout
    assert r.calls == []
    cs = _dry_run_spec(tree, "cp-pool-23", r.stdout)["spec"]["clusterSpec"]
    assert cs["flinkVersion"] == "v2_3" and cs["image"] == IMG23
    assert cs["podTemplate"]["spec"]["volumes"][0]["persistentVolumeClaim"]["claimName"] == "flink-state"
    assert cs["podTemplate"]["spec"]["containers"][0]["env"][0]["value"] == "flink-model-openai.jar"


def test_x5_dry_run_1_19_follows_flink_sql_image_and_state_none(run, tree):
    r = run(X5, "--create", "old", "--flink-version", "1.19", "--state", "none", "--type", "dedicated",
            "--slots", "4", "--tm-memory", "4096m", "--dry-run")
    assert r.returncode == 0, r.stdout + r.stderr
    doc = _dry_run_spec(tree, "old", r.stdout)
    cs = doc["spec"]["clusterSpec"]
    assert doc["spec"]["type"] == "DEDICATED"
    assert cs["flinkVersion"] == "v1_19" and cs["image"].startswith("confluentinc/cp-flink-sql:1.19")
    assert cs["flinkConfiguration"]["taskmanager.numberOfTaskSlots"] == "4"
    assert cs["taskManager"]["resource"]["memory"] == "4096m"
    assert "podTemplate" not in cs


@pytest.mark.parametrize("args, message", [
    ((), "Give one of --create NAME"),
    (("--list", "--status", "x"), "only one of"),
    (("--create", "p", "--flink-version", "1.20"), "must be 2.3 or 1.19"),
    (("--create", "p", "--state", "s3"), "must be pvc or none"),
    (("--create", "p", "--s3-endpoint", "http://e"), "needs --s3-secret"),
    (("--bogus",), "Unknown argument"),
])
def test_x5_argument_errors(run, args, message):
    r = run(X5, *args)
    assert r.returncode == 1
    assert message in r.stderr
    assert r.calls == []


def test_x5_create_waits_for_running(run, tree):
    responses = [
        {"tool": "confluent", "match": r"^flink environment describe cp-env", "stdout": "{}"},
        {"tool": "confluent", "match": r"^flink compute-pool create ", "stdout": ""},
        {"tool": "confluent", "match": r"^flink compute-pool describe ai-pool .*-o json",
         "stdout": json.dumps({"status": {"phase": "PENDING"}}), "max": 1},
        {"tool": "confluent", "match": r"^flink compute-pool describe ai-pool .*-o json",
         "stdout": json.dumps({"status": {"phase": "RUNNING"}})},
    ]
    r = run(X5, "--create", "ai-pool", "--s3-secret", "cmf-artifacts", "--s3-endpoint",
            "http://s3.openshift-storage.svc:80", "--wait", "--yes", responses=responses)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "[OK] Compute pool 'ai-pool' created." in r.stdout
    assert "[OK] Compute pool 'ai-pool' RUNNING after 5s." in r.stdout
    pool_file = str(tree.root / F / "flink_vars/rendered/compute-pool-ai-pool.json")
    assert f"confluent flink compute-pool create {pool_file} --environment cp-env --url {CMF}" in r.calls
    assert "oc get secret cmf-artifacts -n confluent-flink" in r.calls
    assert "oc get pvc flink-state -n confluent-flink" in r.calls
    assert r.writes == []
    env = _rendered(tree, "ai-pool")["spec"]["clusterSpec"]["podTemplate"]["spec"]["containers"][0]["env"]
    assert env[0]["value"] == "flink-s3-fs-hadoop-2.3-cmf2.5-cp3.jar"


def test_x5_create_is_idempotent_and_warns_on_environment_overrides(run):
    responses = [
        {"tool": "confluent", "match": r"^flink environment describe cp-env",
         "stdout": json.dumps({"spec": {"computePoolDefaults": {"clusterSpec": {"flinkVersion": "v1_19"}}}})},
        {"tool": "confluent", "match": r"^flink compute-pool describe p23",
         "stdout": json.dumps({"metadata": {"name": "p23"}, "spec": {"type": "SHARED"}})},
    ]
    r = run(X5, "--create", "p23", "--state", "none", responses=responses)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "already exists - leaving it" in r.stdout
    assert "spec.type is immutable" in r.stdout
    assert "computePoolDefaults that override every pool's: flinkVersion=v1_19" in r.stderr
    assert not any("compute-pool create" in c for c in r.cli)


def test_x5_create_fails_on_a_missing_s3_secret(run):
    responses = [{"tool": "oc", "match": r"^get secret nope ", "rc": 1, "stderr": "NotFound"}]
    r = run(X5, "--create", "p", "--state", "none", "--s3-secret", "nope", responses=responses)
    assert r.returncode == 1
    assert "Secret 'nope'" in r.stderr
    assert not any("compute-pool create" in c for c in r.cli)


def test_x5_delete_is_blocked_by_active_statements_unless_forced(run):
    stmts = {"items": [{"metadata": {"name": "ai-forecast"}, "spec": {"computePoolName": "p"},
                        "status": {"phase": "RUNNING"}}]}
    responses = [
        {"tool": "confluent", "match": r"^flink compute-pool describe p ", "stdout": "{}"},
        {"tool": "confluent", "match": r"^flink statement list", "stdout": json.dumps(stmts)},
    ]
    r = run(X5, "--delete", "p", "--yes", responses=responses)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "[BLOCKED] Statements still use compute pool 'p'" in r.stderr
    assert "ai-forecast RUNNING active" in r.stdout
    assert not any("compute-pool delete" in c for c in r.cli)

    responses.insert(0, {"tool": "confluent", "match": r"^flink compute-pool describe p ", "stdout": "{}", "max": 2})
    responses[1] = {"tool": "confluent", "match": r"^flink compute-pool describe p ", "rc": 1}
    responses.append({"tool": "confluent", "match": r"^flink compute-pool delete p ", "stdout": ""})
    forced = run(X5, "--delete", "p", "--yes", "--force", responses=responses)
    assert forced.returncode == 0, forced.stdout + forced.stderr
    assert f"confluent flink compute-pool delete p --environment cp-env --url {CMF} --force" in forced.calls
    assert "[OK] Compute pool 'p' deleted." in forced.stdout


@pytest.mark.parametrize("listing", [{"rc": 1, "stderr": "connection refused"}, {"stdout": "Error: not json"}])
def test_x5_delete_fails_closed_when_statements_cannot_be_listed(run, listing):
    responses = [
        {"tool": "confluent", "match": r"^flink compute-pool describe p ", "stdout": "{}", "max": 2},
        {"tool": "confluent", "match": r"^flink compute-pool describe p ", "rc": 1},
        {"tool": "confluent", "match": r"^flink statement list", **listing},
        {"tool": "confluent", "match": r"^flink compute-pool delete p ", "stdout": ""},
    ]
    r = run(X5, "--delete", "p", "--yes", responses=responses)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "[ERROR] Could not list the statements on compute pool 'p'" in r.stderr
    assert "(none)" not in r.stdout
    assert not any("compute-pool delete" in c for c in r.cli)
    forced = run(X5, "--delete", "p", "--yes", "--force", responses=responses)
    assert forced.returncode == 0, forced.stdout + forced.stderr
    assert "deleting anyway (--force)" in forced.stderr
    assert any("compute-pool delete p " in c for c in forced.cli)


def test_x5_delete_asks_without_yes_and_absent_pool_is_a_no_op(run):
    responses = [{"tool": "confluent", "match": r"^flink compute-pool describe p ", "stdout": "{}"},
                 {"tool": "confluent", "match": r"^flink statement list", "stdout": "[]"}]
    r = run(X5, "--delete", "p", responses=responses, stdin="n\n")
    assert r.returncode == 0
    assert "[INFO] Aborted." in r.stdout
    assert not any("compute-pool delete" in c for c in r.cli)
    gone = run(X5, "--delete", "p")
    assert gone.returncode == 0 and "does not exist" in gone.stdout


def test_x5_list_and_status(run):
    pool = cfp.build_pool("p")
    pool["status"] = {"phase": "RUNNING"}
    responses = [
        {"tool": "confluent", "match": r"^flink compute-pool list", "stdout": json.dumps([pool])},
        {"tool": "confluent", "match": r"^flink compute-pool describe p ", "stdout": json.dumps(pool)},
    ]
    r = run(X5, "--list", responses=responses)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "RUNNING" in r.stdout and IMG23 in r.stdout
    s = run(X5, "--status", "p", responses=responses)
    assert s.returncode == 0, s.stdout + s.stderr
    assert "[OK] Compute pool 'p' is RUNNING." in s.stdout
    missing = run(X5, "--status", "q", responses=responses)
    assert missing.returncode == 1 and "not found" in missing.stderr


def test_x5_requires_the_confluent_cli_outside_dry_run(run, tmp_path):
    (tmp_path / "bin" / "confluent").unlink()
    r = run(X5, "--list")
    assert r.returncode == 1
    assert "x.6_flink_cli_job.sh" in r.stderr


def test_x5_parses_and_is_executable():
    r = subprocess.run(["zsh", "-n", str(REPO / X5)], capture_output=True, text=True, check=False)
    assert r.returncode == 0, r.stderr
    assert os.access(REPO / X5, os.X_OK)
