"""3.4_create_hcd_cluster.sh (MC standalone): syntax, help, and a fake-oc --dry-run that renders the CR.

The script runs from a temp repo copy with a stub env_bootstrap.sh and a minimal datastax_mc_vars.sh, with the fake\ncluster tools first on PATH (the real bootstrap would start containers). Nothing reaches a cluster; the only apply allowed is the server dry run.
"""

import json
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts/install_datastax_mc_standalone/3_post_install/3.4_create_hcd_cluster.sh"
FAKE_TOOL = REPO / "tests/fakes/confluent/fake_tool.py"
WRITE_VERBS = {"apply", "create", "delete", "patch", "label", "annotate", "adm", "exec", "rollout", "wait", "set",
               "scale", "replace"}

VARS = """[[ "${ENV_TARGET:-}" == datastax_mc || "${ENV_TARGET:-}" == *datastax_mc_vars.sh ]] || return 0
export OCP_URL=https://api.mc:6443
export OC_LOGIN="oc whoami"
export MC_VERSION=1.21.2 MC_RELEASE_NAME=mission-control MC_NAMESPACE=mission-control MC_PLANE=control
export MC_SCC_MODE=nonroot-v2 MC_STORAGE_CLASS=mc-rbd MC_BASE_PROJECT=dtx-test
"""


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    """Temp repo: the script, a copy of src/helpers, and a stub env_bootstrap.sh (the real one starts containers)."""
    root = tmp_path_factory.mktemp("mc34-repo")
    shutil.copytree(REPO / "src/helpers", root / "src/helpers", ignore=shutil.ignore_patterns("__pycache__"))
    step_dir = root / "scripts/install_datastax_mc_standalone/3_post_install"
    step_dir.mkdir(parents=True)
    shutil.copy2(SCRIPT, step_dir / SCRIPT.name)
    (root / "configs/datastax_mc_config").mkdir(parents=True)
    (root / "configs/datastax_mc_config/datastax_mc_vars.sh").write_text(VARS)
    (root / "env_bootstrap.sh").write_text(
        f'export _CP4D_REPO_ROOT="{root}"\n'
        f'export ENV_TARGET_FILE="{root}/configs/datastax_mc_config/datastax_mc_vars.sh"\n'
        'export CONFIGS_ROOT="${_CP4D_REPO_ROOT}/configs" DATASTAX_MC_CONFIG_DIR="${_CP4D_REPO_ROOT}/configs/datastax_mc_config"\n'
        'source "${ENV_TARGET_FILE}"\n')
    return root


@pytest.fixture
def run(tree, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("oc", "kubectl", "helm", "curl", "sleep"):
        (bin_dir / name).symlink_to(FAKE_TOOL)
    log = tmp_path / "calls.log"
    script = tree / "scripts/install_datastax_mc_standalone/3_post_install" / SCRIPT.name

    def _run(*args, responses=None):
        env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path), "TMPDIR": str(tmp_path), "FAKE_LOG": str(log),
               "ENV_TARGET": "datastax_mc"}
        if responses is not None:
            rf = tmp_path / "responses.json"
            rf.write_text(json.dumps(responses))
            env["FAKE_RESPONSES"] = str(rf)
        r = subprocess.run(["zsh", str(script), *args], env=env, capture_output=True, text=True, timeout=120,
                           check=False, cwd=tree)
        calls = log.read_text().splitlines() if log.exists() else []
        r.calls = calls
        r.writes = [c for c in calls if c.split()[0] in ("oc", "kubectl") and len(c.split()) > 1
                    and c.split()[1] in WRITE_VERBS]
        return r

    return _run


def test_zsh_syntax():
    r = subprocess.run(["zsh", "-n", str(SCRIPT)], capture_output=True, text=True, timeout=30, check=False)
    assert r.returncode == 0, r.stderr


def test_help_lists_options(run):
    r = run("-h")
    assert r.returncode == 0, r.stderr
    for opt in ("--project", "--name", "--dc", "--size", "--version", "--profile", "--storage-gi", "--storage-class",
                "--dry-run", "--remove", "--wait"):
        assert opt in r.stdout
    assert not r.writes


def test_dry_run_renders_cr_with_only_server_dry_run_writes(run):
    # The cluster does not exist yet; every other read answers with empty output (fake default).
    r = run("--dry-run", "--project", "dtx-test", "--name", "gdb", "--dc", "main", "--size", "3", "--version", "2.0.8",
            responses=[{"tool": "oc", "match": r"get missioncontrolclusters", "rc": 1,
                        "stderr": "Error from server (NotFound): not found\n"}])
    assert r.returncode == 0, r.stdout + r.stderr
    out = r.stdout
    cr = yaml.safe_load(out.split("-" * 67)[1])
    assert cr["kind"] == "MissionControlCluster"
    assert cr["metadata"] == {**cr["metadata"], "name": "gdb", "namespace": "dtx-test"}
    cass = cr["spec"]["k8ssandra"]["cassandra"]
    assert cass["serverType"] == "hcd" and cass["serverVersion"] == "2.0.8"
    dc = cass["datacenters"][0]
    assert dc["datacenterName"] == "main" and dc["size"] == 3
    assert cass["storageConfig"]["cassandraDataVolumeClaimSpec"]["storageClassName"] == "mc-rbd"
    assert r.writes and all("--dry-run=server" in c for c in r.writes), r.writes


def test_refuses_hcd_before_2(run):
    r = run("--dry-run", "--version", "1.2.5")
    assert r.returncode != 0
    assert "2.0 or newer" in r.stdout + r.stderr
    assert not r.writes


def test_operator_scope_exit_3(run):
    r = run("--dry-run", "--project", "dtx-test",
            responses=[{"tool": "oc", "match": r"get deploy mission-control", "stdout": "other-ns,more"}])
    assert r.returncode == 3, r.stdout + r.stderr
    assert not r.writes


def test_existing_cluster_not_reapplied(run):
    # fake default: the MCC "exists"; the namespace is already labelled as a project
    r = run("--project", "dtx-test", "--name", "hcd",
            responses=[{"tool": "oc", "match": r"get namespace dtx-test -o jsonpath", "stdout": "true"}])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "already exists" in r.stdout + r.stderr
    assert not any(c.split()[1] == "apply" for c in r.writes)


def test_remove_refuses_foreign_cluster(run):
    r = run("--remove", "--yes", "--project", "dtx-test", "--name", "ui-made",
            responses=[{"tool": "oc", "match": r"jsonpath=.*managed-by", "stdout": "restapi-server"}])
    assert r.returncode != 0
    assert "not created by this script" in r.stdout + r.stderr
    assert not any(c.split()[1] == "delete" for c in r.writes)
