"""Wave-2 opt-in mirroring components (contract .claude/plans/confluent-addons-wave2/README.md section 3.3).

confluent-gateway, flink-sql-2-3, flink-ai-models and confluent-cli are listed by the segment-0 hook, mapped by the
segment-1 hook when selected, and never prefilled: default outputs stay byte-identical to the CPC add-on commit.
The hooks run in throwaway sandbox repos (tests/mcm_harness.py) with a fake config, never against configs/.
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

from mcm_harness import make_sandbox  # noqa: E402

BASE_REF = "b08ad3c"
SEG0 = "scripts/private_registry_mirroring/0_initial_setup/installs/confluent.sh"
MAP = "scripts/private_registry_mirroring/1_map_content/installs/confluent.sh"
EXTRAS = [
    "pyproject.toml",
    "src/helpers/version_catalog.json", "src/helpers/confluent_versions_master.yaml",
    "scripts/private_registry_mirroring/0_initial_setup/installs",
    "scripts/private_registry_mirroring/1_map_content/installs",
]
NEW = ["confluent-gateway", "flink-sql-2-3", "flink-ai-models", "confluent-cli"]
PLATFORM = {
    "PROJECT_CONFLUENT_SERVER": "confluent",
    "CONFLUENT_VERSION": "8.4.1",
    "CONFLUENT_C3_VERSION": "2.5.0",
    "CONFLUENT_INSTALL_SCHEMA_REGISTRY": "true",
    "CONFLUENT_INSTALL_CONTROL_CENTER": "true",
    "PROJECT_CONFLUENT_FLINK": "confluent-flink",
    "FLINK_CMF_CHART_VERSION": "2.5.0",
    # The add-ons are configured: prefill must still not add their components.
    "CONFLUENT_GATEWAY_ENABLED": "true",
    "FLINK_AI_ENABLED": "true",
}
DEFAULT_SELECTION = ("broker,schema-registry,connect,ksqldb,rest-proxy,control-center,c3-gateway,ldap,keycloak,"
                     "flink-runtime,flink-sql")


def git_show(path):
    r = subprocess.run(["git", "show", f"{BASE_REF}:{path}"], cwd=REPO, capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip(f"baseline {BASE_REF} not available")
    return r.stdout


@pytest.fixture
def sb():
    with make_sandbox(extra=EXTRAS) as box:
        os.symlink(REPO / ".venv", box.repo / ".venv")
        yield box


def fd3(sb, hook, *args, env=None):
    out = sb.root / "fd3.out"
    result = sb.run_zsh(f'zsh {hook} {" ".join(args)} 3>"{out}"\n',
                        env={"ENV_TARGET": "confluent", "ENV_SETUP_QUIET": "1", **(env or {})})
    assert result.returncode == 0, result.stdout + result.stderr
    return out.read_text(), result


def _baseline(sb, hook):
    base = sb.repo / hook.replace("confluent.sh", "confluent_baseline.sh")
    base.write_text(git_show(hook))
    return str(base.relative_to(sb.repo))


def test_components_list_the_opt_in_ids(sb):
    text, _ = fd3(sb, SEG0, "components", env={"PREG_NO_ENV": "1"})
    ids = [line.split("\t")[1] for line in text.splitlines()]
    assert ids[-4:] == NEW
    old, _ = fd3(sb, _baseline(sb, SEG0), "components", env={"PREG_NO_ENV": "1"})
    assert text.startswith(old)


@pytest.mark.parametrize("mode", ["scripts", "operator"])
def test_prefill_never_adds_them(sb, mode):
    sb.write_config("confluent", extra={**PLATFORM, "CONFLUENT_DEPLOY_MODE": mode})
    new, _ = fd3(sb, SEG0, "prefill")
    old, _ = fd3(sb, _baseline(sb, SEG0), "prefill")
    assert new == old
    assert not any(c in new for c in NEW)


@pytest.mark.parametrize("selection,content", [(DEFAULT_SELECTION, "images,operators"),
                                               ("flink-operator,flink-cmf", "images")])
def test_map_default_selection_is_unchanged(sb, selection, content):
    sb.write_config("confluent", extra=PLATFORM)
    env = {"MIRROR_CONFLUENT_COMPONENTS": selection, "MIRROR_CONFLUENT_CONTENT": content}
    new, _ = fd3(sb, MAP, "map", env=env)
    old, _ = fd3(sb, _baseline(sb, MAP), "map", env=env)
    assert new == old


def test_map_emits_the_opt_in_images(sb):
    sb.write_config("confluent", extra=PLATFORM)
    env = {"MIRROR_CONFLUENT_COMPONENTS": ",".join(NEW), "MIRROR_CONFLUENT_CONTENT": "images"}
    text, _ = fd3(sb, MAP, "map", env=env)
    images = [(i["source"], i["component"]) for i in map(json.loads, text.splitlines()) if i["kind"] == "image"]
    assert images == [
        ("docker.io/confluentinc/confluent-gateway:1.4.0", "confluent-gateway"),
        ("confluentinc/cp-flink-sql:2.3-cmf2.5-cp3", "flink-sql-2-3"),
        ("confluentinc/cp-flink-models:1.0.0", "flink-ai-models"),
        ("confluentinc/confluent-cli:4.84.0", "confluent-cli"),
    ]
    sb.write_config("confluent", extra={**PLATFORM, "CONFLUENT_GATEWAY_IMAGE": "registry.example.com/cg:2",
                                        "FLINK_AI_MODELS_IMAGE": "registry.example.com/models:3"})
    text, _ = fd3(sb, MAP, "map", env=env)
    sources = [i["source"] for i in map(json.loads, text.splitlines())]
    assert sources[0] == "registry.example.com/cg:2" and sources[2] == "registry.example.com/models:3"
