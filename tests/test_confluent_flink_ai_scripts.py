"""Flink AI add-on scripts (contract .claude/plans/confluent-addons-wave2/README.md section 5).

Every script runs in a temp copy of the repo (scripts/, src/helpers, env_bootstrap.sh; the venv is symlinked) with
the fake oc/helm/curl/confluent of tests/fakes/confluent first on PATH, a temp HOME/TMPDIR/MCM state and a
generated confluent_vars.sh in the copy's configs/. Nothing reaches a cluster or the real configs/.
"""

import json
import os
import re
import shutil
import subprocess
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
FAKE_TOOL = REPO / "tests/fakes/confluent/fake_tool.py"
F = "scripts/install_confluent_platform/install_confluent_platform_flink_addon"
FU = f"{F}/utility_scripts_confluent_flink"
A = f"{F}/flink_ai_addon"
AU = f"{A}/utility_scripts_confluent_flink_ai"
GEN = f"{A}/0_flink_ai_prepare_template_config.sh"
VARS = "configs/confluent_platform_config/confluent_vars.sh"
BEGIN = "# >>> confluent flink ai (added by flink_ai_addon) >>>"
END = "# <<< confluent flink ai (added by flink_ai_addon) <<<"
KEY = "LLM-KEY-abc.123"
WRITE_VERBS = {"apply", "create", "delete", "patch", "label", "annotate", "adm", "secrets", "exec", "rollout",
               "wait", "set", "scale", "replace"}
OVERRIDES = """
# --- test overrides -----------------------------------------------------------
export OC_LOGIN="true"
export FLINK_CMF_STORAGE_CLASS="blk"
export FLINK_STATE_STORAGE_CLASS="fil"
export FLINK_ENVIRONMENT_DELETE_WAIT="20"
export CFO_POLL_INTERVAL="10"
"""
CLI_OK = [{"tool": "confluent", "match": r"^version", "stdout": "Version: v4.74.0\n"},
          {"tool": "helm", "match": r"^version", "stdout": "v3.16.0"}]
SECTION_51 = [
    "FLINK_AI_ENABLED", "FLINK_AI_CHAIN", "FLINK_AI_COMPUTE_POOL", "FLINK_AI_MODELS", "FLINK_AI_MODELS_IMAGE",
    "FLINK_AI_MODEL_REPLICAS", "FLINK_AI_MODEL_CPU_REQUEST", "FLINK_AI_MODEL_CPU_LIMIT", "FLINK_AI_MODEL_MEM_REQUEST",
    "FLINK_AI_MODEL_MEM_LIMIT", "FLINK_AI_MODEL_CACHE_SIZE", "FLINK_AI_MODEL_CACHE_STORAGE_CLASS", "FLINK_AI_FUNCTIONS",
    "FLINK_AI_FUNCTIONS_JAR", "FLINK_AI_FUNCTIONS_JAR_FILE", "FLINK_AI_ARTIFACT_NAME",
    "FLINK_AI_ARTIFACTS_BUCKET_SOURCE", "FLINK_AI_ARTIFACTS_OBC_NAME", "FLINK_AI_ARTIFACTS_S3_BUCKET",
    "FLINK_AI_ARTIFACTS_S3_ENDPOINT", "FLINK_AI_ARTIFACTS_S3_ACCESS_KEY", "FLINK_AI_ARTIFACTS_S3_SECRET_KEY",
    "FLINK_AI_ARTIFACTS_SECRET", "FLINK_AI_COMPILE_WORKERS", "FLINK_AI_NETWORK_POLICY", "FLINK_AI_LLM_ENABLED",
    "FLINK_AI_LLM_ALLOWED_ENDPOINTS", "FLINK_AI_LLM_MODEL_NAME", "FLINK_AI_LLM_ENDPOINT", "FLINK_AI_LLM_MODEL",
    "FLINK_AI_LLM_API_KEY", "FLINK_AI_LLM_SYSTEM_PROMPT",
]
SCRIPTS = sorted(str(p.relative_to(REPO)) for p in (REPO / A).rglob("*.sh"))
BUCKET = '\nexport FLINK_AI_ARTIFACTS_S3_BUCKET="cmf-artifacts-9f8e"\nexport FLINK_AI_ARTIFACTS_S3_ENDPOINT="http://s3.openshift-storage.svc:80"\n'


