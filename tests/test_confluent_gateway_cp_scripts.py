"""Confluent Gateway on plain CP: install_confluent_gateway_addon/ + the platform uninstall hooks
(wave-2 contract .claude/plans/confluent-addons-wave2/README.md sections 3.2 and 3.3).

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
G = "scripts/install_confluent_platform/install_confluent_gateway_addon"
GU = f"{G}/utility_scripts_confluent_gateway"
GEN = f"{G}/0_gateway_prepare_template_config.sh"
FULL = f"{G}/full_installprocess-confluent_gateway.sh"
APPLY = f"{G}/1.1_gateway_apply.sh"
REMOVE = f"{GU}/x.0_gateway_remove.sh"
X0 = "scripts/install_confluent_platform/utility_scripts_confluent_platform/x.0_confluent_uninstall.sh"
X0_OP = "scripts/install_confluent_platform/utility_scripts_confluent_platform/operator/x.0_confluent_uninstall.sh"
CPC_REF = "b08ad3c"   # last commit before the wave-2 uninstall hooks
VARS = "configs/confluent_platform_config/confluent_vars.sh"
BEGIN = "# >>> confluent gateway (added by install_confluent_gateway_addon) >>>"
END = "# <<< confluent gateway (added by install_confluent_gateway_addon) <<<"
SECRET = "GW-SECRET-KEY-abc.123"
WRITE_VERBS = {"apply", "create", "delete", "patch", "label", "annotate", "adm", "secrets", "rollout",
               "wait", "set", "scale", "replace"}
OVERRIDES = """
# --- test overrides -----------------------------------------------------------
export OC_LOGIN="true"
export CFO_POLL_INTERVAL="10"
"""
CONTRACT_VARS = [
    "CONFLUENT_GATEWAY_ENABLED", "CONFLUENT_GATEWAY_CHAIN", "CONFLUENT_GATEWAY_IMAGE", "CONFLUENT_GATEWAY_LICENSE_KEY",
    "CONFLUENT_GATEWAY_NAME", "CONFLUENT_GATEWAY_REPLICAS", "CONFLUENT_GATEWAY_CPU_REQUEST",
    "CONFLUENT_GATEWAY_CPU_LIMIT", "CONFLUENT_GATEWAY_MEM_REQUEST", "CONFLUENT_GATEWAY_MEM_LIMIT",
    "CONFLUENT_GATEWAY_PORT", "CONFLUENT_GATEWAY_ADMIN_PORT", "CONFLUENT_GATEWAY_EXPOSE",
    "CONFLUENT_GATEWAY_LICENSE_SECRET", "CONFLUENT_GATEWAY_INIT_IMAGE",
]
SCRIPTS = sorted(str(p.relative_to(REPO)) for p in (REPO / G).rglob("*.sh"))
HELP_FLAGS = {
    "0_gateway_prepare_template_config.sh": ["--license-key-file", "--license-key-stdin", "--image", "--name", "--replicas", "--expose",
                                             "--port", "--admin-port", "--no-chain", "--rewrite", "--dry-run",
                                             "--target-cluster"],
    "1.0_gateway_preflight.sh": ["--help", "Exit status"],
    "1.1_gateway_apply.sh": ["--dry-run", "--yes", "--trial"],
    "1.2_gateway_status.sh": ["trial", "Exit status"],
    "1.3_gateway_get_instance_details.sh": ["--help", "confluent_instance_details.sh"],
    "full_installprocess-confluent_gateway.sh": ["--from-platform-chain", "--list-steps", "--skip", "--trial"],
    "x.0_gateway_remove.sh": ["--dry-run", "--yes"],
}


def _base_env(home):
    return {"HOME": str(home), "PATH": f"{home / 'bin'}:/usr/bin:/bin", "TMPDIR": f"{home / 'tmp'}/",
            "_CP4D_PREP_DONE": "1", "ENV_SETUP_QUIET": "1", "LANG": "en_US.UTF-8", "TZ": "UTC",
            "MCM_STATE_FILE": str(home / "mcm" / "multi_cluster_management.sh"), "PYTHONDONTWRITEBYTECODE": "1"}


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    root = tmp_path_factory.mktemp("gw-repo")
    ignore = shutil.ignore_patterns("__pycache__", "confluent_platform_vars", "flink_vars")
    shutil.copytree(REPO / "scripts/install_confluent_platform", root / "scripts/install_confluent_platform",
                    ignore=ignore, symlinks=True)
    for name in ("source_env_setup.sh", "operator_install_helpers.sh", "0.0_make_executable.sh"):
        if (REPO / "scripts" / name).exists():
            shutil.copy2(REPO / "scripts" / name, root / "scripts" / name)
    shutil.copytree(REPO / "src/helpers", root / "src/helpers", ignore=ignore)
    # Another add-on's helper (tiered storage) is stubbed per test where needed; never the real one here.
    (root / "src/helpers/confluent_tiered_storage_helpers.sh").unlink(missing_ok=True)
    for name in ("env_bootstrap.sh", "pyproject.toml", "s_env.sh"):
        if (REPO / name).exists():
            shutil.copy2(REPO / name, root / name)
    (root / ".venv").symlink_to(REPO / ".venv")
    home = tmp_path_factory.mktemp("gw-gen-home")
    (home / "tmp").mkdir()
    env = _base_env(home)
    env["PATH"] = "/usr/bin:/bin"
    subprocess.run(["zsh", "scripts/install_confluent_platform/0_confluent_prepare_template_config.sh", "--size",
                    "small", "--cluster-id", "AAAAAAAAAAAAAAAAAAAAAA"], cwd=root, env=env, check=True,
                   capture_output=True, text=True, timeout=120)
    cfg = root / VARS
    base = cfg.read_text() + OVERRIDES
    cfg.write_text(base)
    r = subprocess.run(["zsh", GEN, "--license-key-stdin"], cwd=root, env=env, capture_output=True, text=True,
                       timeout=60, input=SECRET + "\n")
    assert r.returncode == 0, r.stdout + r.stderr
    return types.SimpleNamespace(root=root, base_vars=base, gw_vars=cfg.read_text(), gen_home=home)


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
        cfg.write_text((tree.gw_vars if vars_text is None else vars_text) + extra_vars)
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
                           timeout=180, check=False, input=stdin if stdin is not None else "")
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


SCRIPTS_MODE = '\nexport CONFLUENT_DEPLOY_MODE="scripts"\n'
PRESENT = [{"tool": "oc", "match": r"get statefulset broker .*-o name", "stdout": "statefulset.apps/broker\n"},
           {"tool": "oc", "match": r"get kafkas\.platform\.confluent\.io kafka .*-o name",
            "stdout": "kafka.platform.confluent.io/kafka\n"}]


# ---------------------------------------------------------------------------------------------------------------
# Syntax + help
# ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("script", SCRIPTS + [X0, X0_OP, "src/helpers/confluent_gateway_helpers.sh"])
def test_zsh_syntax_and_executable(script):
    path = REPO / script
    if script.startswith("scripts/"):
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
# 0_gateway_prepare_template_config.sh
# ---------------------------------------------------------------------------------------------------------------
def test_generator_writes_the_block_once_in_contract_order(tree, run):
    cfg = tree.root / VARS
    r = run(GEN, "--license-key-stdin", "--expose", "NodePort", vars_text=tree.base_vars, stdin=SECRET)
    os.chmod(cfg, 0o640)
    keyfile = tree.root.parent / "gw-test.key"
    keyfile.write_text(SECRET + "\n")
    r = run(GEN, "--license-key-file", str(keyfile), "--expose", "NodePort", "--rewrite", vars_text=tree.base_vars)
    keyfile.unlink()
    assert r.returncode == 0, r.stdout + r.stderr
    assert SECRET not in r.stdout + r.stderr and "(set)" in r.stdout
    assert stat.S_IMODE(cfg.stat().st_mode) == 0o640, "the vars file lost its mode"
    text = r.vars
    assert text.count(BEGIN) == 1 and text.count(END) == 1
    assert text.startswith(tree.base_vars.rstrip("\n")), "text before the block changed"
    values = _exports(_block(text))
    assert list(values) == CONTRACT_VARS
    assert values["CONFLUENT_GATEWAY_ENABLED"] == "true" and values["CONFLUENT_GATEWAY_CHAIN"] == "true"
    assert values["CONFLUENT_GATEWAY_LICENSE_KEY"] == SECRET
    assert values["CONFLUENT_GATEWAY_EXPOSE"] == "nodeport"
    assert values["CONFLUENT_GATEWAY_IMAGE"] == "confluentinc/confluent-gateway:1.4.0"
    assert values["CONFLUENT_GATEWAY_NAME"] == "cp-gateway"
    assert values["CONFLUENT_GATEWAY_LICENSE_SECRET"] == "confluent-gateway-cp-licenses"
    assert subprocess.run(["zsh", "-n", str(cfg)]).returncode == 0
    os.chmod(cfg, 0o600)


def test_generator_rerun_flags_rewrite_and_dry_run(run, tree):
    again = run(GEN)
    assert again.returncode == 0 and again.vars == tree.gw_vars and "nothing changed" in again.stdout
    upd = run(GEN, "--replicas", "1", "--no-chain")
    assert upd.returncode == 0, upd.stdout + upd.stderr
    values = _exports(_block(upd.vars))
    assert values["CONFLUENT_GATEWAY_REPLICAS"] == "1" and values["CONFLUENT_GATEWAY_CHAIN"] == "false"
    assert values["CONFLUENT_GATEWAY_LICENSE_KEY"] == SECRET
    rw = run(GEN, "--rewrite", "--name", "gw-two", vars_text=upd.vars)
    assert rw.returncode == 0 and "(kept)" in rw.stdout and SECRET not in rw.stdout + rw.stderr
    values = _exports(_block(rw.vars))
    assert values["CONFLUENT_GATEWAY_REPLICAS"] == "3" and values["CONFLUENT_GATEWAY_NAME"] == "gw-two"
    assert values["CONFLUENT_GATEWAY_LICENSE_KEY"] == SECRET
    dry = run(GEN, "--license-key-stdin", "--dry-run", vars_text=tree.base_vars, stdin=SECRET)
    assert dry.returncode == 0 and dry.vars == tree.base_vars
    assert 'CONFLUENT_GATEWAY_LICENSE_KEY="(set)"' in dry.stdout and SECRET not in dry.stdout + dry.stderr
    d2 = run(GEN, "--disable", "--dry-run")
    assert d2.vars == tree.gw_vars and "[DRY-RUN] CONFLUENT_GATEWAY_ENABLED: true -> false" in d2.stdout


def test_generator_rejects_bad_values_and_a_cpc_name_clash(run, tree):
    for args in (["--expose", "route"], ["--replicas", "x"], ["--name", "Bad_Name"], ["--port", "70000"],
                 ["--mem-limit", "8 GB"], ["--rewrite", "--admin-port", "19093"]):
        r = run(GEN, *args)
        assert r.returncode == 1, (args, r.stdout, r.stderr)
        assert r.vars == tree.gw_vars
    cpc = tree.base_vars + ('\nexport CONFLUENT_PRIVATE_CLOUD_ENABLED="true"\nexport CONFLUENT_CPC_GATEWAY_ENABLED="true"\n'
                            'export CONFLUENT_CPC_GATEWAY_NAME="confluent-gateway"\n')
    r = run(GEN, "--name", "confluent-gateway", vars_text=cpc)
    assert r.returncode == 1 and "Confluent Private Cloud gateway" in r.stderr and r.vars == cpc
    # The key is never taken on argv (ps, shell history): --license-key is refused, nothing is written.
    for args in (["--license-key", SECRET], [f"--license-key={SECRET}"]):
        r = run(GEN, *args)
        assert r.returncode == 1 and "--license-key-file" in r.stderr and r.vars == tree.gw_vars
    assert run(GEN, "--license-key-file", "/nonexistent/key").returncode == 1


# ---------------------------------------------------------------------------------------------------------------
# Full installer
# ---------------------------------------------------------------------------------------------------------------
def test_full_installer_list_steps_and_missing_config(run, tree):
    r = run(FULL, "--list-steps")
    assert r.returncode == 0, r.stdout + r.stderr
    steps = re.findall(r"^\[INFO\]   \[(?:run |skip|off )\] (\S+)", r.stdout, flags=re.M)
    assert steps == ["preflight", "apply", "status", "instance-details"]
    assert not r.calls
    assert "[off ] status" in run(FULL, "--list-steps", env={"DO_GATEWAY_STATUS": "false"}).stdout
    missing = run(FULL, "--list-steps", vars_text=tree.base_vars)
    assert missing.returncode == 1 and "0_gateway_prepare_template_config.sh" in missing.stderr


def test_full_installer_from_platform_chain_leaves_a_removed_gateway_alone(run, tree):
    off = tree.gw_vars.replace('export CONFLUENT_GATEWAY_ENABLED="true"', 'export CONFLUENT_GATEWAY_ENABLED="false"')
    r = run(FULL, "--from-platform-chain", vars_text=off)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "does not deploy it again" in r.stdout and not r.writes


# ---------------------------------------------------------------------------------------------------------------
# 1.0 / 1.1 / 1.2 / x.0
# ---------------------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("mode,first", [("scripts", "02-deployment-cp-gateway.yaml"),
                                        ("operator", "01-gateway-cp-gateway.yaml")])
def test_apply_dry_run_changes_nothing(run, tree, mode, first):
    extra = f'\nexport CONFLUENT_DEPLOY_MODE="{mode}"\n'
    r = run(APPLY, "--dry-run", extra_vars=extra, responses=PRESENT)
    assert r.returncode == 0, r.stdout + r.stderr
    assert first in r.stdout and "[DRY-RUN] secret/confluent-gateway-cp-licenses key licenses.txt (set)" in r.stdout
    assert SECRET not in r.stdout + r.stderr + "\n".join(r.calls)
    assert not r.writes and r.vars == tree.gw_vars + extra


def test_apply_scripts_mode_writes_secret_via_file_and_saves_enabled(run, tree):
    off = tree.gw_vars.replace('export CONFLUENT_GATEWAY_ENABLED="true"', 'export CONFLUENT_GATEWAY_ENABLED="false"')
    r = run(APPLY, "--yes", vars_text=off, extra_vars=SCRIPTS_MODE, responses=PRESENT)
    assert SECRET not in r.stdout + r.stderr + "\n".join(r.calls)
    creates = [c for c in r.writes if c.startswith("oc create secret generic confluent-gateway-cp-licenses")]
    assert creates and "--from-file=licenses.txt=" in creates[0]
    applies = [c for c in r.writes if c.startswith("oc apply -n ")]
    assert [a.rsplit("/", 1)[-1] for a in applies] == ["01-configmap-cp-gateway-config.yaml",
                                                       "02-deployment-cp-gateway.yaml", "03-service-cp-gateway.yaml"]
    assert "oc rollout status deployment/cp-gateway" in " ".join(r.calls)
    assert _exports(_block(r.vars))["CONFLUENT_GATEWAY_ENABLED"] == "true"
    # The fake cluster has no deployment, so the status after the apply reports it missing.
    assert r.returncode == 1 and "MISSING" in r.stdout


def test_apply_trial_makes_no_secret(run):
    r = run(APPLY, "--yes", "--trial", extra_vars=SCRIPTS_MODE, responses=PRESENT)
    assert not [c for c in r.writes if "secret" in c]
    assert "TRIAL mode" in r.stderr


def test_apply_refuses_without_platform_or_config(run, tree):
    r = run(APPLY, "--dry-run", extra_vars=SCRIPTS_MODE)
    assert r.returncode == 1 and "No Kafka cluster" in r.stderr and not r.writes
    r = run(APPLY, "--dry-run", vars_text=tree.base_vars)
    assert r.returncode == 1 and "not configured" in r.stderr and not r.calls


def test_preflight_reports_and_writes_nothing(run):
    r = run(f"{G}/1.0_gateway_preflight.sh", extra_vars=SCRIPTS_MODE, responses=PRESENT + [
        {"tool": "oc", "match": r"get statefulset broker .*containers\[0\]\.image", "stdout": "x/cp-server:8.4.1"}])
    assert r.returncode == 0, r.stdout + r.stderr
    assert "[OK]      CP 8.4.1 (>= 8.4)" in r.stdout and SECRET not in r.stdout + r.stderr
    assert not r.writes
    old = run(f"{G}/1.0_gateway_preflight.sh", extra_vars=SCRIPTS_MODE, responses=PRESENT + [
        {"tool": "oc", "match": r"get statefulset broker .*containers\[0\]\.image", "stdout": "x/cp-server:7.9.0"}])
    assert old.returncode == 1 and "older than 8.4" in old.stdout


def test_status_without_gateway(run, tree):
    r = run(f"{G}/1.2_gateway_status.sh", extra_vars=SCRIPTS_MODE)
    assert r.returncode == 1 and "enabled but not deployed" in r.stderr and not r.writes
    off = tree.gw_vars.replace('export CONFLUENT_GATEWAY_ENABLED="true"', 'export CONFLUENT_GATEWAY_ENABLED="false"')
    assert run(f"{G}/1.2_gateway_status.sh", vars_text=off, extra_vars=SCRIPTS_MODE).returncode == 0


def _status_responses(envs, log_line):
    return [{"tool": "oc", "match": r"get deployment,service,configmap .*-l ", "stdout": "deployment.apps/cp-gateway\n"},
            {"tool": "oc", "match": r"get deployment cp-gateway .*-o name", "stdout": "deployment.apps/cp-gateway\n"},
            {"tool": "oc", "match": r"get deployment cp-gateway .*env\[\*\]", "stdout": envs},
            {"tool": "oc", "match": r"get deployment cp-gateway .*readyReplicas", "stdout": "3"},
            {"tool": "oc", "match": r"get deployment cp-gateway .*spec\.replicas", "stdout": "3"},
            {"tool": "oc", "match": r"^logs deploy/cp-gateway", "stdout": log_line + "\n"}]


@pytest.mark.parametrize("envs,log_line,expect,absent", [
    # 1.1 --trial with a key configured: deployed trial on purpose, no false "re-run 1.1" warning.
    ("GATEWAY_CONFIG_FILE\nGATEWAY_TMP_DIR\n", "Starting Gateway in trial mode",
     "trial (deployed: trial, configured: licensed", "[WARN] the running gateway"),
    ("GATEWAY_CONFIG_FILE\nGATEWAY_LICENSES\n", "Using GATEWAY_LICENSES",
     "licensed (deployed: licensed, configured: licensed", "[INFO] deployed without a license"),
    # Live gateway 1.4.0 trial line (itz-bqahlr 2026-12-16).
    ("GATEWAY_CONFIG_FILE\nGATEWAY_TMP_DIR\n",
     "INFO  <main> io.co.ga.ap.LicenseFeatureResolver - No valid Enterprise license found. Applying trial feature limits. {}",
     "trial (deployed: trial", "[WARN] the running gateway"),
    # Deployment licensed, the pod still runs trial: a rollout is pending.
    ("GATEWAY_CONFIG_FILE\nGATEWAY_LICENSES\n", "Starting Gateway in trial mode",
     "its Deployment says licensed", "[INFO] deployed without a license"),
])
def test_status_license_mode_follows_the_deployment(run, envs, log_line, expect, absent):
    r = run(f"{G}/1.2_gateway_status.sh", extra_vars=SCRIPTS_MODE, responses=_status_responses(envs, log_line))
    assert expect in r.stdout, r.stdout + r.stderr
    assert absent not in r.stdout and SECRET not in r.stdout + r.stderr and not r.writes


def test_remove_dry_run_and_real(run, tree):
    present = [{"tool": "oc", "match": r"get gateways\.platform\.confluent\.io cp-gateway .*-o name",
                "stdout": "gateway.platform.confluent.io/cp-gateway\n"}]
    r = run(REMOVE, "--dry-run", responses=present)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not r.writes and r.vars == tree.gw_vars
    assert "[DRY-RUN] oc delete gateways.platform.confluent.io cp-gateway" in r.stdout
    real = run(REMOVE, "--yes", responses=present)
    assert real.returncode == 0, real.stdout + real.stderr
    sel = "app.kubernetes.io/component=confluent-gateway,app.kubernetes.io/name=cp-gateway"
    assert any(c.startswith("oc delete deployment,service,configmap") and sel in c for c in real.writes)
    assert any(c.startswith("oc delete secret confluent-gateway-cp-licenses") for c in real.writes)
    assert not any("cpc-gateway" in c or " confluent-gateway " in c for c in real.writes)
    assert _exports(_block(real.vars))["CONFLUENT_GATEWAY_ENABLED"] == "false"


# ---------------------------------------------------------------------------------------------------------------
# Platform uninstall hooks: identical without the add-ons, gateway + guarded tier cleanup with them
# ---------------------------------------------------------------------------------------------------------------
def _baseline_copy(tree, path):
    r = subprocess.run(["git", "show", f"{CPC_REF}:{path}"], cwd=REPO, capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip(f"baseline {CPC_REF} not available")
    dest = tree.root / path.replace("x.0_confluent_uninstall.sh", "x.0_confluent_uninstall_baseline.sh")
    dest.write_text(r.stdout)
    dest.chmod(0o755)
    return str(dest.relative_to(tree.root))


def _norm(text):
    return "\n".join(line for line in text.splitlines() if not line.startswith("[TIMER]"))


NS_PRESENT = [{"tool": "oc", "match": r"get (namespace|ns|project) confluent", "stdout": "namespace/confluent\n"}]
TIER_STUB = """
tier_configured() { [[ "${GW_TEST_TIER_ON:-}" == 1 ]]; }
tier_uninstall_cleanup() { print -r -- "STUB tier_uninstall_cleanup $1"; }
"""


@pytest.mark.parametrize("script,args,extra", [
    (X0, ["--dry-run", "--keep-project"], SCRIPTS_MODE),
    (X0, ["--dry-run", "--keep-data", "--keep-project"], SCRIPTS_MODE),
    (X0, ["--dry-run"], SCRIPTS_MODE),
    (X0_OP, ["--dry-run", "--keep-project", "--yes"], ""),
    (X0_OP, ["--dry-run", "--keep-project", "--delete-data", "--yes"], ""),
])
def test_uninstall_identical_without_the_addons(run, tree, script, args, extra):
    base = _baseline_copy(tree, script)
    plain = tree.base_vars + extra + '\nexport DO_FLINK_UNINSTALL="false"\n'
    # The tier stub is present but its add-on is unconfigured: still identical.
    stub = tree.root / "src/helpers/confluent_tiered_storage_helpers.sh"
    stub.write_text(TIER_STUB)
    try:
        cur = run(script, *args, vars_text=plain, responses=NS_PRESENT)
        old = run(base, *args, vars_text=plain, responses=NS_PRESENT)
    finally:
        stub.unlink()
    assert cur.returncode == old.returncode, cur.stdout + cur.stderr
    assert _norm(cur.stdout) == _norm(old.stdout).replace("x.0_confluent_uninstall_baseline.sh",
                                                          "x.0_confluent_uninstall.sh")
    assert cur.calls == old.calls
    if "--keep-project" in args:   # the itemised path ran (where the hooks live)
        assert "project preserved" in cur.stdout or "Keeping namespace" in cur.stdout, cur.stdout


def test_scripts_uninstall_removes_the_cp_gateway_and_guards_tier(run, tree):
    vars_text = tree.gw_vars + SCRIPTS_MODE + '\nexport DO_FLINK_UNINSTALL="false"\nexport GW_TEST_TIER_ON="1"\n'
    stub = tree.root / "src/helpers/confluent_tiered_storage_helpers.sh"
    stub.write_text(TIER_STUB)
    try:
        dry = run(X0, "--dry-run", "--keep-project", vars_text=vars_text, responses=NS_PRESENT)
        keep = run(X0, "--dry-run", "--keep-data", "--keep-project", vars_text=vars_text, responses=NS_PRESENT)
        real = run(X0, "--keep-project", "--yes", vars_text=vars_text, responses=NS_PRESENT)
    finally:
        stub.unlink()
    assert dry.returncode == 0, dry.stdout + dry.stderr
    sel = "app.kubernetes.io/component=confluent-gateway,app.kubernetes.io/name=cp-gateway"
    assert f"[DRY-RUN] oc delete deployment,service,configmap,secret -n" in dry.stdout and sel in dry.stdout
    assert "[DRY-RUN] oc delete secret confluent-gateway-cp-licenses" in dry.stdout
    assert SECRET not in dry.stdout + dry.stderr
    # KEEP_DATA defaults to true in the scripts-mode x.0: the bucket stays unless data is deleted.
    assert "tiered-storage bucket claim and its credentials secret are kept" in keep.stdout
    assert "STUB tier_uninstall_cleanup" not in keep.stdout + dry.stdout
    assert real.returncode == 0, real.stdout + real.stderr


def test_operator_uninstall_removes_the_cp_gateway_cr_and_guards_tier(run, tree):
    vars_text = tree.gw_vars + '\nexport DO_FLINK_UNINSTALL="false"\nexport GW_TEST_TIER_ON="1"\n'
    crd = NS_PRESENT + [{"tool": "oc", "match": r"get crd gateways\.platform\.confluent\.io",
            "stdout": "customresourcedefinition.apiextensions.k8s.io/gateways.platform.confluent.io\n"}]
    stub = tree.root / "src/helpers/confluent_tiered_storage_helpers.sh"
    stub.write_text(TIER_STUB)
    try:
        dry = run(X0_OP, "--dry-run", "--keep-project", "--delete-data", "--yes", vars_text=vars_text, responses=crd)
        keep = run(X0_OP, "--dry-run", "--keep-project", "--yes", vars_text=vars_text, responses=crd)
    finally:
        stub.unlink()
    assert dry.returncode == 0, dry.stdout + dry.stderr
    assert "[DRY-RUN] oc delete gateways.platform.confluent.io cp-gateway -n" in dry.stdout
    assert "[DRY-RUN] oc delete secret confluent-gateway-cp-licenses" in dry.stdout
    assert "[DRY-RUN] tier_uninstall_cleanup" in dry.stdout
    assert "tiered-storage bucket claim and its credentials secret are kept" in keep.stdout
