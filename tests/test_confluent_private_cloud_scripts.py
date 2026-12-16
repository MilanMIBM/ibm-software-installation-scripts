"""Confluent Private Cloud promote folder (contract .claude/plans/confluent-private-cloud-promotion/README.md §6).

Every script runs in a temp copy of the repo (scripts/, src/helpers, env_bootstrap.sh; the venv is symlinked) with
the fake oc/helm/curl of tests/fakes/confluent first on PATH, a temp HOME/TMPDIR/MCM state and a generated
confluent_vars.sh in the copy's configs/. Nothing reaches a cluster or the real configs/.
"""

import json
import os
import re
import shutil
import stat
import subprocess
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
FAKE_TOOL = REPO / "tests/fakes/confluent/fake_tool.py"
P = "scripts/install_confluent_platform/promote_instance_to_confluent_private_cloud"
U = f"{P}/utility_scripts_confluent_private_cloud"
GEN = f"{P}/0_cpc_prepare_template_config.sh"
FULL = f"{P}/full_installprocess-confluent_private_cloud.sh"
VARS = "configs/confluent_platform_config/confluent_vars.sh"
BEGIN = "# >>> confluent private cloud (added by promote_instance_to_confluent_private_cloud) >>>"
END = "# <<< confluent private cloud (added by promote_instance_to_confluent_private_cloud) <<<"
SECRET = "CPC-SECRET-KEY-abc.123"
WRITE_VERBS = {"apply", "create", "delete", "patch", "label", "annotate", "adm", "secrets", "rollout",
               "wait", "set", "scale", "replace"}
OVERRIDES = """
# --- test overrides -----------------------------------------------------------
export OC_LOGIN="true"
export CFO_POLL_INTERVAL="10"
"""
SECTION3_VARS = [
    "CONFLUENT_PRIVATE_CLOUD_ENABLED", "CONFLUENT_CPC_CHAIN", "CONFLUENT_CPC_LICENSE_KEY",
    "CONFLUENT_CPC_INTELLIGENT_REPLICATION", "CONFLUENT_CPC_IR_PUSH_MAX_THREADS",
    "CONFLUENT_CPC_IR_PUSH_THREADS_PER_REMOTE_BROKER", "CONFLUENT_CPC_IR_PUSH_MAX_MEMORY_BUFFER_BYTES",
    "CONFLUENT_CPC_MULTI_TENANCY", "CONFLUENT_CPC_MT_CREATE_TENANT_NAME_SERVICES", "CONFLUENT_CPC_TENANTS",
    "CONFLUENT_CPC_GATEWAY_ENABLED", "CONFLUENT_CPC_GATEWAY_IMAGE", "CONFLUENT_CPC_GATEWAY_NAME",
    "CONFLUENT_CPC_GATEWAY_REPLICAS", "CONFLUENT_CPC_GATEWAY_CPU_REQUEST", "CONFLUENT_CPC_GATEWAY_CPU_LIMIT",
    "CONFLUENT_CPC_GATEWAY_MEM_REQUEST", "CONFLUENT_CPC_GATEWAY_MEM_LIMIT", "CONFLUENT_CPC_GATEWAY_PORT",
    "CONFLUENT_CPC_GATEWAY_ADMIN_PORT", "CONFLUENT_CPC_GATEWAY_EXPOSE", "CONFLUENT_CPC_GATEWAY_LICENSE_SECRET",
    "CONFLUENT_CPC_GATEWAY_INIT_IMAGE",
]
SCRIPTS = sorted(str(p.relative_to(REPO)) for p in (REPO / P).rglob("*.sh"))
HELP_FLAGS = {
    "0_cpc_prepare_template_config.sh": ["--license-key", "--no-ir", "--ir-threads", "--multi-tenancy", "--tenants",
                                         "--gateway", "--gateway-expose", "--gateway-replicas", "--no-chain",
                                         "--rewrite", "--dry-run", "--target-cluster"],
    "1.0_cpc_preflight.sh": ["--help", "Exit status"],
    "1.1_cpc_promote.sh": ["--dry-run", "--yes", "--skip-platform", "--from-platform-chain"],
    "1.2_cpc_status.sh": ["--log-lines", "Exit status"],
    "1.3_cpc_get_instance_details.sh": ["--help", "confluent_instance_details.sh"],
    "full_installprocess-confluent_private_cloud.sh": ["--from-platform-chain", "--list-steps", "--skip"],
    "x.0_cpc_deactivate.sh": ["--dry-run", "--yes", "--decommission-tenants", "--keep-gateway", "--force"],
    "x.1_cpc_gateway.sh": ["--apply", "--delete", "--status", "--dry-run"],
    "x.2_cpc_tenant.sh": ["--list", "--create", "--resize", "--delete", "--ingress", "--egress",
                          "--max-partitions", "--admin"],
    "x.3_cpc_toggle_feature.sh": ["--ir", "--multi-tenancy", "--gateway", "--dry-run"],
}


