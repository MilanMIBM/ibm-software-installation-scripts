"""Private-registry mirroring hook `janusgraph` (contract §10.5, §10.6).

Lean: the hooks run in throwaway sandbox repos (tests/mcm_harness.py) with a fake config and no network; they
write results to fd 3, which each run captures.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))

from mcm_harness import make_sandbox

TRACK = "scripts/private_registry_mirroring"
SEG0 = f"{TRACK}/0_initial_setup/installs/janusgraph.sh"
MAP = f"{TRACK}/1_map_content/installs/janusgraph.sh"
TAP = f"{TRACK}/3_configure_cluster/installs/janusgraph.sh"
EXTRAS = ["pyproject.toml", "src/helpers/version_catalog.json", TRACK + "/0_initial_setup/installs",
          TRACK + "/1_map_content/installs", TRACK + "/3_configure_cluster/installs"]
CATALOG = json.loads((REPO / "src/helpers/version_catalog.json").read_text())["janusgraph"]
DIGEST = CATALOG["images"][CATALOG["default"]]
SOURCE = f"docker.io/janusgraph/janusgraph@{DIGEST}"
VARS = (
    'export OCP_URL="https://api.example.invalid:6443"\n'
    'export JANUSGRAPH_VERSION="' + CATALOG["default"] + '"\n'
    'export JANUSGRAPH_NAMESPACE="janusgraph"\n'
)


@pytest.fixture
def sb():
    with make_sandbox(extra=EXTRAS) as box:
        os.symlink(REPO / ".venv", box.repo / ".venv")
        cfg = box.repo / "configs/janusgraph_config"
        cfg.mkdir(parents=True)
        (cfg / "janusgraph_vars.sh").write_text(
            '[[ "${ENV_TARGET:-}" == janusgraph || "${ENV_TARGET:-}" == *janusgraph_vars.sh ]] || return 0\n' + VARS)
        yield box


def run_hook(sb, hook, *args, env=None):
    out = sb.root / "fd3.out"
    result = sb.run_zsh(f'zsh {hook} {" ".join(args)} 3>"{out}"\n',
                        env={"ENV_TARGET": "janusgraph", "ENV_SETUP_QUIET": "1", **(env or {})})
    return (out.read_text() if out.exists() else ""), result


MAP_ENV = {"MIRROR_JANUSGRAPH_COMPONENTS": "janusgraph", "MIRROR_JANUSGRAPH_CONTENT": "images"}


def test_hook_files_exist_and_parse():
    for f in (SEG0, MAP, TAP):
        assert os.access(REPO / f, os.X_OK), f
        assert subprocess.run(["zsh", "-n", str(REPO / f)]).returncode == 0
    conf = (REPO / f"{TRACK}/0_initial_setup/installs/janusgraph.conf").read_text()
    for key in ("INSTALL_ID", "INSTALL_ENV_TARGET", "INSTALL_CONFIG_DIR_VAR", "INSTALL_REGISTRY_PATH_DEFAULT",
                "INSTALL_IMAGE_SOURCE_VAR", "INSTALL_IMAGE_SOURCE_PRIVATE", "INSTALL_IMAGE_SOURCE_LOCAL"):
        assert f"{key}=" in conf
    assert 'INSTALL_CONFIG_DIR_VAR="JANUSGRAPH_CONFIG_DIR"' in conf and 'INSTALL_ENV_GUARD="true"' in conf
    assert "MIRROR_JANUSGRAPH_VERSIONS" in (REPO / f"{TRACK}/0_initial_setup/installs/janusgraph.sh.j2").read_text()


def test_components_catalog(sb):
    text, r = run_hook(sb, SEG0, "components", env={"PREG_NO_ENV": "1"})
    assert r.returncode == 0, r.stderr
    assert [line.split("\t")[1] for line in text.splitlines()] == ["janusgraph"]


def test_prefill_uses_config_version_else_catalog_default(sb):
    text, r = run_hook(sb, SEG0, "prefill")
    assert r.returncode == 0, r.stderr
    values = dict(line.split("\t", 1) for line in text.splitlines())
    assert values["MIRROR_JANUSGRAPH_COMPONENTS"] == "janusgraph"
    assert values["MIRROR_JANUSGRAPH_CONTENT"] == "images"
    assert values["MIRROR_JANUSGRAPH_VERSIONS"] == CATALOG["default"]
    (sb.repo / "configs/janusgraph_config/janusgraph_vars.sh").write_text("")
    text, _ = run_hook(sb, SEG0, "prefill")
    assert dict(line.split("\t", 1) for line in text.splitlines())["MIRROR_JANUSGRAPH_VERSIONS"] == CATALOG["default"]


def test_map_lists_the_image_by_digest(sb):
    text, r = run_hook(sb, MAP, "map", env=MAP_ENV)
    assert r.returncode == 0, r.stdout + r.stderr
    items = [json.loads(line) for line in text.splitlines()]
    assert items == [{"kind": "image", "source": SOURCE, "component": "janusgraph", "scope": "install"}]
    assert "1/1 versions (100%)" in r.stdout + r.stderr
    assert sb.calls("oc") == [] and sb.calls("podman") == []


def test_map_nothing_when_unselected_and_dies_on_unknown_version(sb):
    text, r = run_hook(sb, MAP, "map")
    assert r.returncode == 0 and text == ""
    text, r = run_hook(sb, MAP, "map", env={**MAP_ENV, "MIRROR_JANUSGRAPH_VERSIONS": "9.9.9"})
    assert r.returncode != 0 and "no image digest" in r.stdout + r.stderr and text == ""


TAP_ENV = {"MIRROR_INSTALL_PULL_PREFIX": "reg.example:5000/janusgraph", "MIRROR_REGISTRY_ROOT": "reg.example:5000",
           "MIRROR_REGISTRY_PULL_USER": "puller", "MIRROR_REGISTRY_PULL_PASSWORD": "pull-pw-fake",
           "MIRROR_RESOLVED_IMAGE_SOURCE": "private", "MIRROR_INSTALL_ID": "janusgraph",
           "MIRROR_INSTALL_PATH": "janusgraph", "MIRROR_CLUSTER_REDIRECT": "both"}


def test_tap_writes_overrides_with_default_layout(sb):
    ws = sb.root / "ws"
    ws.mkdir()
    text, r = run_hook(sb, TAP, "tap", env={**TAP_ENV, "MIRROR_WORKSPACE": str(ws)})
    assert r.returncode == 0, r.stdout + r.stderr
    f = sb.repo / "configs/janusgraph_config/registry_overrides.sh"
    body = f.read_text()
    assert oct(f.stat().st_mode & 0o777) == "0o600"
    assert 'ENV_TARGET:-}" == janusgraph' in body
    assert "export JANUSGRAPH_IMAGE_SOURCE='private'" in body
    assert "export JANUSGRAPH_PRIVATE_REGISTRY_HOST='reg.example:5000'" in body
    assert "export JANUSGRAPH_REGISTRY_PATH='janusgraph/janusgraph'" in body
    assert "export JANUSGRAPH_PRIVATE_REGISTRY_USER='puller'" in body
    assert "pull secret" in body.lower()
    assert subprocess.run(["zsh", "-n", str(f)]).returncode == 0


def test_tap_takes_the_path_from_the_mapped_target(sb):
    ws = sb.root / "ws"
    (ws / "janusgraph").mkdir(parents=True)
    rel = "custom/janusgraph"   # a path override, so the default layout cannot explain the result
    (ws / "janusgraph/targets.tsv").write_text(
        "\t".join([SOURCE, f"{rel}:{DIGEST.replace(':', '-')}", "docker.io/janusgraph/janusgraph", rel, "janusgraph"]) + "\n")
    env = {**TAP_ENV, "MIRROR_WORKSPACE": str(ws), "MIRROR_REGISTRY_ROOT": "reg.example:5000/ns",
           "MIRROR_INSTALL_PULL_PREFIX": "reg.example:5000/ns/janusgraph"}
    _, r = run_hook(sb, TAP, "tap", env=env)
    assert r.returncode == 0, r.stdout + r.stderr
    body = (sb.repo / "configs/janusgraph_config/registry_overrides.sh").read_text()
    assert "export JANUSGRAPH_PRIVATE_REGISTRY_HOST='reg.example:5000'" in body
    assert "export JANUSGRAPH_REGISTRY_PATH='ns/custom'" in body


def test_verify_cluster_skips_when_not_installed(sb):
    _, r = run_hook(sb, TAP, "verify-cluster", env={**TAP_ENV, "MIRROR_WORKSPACE": str(sb.root / "ws")})
    assert r.returncode == 0, r.stdout + r.stderr
