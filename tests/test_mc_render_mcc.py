"""mc_render_mcc (datastax_mc_helpers.sh) renders the MissionControlCluster exactly as 4.5 did before the move.

The goldens in tests/golden/mc_render_mcc/ were captured from 4.5_provision_datastax_hcd.sh before its rendering moved
into mc_render_mcc (JanusGraph implementation contract §6). Each case sources 4.5's own configuration section (profile
presets, defaults) from the current file, then calls mc_render_mcc from a temp copy of src/helpers, with the fake
cluster tools first on PATH, and compares byte for byte. No cluster, no network.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
GOLDEN = REPO / "tests/golden/mc_render_mcc"
FAKE_TOOL = REPO / "tests/fakes/confluent/fake_tool.py"
SCRIPT_45 = REPO / "scripts/install_cloud_pak_for_data/4.5_service_instance_setups/4.5_provision_datastax_hcd.sh"
HELPERS = REPO / "src/helpers/datastax_mc_helpers.sh"

CASES = {
    "defaults": {"DS_CLUSTER_NAME": "datastax606", "DS_DATACENTER_NAME": "dc606", "DS_NAMESPACE": "cpd-operands",
                 "STG_CLASS_BLOCK": "ocs-storagecluster-ceph-rbd"},
    "medium_custom": {"DS_SIZE_PROFILE": "Medium", "DS_USE_PROFILE_NODES": "true", "DS_NAME_PREFIX": "graphdb",
                      "DS_DC_PREFIX": "gdc", "DS_CLUSTER_NAME": "graphdb201", "DS_DATACENTER_NAME": "gdc201",
                      "DS_SERVER_VERSION": "2.0.8", "DS_STORAGE_CLASS": "custom-block", "DS_STORAGE_GI": "100",
                      "DS_RACK_NAME": "r1", "DS_CLOUDPAK_INSTANCE_ID": "abc-123", "DS_NAMESPACE": "cpd-operands"},
    "minimal_features": {"DS_CLUSTER_NAME": "plain100", "DS_DATACENTER_NAME": "dc100", "DS_NAMESPACE": "cpd-operands",
                         "STG_CLASS_BLOCK": "sc1", "DS_ENCRYPTION_ENABLED": "false", "DS_REAPER_ENABLED": "false",
                         "DS_AUTH_ENABLED": "false", "DS_SIZE_PROFILE": "custom"},
}


def _config_section() -> str:
    """4.5's configuration block: from the cluster-identity header up to the summary echo lines."""
    text = SCRIPT_45.read_text()
    m = re.search(r"^# --- Configuration - cluster identity.*?(?=^echo \"\[INFO\] Cluster     :)", text, re.M | re.S)
    assert m, "4.5 configuration section markers not found"
    return m.group(0)


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    root = tmp_path_factory.mktemp("mcc-repo")
    shutil.copytree(REPO / "src/helpers", root / "src/helpers", ignore=shutil.ignore_patterns("__pycache__"))
    (root / "config.zsh").write_text(_config_section())
    return root


@pytest.mark.parametrize("case", sorted(CASES))
def test_render_matches_golden(tree, tmp_path, case):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("oc", "kubectl", "helm", "curl"):
        (bin_dir / name).symlink_to(FAKE_TOOL)
    out = tmp_path / f"{case}.yaml"
    env = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
           "FAKE_LOG": str(tmp_path / "calls.log"), "_CP4D_REPO_ROOT": str(tree),
           "MCM_CLUSTER_ROOT": str(tmp_path / "cluster"), **CASES[case]}
    script = (f'set -euo pipefail; source "{tree}/config.zsh"; '
              f'source "{tree}/src/helpers/datastax_mc_helpers.sh"; mc_render_mcc "{out}"')
    r = subprocess.run(["zsh", "-c", script], env=env, capture_output=True, text=True, timeout=60, check=False)
    assert r.returncode == 0, r.stderr
    assert out.read_bytes() == (GOLDEN / f"{case}.yaml").read_bytes()
    log = tmp_path / "calls.log"
    assert not log.exists() or not log.read_text().strip(), "rendering must not call cluster tools"


def test_45_calls_mc_render_mcc():
    text = SCRIPT_45.read_text()
    assert 'mc_render_mcc "${DS_PAYLOAD_FILE}"' in text
    assert "src/helpers/datastax_mc_helpers.sh" in text
    assert "kind: MissionControlCluster" not in text, "the CR heredoc must live only in mc_render_mcc"


@pytest.mark.parametrize("path", [SCRIPT_45, HELPERS], ids=["4.5", "datastax_mc_helpers"])
def test_zsh_syntax(path):
    r = subprocess.run(["zsh", "-n", str(path)], capture_output=True, text=True, timeout=30, check=False)
    assert r.returncode == 0, r.stderr