def _base_env(home):
    return {"HOME": str(home), "PATH": f"{home / 'bin'}:/usr/bin:/bin", "TMPDIR": f"{home / 'tmp'}/",
            "_CP4D_PREP_DONE": "1", "ENV_SETUP_QUIET": "1", "LANG": "en_US.UTF-8", "TZ": "UTC",
            "MCM_STATE_FILE": str(home / "mcm" / "multi_cluster_management.sh"), "PYTHONDONTWRITEBYTECODE": "1"}


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    root = tmp_path_factory.mktemp("cpc-repo")
    ignore = shutil.ignore_patterns("__pycache__", "confluent_platform_vars", "flink_vars")
    shutil.copytree(REPO / "scripts/install_confluent_platform", root / "scripts/install_confluent_platform",
                    ignore=ignore, symlinks=True)
    for name in ("source_env_setup.sh", "operator_install_helpers.sh", "0.0_make_executable.sh"):
        if (REPO / "scripts" / name).exists():
            shutil.copy2(REPO / "scripts" / name, root / "scripts" / name)
    shutil.copytree(REPO / "src/helpers", root / "src/helpers", ignore=ignore)
    for name in ("env_bootstrap.sh", "pyproject.toml", "s_env.sh"):
        if (REPO / name).exists():
            shutil.copy2(REPO / name, root / name)
    (root / ".venv").symlink_to(REPO / ".venv")
    home = tmp_path_factory.mktemp("cpc-gen-home")
    (home / "tmp").mkdir()
    env = _base_env(home)
    env["PATH"] = "/usr/bin:/bin"
    subprocess.run(["zsh", "scripts/install_confluent_platform/0_confluent_prepare_template_config.sh", "--size",
                    "small", "--cluster-id", "AAAAAAAAAAAAAAAAAAAAAA"], cwd=root, env=env, check=True,
                   capture_output=True, text=True, timeout=120)
    cfg = root / VARS
    base = cfg.read_text() + OVERRIDES
    cfg.write_text(base)
    r = subprocess.run(["zsh", GEN, "--license-key", SECRET, "--gateway"], cwd=root, env=env, capture_output=True,
                       text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    return types.SimpleNamespace(root=root, base_vars=base, cpc_vars=cfg.read_text(), gen_home=home)


@pytest.fixture
def run(tree, tmp_path):
    home = tmp_path
    (home / "bin").mkdir()
    (home / "tmp").mkdir()
    for name in ("oc", "kubectl", "helm", "curl", "confluent", "podman", "skopeo", "sleep"):
        (home / "bin" / name).symlink_to(FAKE_TOOL)
    log = home / "calls.log"
    cfg = tree.root / VARS
    details = tree.root / "configs/confluent_platform_config/confluent_instance_details.sh"

    def _run(script, *args, vars_text=None, extra_vars="", responses=None, stdin=None, env=None):
        cfg.write_text((tree.cpc_vars if vars_text is None else vars_text) + extra_vars)
        if log.exists():
            log.unlink()
        full = _base_env(home)
        full["FAKE_LOG"] = str(log)
        if responses is not None:
            path = home / "responses.json"
            path.write_text(json.dumps(responses))
            full["FAKE_RESPONSES"] = str(path)
        full.update(env or {})
        r = subprocess.run(["zsh", script, *args], cwd=tree.root, env=full, capture_output=True, text=True,
                           timeout=120, check=False, input=stdin if stdin is not None else "")
        r.calls = log.read_text().splitlines() if log.exists() else []
        r.writes = [c for c in r.calls if c.split()[0] in ("oc", "kubectl") and len(c.split()) > 1
                    and c.split()[1] in WRITE_VERBS and c.split()[1:3] != ["rollout", "status"]]
        r.vars = cfg.read_text()
        return r

    yield _run
    if details.exists():   # sourced by every later run of the tree (source_env_setup.sh)
        details.unlink()


def _exports(text):
    return dict(re.findall(r'^export ([A-Z0-9_]+)="(.*)"$', text, flags=re.M))


def _block(text):
    i, j = text.index(BEGIN), text.index(END)
    return text[i:j + len(END)]


# ---------------------------------------------------------------------------------------------------------------
# Syntax + help
# ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("script", SCRIPTS)
def test_zsh_syntax_and_executable(script):
    path = REPO / script
    assert os.access(path, os.X_OK), f"{script} is not executable"
    r = subprocess.run(["zsh", "-n", str(path)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("name", sorted(HELP_FLAGS))
def test_help_exits_0_and_names_the_flags(run, name):
    script = next(s for s in SCRIPTS if s.endswith("/" + name))
    r = run(script, "--help")
    assert r.returncode == 0, r.stdout + r.stderr
    for flag in HELP_FLAGS[name]:
        assert flag in r.stdout, f"{name} --help does not mention {flag}"
    assert not r.writes


# ---------------------------------------------------------------------------------------------------------------
# 0_cpc_prepare_template_config.sh
# ---------------------------------------------------------------------------------------------------------------
def test_generator_writes_the_block_once_without_echoing_the_license(tree, run):
    (tree.root / VARS).write_text(tree.base_vars)
    cfg = tree.root / VARS
    os.chmod(cfg, 0o640)
    r = run(GEN, "--license-key", SECRET, "--gateway", "--gateway-expose", "nodeport", vars_text=tree.base_vars)
    assert r.returncode == 0, r.stdout + r.stderr
    assert SECRET not in r.stdout + r.stderr
    assert "(set)" in r.stdout
    assert stat.S_IMODE(cfg.stat().st_mode) == 0o640, "the vars file lost its mode"
    text = r.vars
    assert text.count(BEGIN) == 1 and text.count(END) == 1
    assert text.startswith(tree.base_vars.rstrip("\n")), "text before the block changed"
    values = _exports(_block(text))
    assert list(values) == SECTION3_VARS
    assert values["CONFLUENT_PRIVATE_CLOUD_ENABLED"] == "true"
    assert values["CONFLUENT_CPC_LICENSE_KEY"] == SECRET
    assert values["CONFLUENT_CPC_GATEWAY_ENABLED"] == "true"
    assert values["CONFLUENT_CPC_GATEWAY_EXPOSE"] == "nodeport"
    assert values["CONFLUENT_CPC_GATEWAY_IMAGE"] == "confluentinc/cpc-gateway:1.4.0"
    assert values["CONFLUENT_CPC_INTELLIGENT_REPLICATION"] == "true"
    assert values["CONFLUENT_CPC_MULTI_TENANCY"] == "false"
    assert subprocess.run(["zsh", "-n", str(cfg)]).returncode == 0
    os.chmod(cfg, 0o600)


def test_generator_rerun_is_idempotent_and_flags_update_single_values(run, tree):
    again = run(GEN)
    assert again.returncode == 0, again.stdout + again.stderr
    assert again.vars == tree.cpc_vars
    assert "nothing changed" in again.stdout

    r = run(GEN, "--no-ir", "--gateway-replicas", "5")
    assert r.returncode == 0, r.stdout + r.stderr
    values = _exports(_block(r.vars))
    assert values["CONFLUENT_CPC_INTELLIGENT_REPLICATION"] == "false"
    assert values["CONFLUENT_CPC_GATEWAY_REPLICAS"] == "5"
    assert values["CONFLUENT_CPC_LICENSE_KEY"] == SECRET
    assert r.vars.count(BEGIN) == 1

    lic = run(GEN, "--license-key", "OTHER-KEY-xyz")
    assert lic.returncode == 0
    assert "OTHER-KEY-xyz" not in lic.stdout + lic.stderr and SECRET not in lic.stdout + lic.stderr
    assert _exports(_block(lic.vars))["CONFLUENT_CPC_LICENSE_KEY"] == "OTHER-KEY-xyz"


def test_generator_rewrite_resets_the_block_and_keeps_the_license(run, tree):
    edited = tree.cpc_vars.replace('export CONFLUENT_CPC_GATEWAY_REPLICAS="3"', 'export CONFLUENT_CPC_GATEWAY_REPLICAS="7"')
    r = run(GEN, "--rewrite", "--multi-tenancy", vars_text=edited)
    assert r.returncode == 0, r.stdout + r.stderr
    assert SECRET not in r.stdout + r.stderr
    assert r.vars.count(BEGIN) == 1
    values = _exports(_block(r.vars))
    assert values["CONFLUENT_CPC_GATEWAY_REPLICAS"] == "3"
    assert values["CONFLUENT_CPC_GATEWAY_ENABLED"] == "false"
    assert values["CONFLUENT_CPC_MULTI_TENANCY"] == "true"
    assert values["CONFLUENT_CPC_LICENSE_KEY"] == SECRET
    assert "(kept)" in r.stdout


def test_generator_dry_run_writes_nothing_and_hides_the_license(run, tree):
    r = run(GEN, "--license-key", SECRET, "--dry-run", vars_text=tree.base_vars)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.vars == tree.base_vars
    assert BEGIN in r.stdout and SECRET not in r.stdout + r.stderr
    assert 'CONFLUENT_CPC_LICENSE_KEY="(set)"' in r.stdout
    upd = run(GEN, "--no-ir", "--dry-run")
    assert upd.returncode == 0 and upd.vars == tree.cpc_vars
    assert "[DRY-RUN] CONFLUENT_CPC_INTELLIGENT_REPLICATION: true -> false" in upd.stdout


def test_generator_rejects_bad_values(run, tree):
    for args in (["--gateway-expose", "route"], ["--ir-threads", "x"], ["--tenants", "Bad_Name:1:1:1"],
                 ["--ir-threads", "2", "--ir-threads-per-broker", "3", "--rewrite"]):
        r = run(GEN, *args)
        assert r.returncode == 1, (args, r.stdout, r.stderr)
        assert r.vars == tree.cpc_vars


# ---------------------------------------------------------------------------------------------------------------
# full installer, x.2, x.0, promote
# ---------------------------------------------------------------------------------------------------------------
def test_full_installer_list_steps(run, tree):
    r = run(FULL, "--list-steps")
    assert r.returncode == 0, r.stdout + r.stderr
    steps = re.findall(r"^\[INFO\]   \[(?:run |skip|off )\] (\S+)", r.stdout, flags=re.M)
    assert steps == ["preflight", "promote", "status", "instance-details"]
    assert not r.calls
    off = run(FULL, "--list-steps", env={"DO_CPC_STATUS": "false"})
    assert "[off ] status" in off.stdout
    missing = run(FULL, "--list-steps", vars_text=tree.base_vars)
    assert missing.returncode == 1
    assert "0_cpc_prepare_template_config.sh" in missing.stderr


def test_full_installer_from_platform_chain_leaves_deactivated_cpc_alone(run, tree):
    off = tree.cpc_vars.replace('export CONFLUENT_PRIVATE_CLOUD_ENABLED="true"', 'export CONFLUENT_PRIVATE_CLOUD_ENABLED="false"')
    r = run(FULL, "--from-platform-chain", vars_text=off)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "not promote it again" in r.stdout
    assert not r.writes


def test_tenants_are_blocked_in_scripts_mode(run):
    for args in (["--list"], ["--create", "team-a", "--max-partitions", "10"]):
        r = run(f"{U}/x.2_cpc_tenant.sh", *args, extra_vars='\nexport CONFLUENT_DEPLOY_MODE="scripts"\n')
        assert r.returncode == 2, r.stdout + r.stderr
        assert "[BLOCKED]" in r.stderr
        assert not r.writes


def test_deactivate_dry_run_reports_the_plan_and_changes_nothing(run, tree):
    r = run(f"{U}/x.0_cpc_deactivate.sh", "--dry-run")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "[3/4] save CONFLUENT_PRIVATE_CLOUD_ENABLED=false" in r.stdout
    assert "LICENSE WARNING" in r.stdout      # no CONFLUENT_LICENSE_KEY in the fixture
    assert not r.writes
    assert r.vars == tree.cpc_vars


def test_deactivate_stops_on_tenants_without_decommission(run, tree):
    lkc = [{"tool": "oc", "match": r"get logicalkafkaclusters\.platform\.confluent\.io -n \S+ -o jsonpath",
            "stdout": "team-a\nteam-b\n"}]
    r = run(f"{U}/x.0_cpc_deactivate.sh", "--dry-run", responses=lkc)
    assert r.returncode == 1
    assert "team-a" in r.stderr and "--decommission-tenants" in r.stderr
    d = run(f"{U}/x.0_cpc_deactivate.sh", "--dry-run", "--decommission-tenants", responses=lkc)
    assert d.returncode == 0, d.stdout + d.stderr
    assert "delete 2 tenant(s): team-a, team-b" in d.stdout
    assert not d.writes and d.vars == tree.cpc_vars


def test_promote_dry_run_in_scripts_mode_changes_nothing(run, tree):
    r = run(f"{P}/1.1_cpc_promote.sh", "--dry-run", extra_vars='\nexport CONFLUENT_DEPLOY_MODE="scripts"\n')
    assert r.returncode == 0, r.stdout + r.stderr
    assert SECRET not in r.stdout + r.stderr
    assert "scripts-mode 1.1 has no --dry-run" in r.stdout
    assert "02-deployment-confluent-gateway.yaml" in r.stdout
    assert not r.writes


def test_status_reports_ir_refused_without_a_cpc_license(run):
    # Live itz-bqahlr (CP 8.4.1, Enterprise trial): the effective config says true but every broker logged
    # "Intelligent replication requires a Confluent Private Cloud (CPC) license. Disabling intelligent replication."
    refused = ("[ERROR] ... [BrokerServer id=1] Intelligent replication requires a Confluent Private Cloud (CPC) "
               "license. Disabling intelligent replication.")
    responses = [
        {"tool": "oc", "match": r"kafka-configs .*--describe", "stdout": "  confluent.intelligent.replication.enable=true sensitive=false\n"},
        {"tool": "oc", "match": r"^logs broker-0", "stdout": refused + "\n"},
    ]
    r = run(f"{P}/1.2_cpc_status.sh", extra_vars='\nexport CONFLUENT_DEPLOY_MODE="scripts"\n', responses=responses)
    assert "the broker disabled it at start-up: no CPC license" in r.stdout, r.stdout + r.stderr
    assert "Intelligent Replication is requested but not active" in r.stdout
    assert r.returncode == 1 and not r.writes