def _base_env(home):
    return {"HOME": str(home), "PATH": f"{home / 'bin'}:/usr/bin:/bin", "TMPDIR": f"{home / 'tmp'}/",
            "_CP4D_PREP_DONE": "1", "ENV_SETUP_QUIET": "1", "LANG": "en_US.UTF-8", "TZ": "UTC",
            "MCM_STATE_FILE": str(home / "mcm" / "multi_cluster_management.sh"), "PYTHONDONTWRITEBYTECODE": "1"}


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    root = tmp_path_factory.mktemp("flink-ai-repo")
    ignore = shutil.ignore_patterns("__pycache__", "confluent_platform_vars", "flink_vars")
    shutil.copytree(REPO / "scripts", root / "scripts", ignore=ignore, symlinks=True)
    shutil.copytree(REPO / "src/helpers", root / "src/helpers", ignore=ignore)
    for name in ("env_bootstrap.sh", "pyproject.toml"):
        shutil.copy2(REPO / name, root / name)
    (root / ".venv").symlink_to(REPO / ".venv")
    home = tmp_path_factory.mktemp("flink-ai-gen-home")
    (home / "tmp").mkdir()
    env = _base_env(home)
    env["PATH"] = "/usr/bin:/bin"
    for cmd in (["zsh", "scripts/install_confluent_platform/0_confluent_prepare_template_config.sh", "--size", "small",
                 "--cluster-id", "AAAAAAAAAAAAAAAAAAAAAA"],
                ["zsh", f"{F}/0_flink_prepare_template_config.sh", "--size", "small"]):
        subprocess.run(cmd, cwd=root, env=env, check=True, capture_output=True, text=True, timeout=120)
    cfg = root / VARS
    base = cfg.read_text() + OVERRIDES
    cfg.write_text(base)
    r = subprocess.run(["zsh", GEN, "--models", "ttm,flowstate", "--llm-api-key", KEY], cwd=root, env=env,
                       capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    return types.SimpleNamespace(root=root, base_vars=base, ai_vars=cfg.read_text(), gen_home=home, gen_out=r.stdout)


@pytest.fixture
def run(tree, tmp_path):
    home = tmp_path
    (home / "bin").mkdir()
    (home / "tmp").mkdir()
    for name in ("oc", "kubectl", "helm", "curl", "confluent", "podman", "skopeo", "sleep"):
        (home / "bin" / name).symlink_to(FAKE_TOOL)
    log = home / "calls.log"
    cfg = tree.root / VARS
    details = tree.root / "configs/confluent_platform_config/confluent_flink_instance_details.sh"

    def _run(script, *args, vars_text=None, extra_vars="", env=None, responses=None, stdin=""):
        cfg.write_text((tree.ai_vars if vars_text is None else vars_text) + extra_vars)
        if log.exists():
            log.unlink()
        full = _base_env(home)
        full["FAKE_LOG"] = str(log)
        if responses is not None:
            path = home / "responses.json"
            path.write_text(json.dumps(responses))
            counts = Path(str(path) + ".counts")
            if counts.exists():
                counts.unlink()
            full["FAKE_RESPONSES"] = str(path)
        full.update(env or {})
        r = subprocess.run(["zsh", script, *args], cwd=tree.root, env=full, capture_output=True, text=True,
                           timeout=180, check=False, input=stdin)
        r.calls = log.read_text().splitlines() if log.exists() else []
        r.writes = [c for c in r.calls if c.split()[0] in ("oc", "kubectl") and len(c.split()) > 1
                    and c.split()[1] in WRITE_VERBS and c.split()[1:3] != ["rollout", "status"]]
        r.vars = cfg.read_text()
        return r

    yield _run
    if details.exists():
        details.unlink()


def _exports(text):
    return dict(re.findall(r'^export ([A-Z0-9_]+)="(.*)"$', text, flags=re.M))


def _block(text):
    return text[text.index(BEGIN):text.index(END) + len(END)]


def _steps(stdout):
    return re.findall(r"^\[INFO\]   \[(?:run |skip|off )\] (\S+)", stdout, flags=re.MULTILINE)


# ---------------------------------------------------------------------------------------------------------------
# Generator
# ---------------------------------------------------------------------------------------------------------------
def test_generator_appends_one_block_with_every_var_once(tree):
    block = _block(tree.ai_vars)
    assert tree.ai_vars.count(BEGIN) == 1 and tree.ai_vars.count(END) == 1
    names = re.findall(r"^export ([A-Z0-9_]+)=", block, flags=re.M)
    assert sorted(names) == sorted(SECTION_51) and len(names) == len(set(names))
    ex = _exports(block)
    assert ex["FLINK_AI_ENABLED"] == "true" and ex["FLINK_AI_MODELS"] == "ttm,flowstate"
    assert ex["FLINK_AI_LLM_API_KEY"] == KEY and ex["FLINK_AI_COMPUTE_POOL"] == "cp-pool-ai"
    assert ex["FLINK_AI_MODEL_CACHE_SIZE"] == "5Gi" and ex["FLINK_AI_LLM_ENABLED"] == "false"
    assert KEY not in tree.gen_out and "(set)" in tree.gen_out
    assert tree.ai_vars.startswith(tree.base_vars.rstrip("\n"))
    assert subprocess.run(["zsh", "-n", str(tree.root / VARS)]).returncode == 0


def test_generator_rerun_flags_rewrite_and_dry_run(run, tree):
    same = run(GEN)
    assert same.returncode == 0 and "nothing changed" in same.stdout and same.vars == tree.ai_vars
    dry = run(GEN, "--llm-endpoint", "http://llm.eval.svc:8080/v1/chat/completions", "--llm-api-key", "NEWKEY",
              "--dry-run")
    assert dry.returncode == 0 and dry.vars == tree.ai_vars
    assert "NEWKEY" not in dry.stdout and KEY not in dry.stdout
    assert "[DRY-RUN] FLINK_AI_LLM_ENABLED: false -> true" in dry.stdout   # an --llm-* value implies --llm
    upd = run(GEN, "--models", "patchtst", "--no-chain")
    assert upd.returncode == 0, upd.stdout + upd.stderr
    ex = _exports(upd.vars)
    assert ex["FLINK_AI_MODELS"] == "patchtst" and ex["FLINK_AI_CHAIN"] == "false"
    assert upd.vars.count(BEGIN) == 1
    # --rewrite resets to defaults but keeps the saved key.
    rw = run(GEN, "--rewrite", vars_text=upd.vars)
    ex = _exports(rw.vars)
    assert ex["FLINK_AI_MODELS"] == "ttm" and ex["FLINK_AI_LLM_API_KEY"] == KEY
    assert "(set) (kept)" in rw.stdout and KEY not in rw.stdout
    bad = run(GEN, "--models", "ttm,gpt")
    assert bad.returncode == 1 and "unknown model 'gpt'" in bad.stderr and bad.vars == tree.ai_vars
    quote = run(GEN, "--llm-system-prompt", 'say "hi"')
    assert quote.returncode == 1 and quote.vars == tree.ai_vars


def test_generator_fresh_dry_run_masks_keys(run, tree):
    r = run(GEN, "--existing-bucket", "--bucket", "b1", "--endpoint", "https://s3.example.com", "--access-key", "AKX",
            "--secret-key", "SKX", "--dry-run", vars_text=tree.base_vars)
    assert r.returncode == 0 and r.vars == tree.base_vars
    assert "AKX" not in r.stdout and "SKX" not in r.stdout
    assert 'export FLINK_AI_ARTIFACTS_S3_ACCESS_KEY="(set)"' in r.stdout
    assert 'export FLINK_AI_ARTIFACTS_BUCKET_SOURCE="existing"' in r.stdout


# ---------------------------------------------------------------------------------------------------------------
# Flink add-on hooks (identity when unconfigured)
# ---------------------------------------------------------------------------------------------------------------
def test_flink_full_installer_ai_step_only_when_configured(run, tree):
    off = run(f"{F}/full_installprocess-confluent_flink.sh", "--list-steps", vars_text=tree.base_vars)
    assert off.returncode == 0 and _steps(off.stdout) == ["operator", "prep", "install", "status", "instance-details"]
    assert "ai" not in off.stdout.split()
    on = run(f"{F}/full_installprocess-confluent_flink.sh", "--list-steps")
    assert _steps(on.stdout) == ["operator", "prep", "install", "status", "instance-details", "ai"]
    assert "[INFO]   [run ] ai" in on.stdout
    nochain = run(f"{F}/full_installprocess-confluent_flink.sh", "--list-steps", extra_vars='\nexport FLINK_AI_CHAIN="false"\n')
    assert "[INFO]   [off ] ai" in nochain.stdout
    scripts = run(f"{F}/full_installprocess-confluent_flink.sh", "--list-steps",
                  extra_vars='\nexport CONFLUENT_DEPLOY_MODE="scripts"\n')
    assert _steps(scripts.stdout) == ["prep", "install", "status", "instance-details", "ai"]


def _helm_line(stdout):
    return next(ln for ln in stdout.splitlines() if "[DRY-RUN] helm upgrade --install" in ln and " cmf " in ln)


def test_flink_1_1_values_file_only_when_enabled_and_ready(run, tree):
    off = run(f"{F}/1.1_flink_install.sh", "--dry-run", vars_text=tree.base_vars)
    assert off.returncode == 0, off.stdout + off.stderr
    assert " -f " not in _helm_line(off.stdout) and "Flink AI" not in off.stdout + off.stderr
    disabled = run(f"{F}/1.1_flink_install.sh", "--dry-run", extra_vars='\nexport FLINK_AI_ENABLED="false"\n' + BUCKET)
    assert _helm_line(disabled.stdout) == _helm_line(off.stdout) and "Flink AI" not in disabled.stdout + disabled.stderr
    nobucket = run(f"{F}/1.1_flink_install.sh", "--dry-run")
    assert nobucket.returncode == 0 and " -f " not in _helm_line(nobucket.stdout)
    assert "artifact bucket is not set up yet" in nobucket.stderr
    on = run(f"{F}/1.1_flink_install.sh", "--dry-run", extra_vars=BUCKET + '\nexport FLINK_AI_LLM_API_KEY="zzz"\n')
    assert on.returncode == 0, on.stdout + on.stderr
    line = _helm_line(on.stdout)
    values = tree.root / F / "flink_vars/rendered/cmf-ai-values.yaml"
    assert line.endswith(f"-f {values}") or f"-f {values}" in line
    assert line.replace(f" -f {values}", "") == _helm_line(off.stdout)
    text = values.read_text()
    assert "s3a://cmf-artifacts-9f8e/cmf" in text and "zzz" not in text and KEY not in text
    assert r"${AWS_ACCESS_KEY_ID}" in text
    assert on.writes == []


def test_flink_1_1_scripts_mode_pins_the_worker_uid(run):
    r = run(f"{F}/1.1_flink_install.sh", "--dry-run", extra_vars=BUCKET + '\nexport CONFLUENT_DEPLOY_MODE="scripts"\n')
    assert r.returncode == 0, r.stdout + r.stderr
    assert "cmf-ai-values.yaml" in _helm_line(r.stdout)


def test_flink_x0_uninstall_ai_cleanup_only_when_configured(run, tree):
    for extra in ("", '\nexport CONFLUENT_DEPLOY_MODE="scripts"\n'):
        off = run(f"{FU}/x.0_flink_uninstall.sh", "--keep-project", "--dry-run", vars_text=tree.base_vars + extra)
        assert off.returncode == 0, off.stdout + off.stderr
        assert "flink-ai" not in off.stdout and "Flink AI" not in off.stdout
        on = run(f"{FU}/x.0_flink_uninstall.sh", "--keep-project", "--dry-run", extra_vars=extra)
        assert on.returncode == 0, on.stdout + on.stderr
        assert "Flink AI: removing the model servers" in on.stdout
        assert "oc delete objectbucketclaim cmf-artifacts -n confluent-flink --ignore-not-found" in on.stdout
        assert on.writes == []
        keep = run(f"{FU}/x.0_flink_uninstall.sh", "--keep-project", "--keep-data", "--dry-run", extra_vars=extra)
        assert "objectbucketclaim" not in keep.stdout and "flink-ai-model --ignore-not-found" in keep.stdout


# ---------------------------------------------------------------------------------------------------------------
# flink_ai_addon scripts
# ---------------------------------------------------------------------------------------------------------------
HELP_FLAGS = {
    "0_flink_ai_prepare_template_config.sh": ["--models", "--llm-endpoint", "--llm-api-key", "--existing-bucket",
                                              "--rewrite", "--dry-run", "--target-cluster", "--no-chain"],
    "1.0_flink_ai_preflight.sh": ["AVX2", "Exit status"],
    "1.1_flink_ai_enable.sh": ["--dry-run", "--yes", "--skip-models", "--skip-functions", "--test",
                               "--from-flink-chain"],
    "1.2_flink_ai_status.sh": ["Exit status"],
    "1.3_flink_ai_get_instance_details.sh": ["confluent_flink_instance_details.sh"],
    "full_installprocess-confluent_flink_ai.sh": ["--from-flink-chain", "--list-steps"],
    "x.0_flink_ai_disable.sh": ["--keep-pool", "--delete-bucket", "--yes", "--dry-run"],
    "x.1_flink_ai_llm_model.sh": ["--create", "--delete", "--list", "--test", "--api-key-file", "--api-key-env"],
}


@pytest.mark.parametrize("script", sorted(HELP_FLAGS))
def test_help(run, script):
    path = next(s for s in SCRIPTS if s.endswith("/" + script))
    r = run(path, "--help")
    assert r.returncode == 0, r.stdout + r.stderr
    for flag in HELP_FLAGS[script]:
        assert flag in r.stdout, (script, flag)
    assert r.writes == []


def test_ai_full_installer_steps_and_unconfigured(run, tree):
    r = run(f"{A}/full_installprocess-confluent_flink_ai.sh", "--list-steps")
    assert r.returncode == 0, r.stdout + r.stderr
    assert _steps(r.stdout) == ["preflight", "enable", "status", "instance-details"]
    off = run(f"{A}/full_installprocess-confluent_flink_ai.sh", "--list-steps", vars_text=tree.base_vars)
    assert off.returncode == 1 and "FLINK_AI_ENABLED is not set" in off.stderr


def test_ai_full_installer_chain_leaves_a_disabled_addon_alone(run):
    r = run(f"{A}/full_installprocess-confluent_flink_ai.sh", "--from-flink-chain",
            extra_vars='\nexport FLINK_AI_ENABLED="false"\n')
    assert r.returncode == 0, r.stdout + r.stderr
    assert "the Flink chain does not enable it again" in r.stdout
    assert r.writes == []


def test_preflight_blocked_without_cmf(run):
    r = run(f"{A}/1.0_flink_ai_preflight.sh", responses=CLI_OK)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "No CMF Deployment" in r.stderr and r.writes == []


def test_preflight_passes_with_cmf(run):
    responses = [{"tool": "oc", "match": r"get deployment confluent-manager-for-apache-flink .*-o name",
                  "stdout": "deployment.apps/confluent-manager-for-apache-flink\n"},
                 {"tool": "oc", "match": r"jsonpath=\{\.spec\.template\.spec\.containers\[0\]\.image\}",
                  "stdout": "confluentinc/cp-cmf:2.5.1"},
                 {"tool": "oc", "match": r"installedCSV", "stdout": "cp-fko.v1.16.1-cp2"},
                 {"tool": "oc", "match": r"cpu-cpuid.AVX2", "stdout": "node/w1\nnode/w2\n"},
                 {"tool": "oc", "match": r"noobaa", "stdout": "Ready"},
                 {"tool": "confluent", "match": r"^version", "stdout": "Version: v4.84.0\n"}]
    r = run(f"{A}/1.0_flink_ai_preflight.sh", responses=responses)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "[OK] CMF 2.5.1" in r.stdout and "[OK] cp-fko.v1.16.1-cp2" in r.stdout
    assert "2 node(s) labelled AVX2" in r.stdout and "[OK] NooBaa Ready." in r.stdout
    assert r.writes == []


def test_enable_dry_run_changes_nothing(run, tree):
    r = run(f"{A}/1.1_flink_ai_enable.sh", "--dry-run", responses=CLI_OK)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.vars == tree.ai_vars and r.writes == []
    out = r.stdout
    for n in range(1, 9):
        assert f"[{n}/8]" in out
    assert '[DRY-RUN] save FLINK_AI_ENABLED="true"' in out
    assert "ObjectBucketClaim cmf-artifacts" in out
    assert "../1.1_flink_install.sh --skip-operator --no-status --dry-run" in out
    assert "flink-ai-model-ttm" in out and "flink-ai-model-flowstate" in out
    assert "[DRY-RUN] confluent flink statement create flink-ai-fn-ai-forecast" in out
    assert "USING JAR 'cmf://cp-env/ai-functions.jar'" in out
    assert KEY not in out + r.stderr
    assert not any(c.startswith(("helm upgrade", "helm install")) for c in r.calls)
    assert not any(c.startswith("curl") and "-X" in c for c in r.calls)


def test_enable_refuses_bad_settings(run, tree):
    r = run(f"{A}/1.1_flink_ai_enable.sh", "--dry-run", extra_vars='\nexport FLINK_AI_MODELS="gpt"\n')
    assert r.returncode == 1 and "unknown model 'gpt'" in r.stderr and r.writes == []


def test_disable_dry_run_changes_nothing(run, tree):
    r = run(f"{AU}/x.0_flink_ai_disable.sh", "--dry-run", "--delete-bucket", responses=CLI_OK)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.vars == tree.ai_vars and r.writes == []
    assert "DROP FUNCTION IF EXISTS AI_FORECAST" in r.stdout
    assert '[DRY-RUN] save FLINK_AI_ENABLED="false"' in r.stdout
    assert "[NOTE] The dry run saved nothing" in r.stdout
    assert "oc delete pvc -n confluent-flink -l app.kubernetes.io/component=flink-ai-model" in r.stdout
    assert "ObjectBucketClaim" in r.stdout or "objectbucketclaim" in r.stdout


def test_llm_model_create_dry_run_never_shows_the_key(run, tree):
    r = run(f"{AU}/x.1_flink_ai_llm_model.sh", "--create", "llm", "--endpoint",
            "http://llm.eval.svc:8080/v1/chat/completions", "--model", "qwen", "--dry-run", responses=CLI_OK)
    assert r.returncode == 0, r.stdout + r.stderr
    assert KEY not in r.stdout + r.stderr
    assert '[DRY-RUN] save FLINK_AI_LLM_ALLOWED_ENDPOINTS="http://llm.eval.svc:8080/v1"' in r.stdout
    assert "CREATE MODEL `llm` INPUT (prompt STRING) OUTPUT (response STRING)" in r.stdout
    assert "'credentials-secret-id'='llm-credentials'" in r.stdout and r.vars == tree.ai_vars and r.writes == []
    nokey = run(f"{AU}/x.1_flink_ai_llm_model.sh", "--create", "llm", "--endpoint",
                "http://llm.eval.svc:8080/v1/chat/completions", "--model", "qwen", "--dry-run",
                "--api-key-env", "NOPE_KEY")
    assert nokey.returncode == 1 and "No API key" in nokey.stderr
    bad = run(f"{AU}/x.1_flink_ai_llm_model.sh", "--create", "llm", "--endpoint", "http://h/v1", "--model", "m",
              "--dry-run")
    assert bad.returncode == 1 and "chat/completions" in bad.stderr
    off = run(f"{AU}/x.1_flink_ai_llm_model.sh", "--create", "llm", "--endpoint",
              "http://llm.eval.svc:8080/v1/chat/completions", "--model", "qwen", "--dry-run",
              extra_vars='\nexport FLINK_AI_ENABLED="false"\n', responses=CLI_OK)
    assert off.returncode == 1 and "[BLOCKED] Flink AI is not enabled" in off.stderr
    assert "save FLINK_AI_LLM" not in off.stdout and off.writes == []


def test_status_when_not_enabled(run):
    r = run(f"{A}/1.2_flink_ai_status.sh", extra_vars='\nexport FLINK_AI_ENABLED="false"\n')
    assert r.returncode == 0 and "not enabled" in r.stdout and r.writes == []


@pytest.mark.parametrize("script", SCRIPTS + [f"{F}/1.1_flink_install.sh", f"{F}/full_installprocess-confluent_flink.sh",
                                              f"{FU}/x.0_flink_uninstall.sh", f"{FU}/operator/x.0_flink_uninstall.sh",
                                              "src/helpers/confluent_flink_ai_helpers.sh"])
def test_scripts_parse(script):
    assert subprocess.run(["zsh", "-n", str(REPO / script)]).returncode == 0
    if "/flink_ai_addon/" in script and not script.endswith("_lib.sh"):
        assert os.access(REPO / script, os.X_OK), script
