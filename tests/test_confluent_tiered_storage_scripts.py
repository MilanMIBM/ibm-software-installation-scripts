"""Confluent Tiered Storage add-on folder (.claude/plans/confluent-addons-wave2/README.md §2.3).

Every script runs in a temp copy of the repo (scripts/, src/helpers, env_bootstrap.sh; the venv is symlinked) with
the fake oc/helm of tests/fakes/confluent first on PATH, a temp HOME/TMPDIR/MCM state and a generated
confluent_vars.sh in the copy's configs/. Nothing reaches a cluster or the real configs/.
"""

import base64
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src/helpers"))
import confluent_tiered_storage as tier  # noqa: E402
FAKE_TOOL = REPO / "tests/fakes/confluent/fake_tool.py"
P = "scripts/install_confluent_platform/install_confluent_tiered_storage_addon"
U = f"{P}/utility_scripts_confluent_tiered_storage"
GEN = f"{P}/0_tier_prepare_template_config.sh"
FULL = f"{P}/full_installprocess-confluent_tiered_storage.sh"
VARS = "configs/confluent_platform_config/confluent_vars.sh"
BEGIN = "# >>> confluent tiered storage (added by install_confluent_tiered_storage_addon) >>>"
END = "# <<< confluent tiered storage (added by install_confluent_tiered_storage_addon) <<<"
SECRET = "confluent-tier-s3-credentials"
AK, SK = "AKIA-TIER-SECRET-111", "SK-TIER-SECRET-222"
WRITE_VERBS = {"apply", "create", "delete", "patch", "label", "annotate", "adm", "secrets", "rollout",
               "wait", "set", "scale", "replace"}
OVERRIDES = """
# --- test overrides -----------------------------------------------------------
export OC_LOGIN="true"
export CFO_POLL_INTERVAL="1"
"""
SECTION_VARS = [
    "CONFLUENT_TIER_ENABLED", "CONFLUENT_TIER_CHAIN", "CONFLUENT_TIER_BUCKET_SOURCE", "CONFLUENT_TIER_OBC_NAME",
    "CONFLUENT_TIER_OBC_STORAGE_CLASS", "CONFLUENT_TIER_S3_BUCKET", "CONFLUENT_TIER_S3_ENDPOINT",
    "CONFLUENT_TIER_S3_REGION", "CONFLUENT_TIER_S3_PREFIX", "CONFLUENT_TIER_S3_FORCE_PATH_STYLE",
    "CONFLUENT_TIER_S3_SSE_ALGORITHM", "CONFLUENT_TIER_S3_ACCESS_KEY", "CONFLUENT_TIER_S3_SECRET_KEY",
    "CONFLUENT_TIER_CREDENTIALS_SECRET", "CONFLUENT_TIER_ENABLE_DEFAULT", "CONFLUENT_TIER_HOTSET_MS",
    "CONFLUENT_TIER_METADATA_RF",
]
SCRIPTS = sorted(str(p.relative_to(REPO)) for p in (REPO / P).rglob("*.sh"))
HELP_FLAGS = {
    "0_tier_prepare_template_config.sh": ["--existing-bucket", "--bucket", "--endpoint", "--region", "--access-key",
                                          "--secret-key", "--pause", "--resume", "--no-chain", "--rewrite",
                                          "--dry-run", "--target-cluster"],
    "1.0_tier_preflight.sh": ["--help", "Exit status"],
    "1.1_tier_bucket.sh": ["--dry-run", "--timeout", "--from-platform-chain"],
    "1.2_tier_enable.sh": ["--dry-run", "--yes", "--skip-platform", "--from-platform-chain"],
    "1.3_tier_status.sh": ["--verify", "--keep-topic", "Exit status"],
    "1.4_tier_get_instance_details.sh": ["--help", "confluent_instance_details.sh"],
    "full_installprocess-confluent_tiered_storage.sh": ["--from-platform-chain", "--list-steps", "--skip"],
    "x.0_tier_disable.sh": ["--pause", "--remove", "--delete-bucket", "--dry-run", "--yes", "--force"],
    "x.1_tier_topic.sh": ["--list", "--enable", "--disable", "--hotset-ms", "--dry-run"],
}
SC = [{"match": r"get storageclass openshift-storage\.noobaa\.io", "stdout": "storageclass/openshift-storage.noobaa.io\n"}]
NOOBAA = [{"match": r"get noobaas\.noobaa\.io noobaa", "stdout": "Ready"}]
BOUND = [{"match": r"get objectbucketclaims\.objectbucket\.io \S+ -n \S+ -o jsonpath", "stdout": "Bound"}]
OBC_CM = [{"match": r"get configmap confluent-tiered-storage .*BUCKET_NAME", "stdout": "confluent-tiered-storage-abc12"},
          {"match": r"get configmap confluent-tiered-storage .*BUCKET_HOST", "stdout": "s3.openshift-storage.svc"},
          {"match": r"get configmap confluent-tiered-storage .*BUCKET_PORT", "stdout": "443"},
          {"match": r"get configmap confluent-tiered-storage .*BUCKET_REGION", "stdout": ""}]
OBC_SECRET = [
    {"match": r"get secret confluent-tiered-storage .*AWS_ACCESS_KEY_ID",
     "stdout": base64.b64encode(AK.encode()).decode()},
    {"match": r"get secret confluent-tiered-storage .*AWS_SECRET_ACCESS_KEY",
     "stdout": base64.b64encode(SK.encode()).decode()}]
SECRET_PRESENT = [{"match": rf"get secret {SECRET} -n \S+ -o name", "stdout": f"secret/{SECRET}\n"}]


def _base_env(home):
    return {"HOME": str(home), "PATH": f"{home / 'bin'}:/usr/bin:/bin", "TMPDIR": f"{home / 'tmp'}/",
            "_CP4D_PREP_DONE": "1", "ENV_SETUP_QUIET": "1", "LANG": "en_US.UTF-8", "TZ": "UTC",
            "MCM_STATE_FILE": str(home / "mcm" / "multi_cluster_management.sh"), "PYTHONDONTWRITEBYTECODE": "1"}


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    root = tmp_path_factory.mktemp("tier-repo")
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
    home = tmp_path_factory.mktemp("tier-gen-home")
    (home / "tmp").mkdir()
    env = _base_env(home)
    env["PATH"] = "/usr/bin:/bin"
    subprocess.run(["zsh", "scripts/install_confluent_platform/0_confluent_prepare_template_config.sh", "--size",
                    "small", "--cluster-id", "AAAAAAAAAAAAAAAAAAAAAA"], cwd=root, env=env, check=True,
                   capture_output=True, text=True, timeout=120)
    cfg = root / VARS
    base = cfg.read_text() + OVERRIDES
    cfg.write_text(base)
    r = subprocess.run(["zsh", GEN], cwd=root, env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stdout + r.stderr
    return types.SimpleNamespace(root=root, base_vars=base, tier_vars=cfg.read_text())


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
        cfg.write_text((tree.tier_vars if vars_text is None else vars_text) + extra_vars)
        if log.exists():
            log.unlink()
        full = _base_env(home)
        full["FAKE_LOG"] = str(log)
        path = home / "responses.json"
        path.write_text(json.dumps(responses or []))
        (home / "responses.json.counts").unlink(missing_ok=True)
        full["FAKE_RESPONSES"] = str(path)
        full.update(env or {})
        r = subprocess.run(["zsh", script, *args], cwd=tree.root, env=full, capture_output=True, text=True,
                           timeout=120, check=False, input=stdin if stdin is not None else "")
        r.calls = log.read_text().splitlines() if log.exists() else []
        r.writes = [c for c in r.calls if c.split()[0] in ("oc", "kubectl") and len(c.split()) > 1
                    and c.split()[1] in WRITE_VERBS and c.split()[1:3] != ["rollout", "status"]
                    and "--dry-run=client" not in c and "--local" not in c]
        r.vars = cfg.read_text()
        return r

    yield _run
    if details.exists():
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
    if not path.name.endswith("_lib.sh"):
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
# 0_tier_prepare_template_config.sh
# ---------------------------------------------------------------------------------------------------------------
def test_generator_defaults_block(tree):
    text = tree.tier_vars
    assert text.count(BEGIN) == 1 and text.startswith(tree.base_vars.rstrip("\n"))
    values = _exports(_block(text))
    assert list(values) == SECTION_VARS
    assert values["CONFLUENT_TIER_ENABLED"] == "true" and values["CONFLUENT_TIER_BUCKET_SOURCE"] == "obc"
    assert values["CONFLUENT_TIER_S3_REGION"] == "us-east-1" and values["CONFLUENT_TIER_S3_SSE_ALGORITHM"] == "none"
    assert values["CONFLUENT_TIER_CREDENTIALS_SECRET"] == SECRET and values["CONFLUENT_TIER_HOTSET_MS"] == "86400000"
    assert values["CONFLUENT_TIER_S3_ACCESS_KEY"] == "" and values["CONFLUENT_TIER_METADATA_RF"] == ""


def test_generator_existing_bucket_keys_never_echoed(tree, run):
    cfg = tree.root / VARS
    r = run(GEN, "--existing-bucket", "--bucket", "my-bucket", "--endpoint", "https://minio.example:9000",
            "--access-key", AK, "--secret-key", SK, vars_text=tree.base_vars)
    assert r.returncode == 0, r.stdout + r.stderr
    assert AK not in r.stdout + r.stderr and SK not in r.stdout + r.stderr and "(set)" in r.stdout
    values = _exports(_block(r.vars))
    assert values["CONFLUENT_TIER_BUCKET_SOURCE"] == "existing" and values["CONFLUENT_TIER_S3_ACCESS_KEY"] == AK
    assert values["CONFLUENT_TIER_S3_SECRET_KEY"] == SK and values["CONFLUENT_TIER_S3_BUCKET"] == "my-bucket"
    assert subprocess.run(["zsh", "-n", str(cfg)]).returncode == 0
    # --rewrite keeps the keys, flags in place change single values
    rw = run(GEN, "--rewrite", "--pause", vars_text=r.vars)
    assert rw.returncode == 0 and "(kept)" in rw.stdout and AK not in rw.stdout + rw.stderr
    v2 = _exports(_block(rw.vars))
    assert v2["CONFLUENT_TIER_S3_ACCESS_KEY"] == AK and v2["CONFLUENT_TIER_ENABLE_DEFAULT"] == "false"
    assert v2["CONFLUENT_TIER_BUCKET_SOURCE"] == "obc"
    up = run(GEN, "--secret-key", "NEW-SK-999", vars_text=rw.vars)
    assert up.returncode == 0 and "NEW-SK-999" not in up.stdout + up.stderr
    assert _exports(_block(up.vars))["CONFLUENT_TIER_S3_SECRET_KEY"] == "NEW-SK-999"
    dry = run(GEN, "--access-key", AK, "--dry-run", vars_text=tree.base_vars)
    assert dry.returncode == 0 and dry.vars == tree.base_vars and AK not in dry.stdout
    assert 'CONFLUENT_TIER_S3_ACCESS_KEY="(set)"' in dry.stdout


def test_generator_rerun_and_bad_values(tree, run):
    again = run(GEN)
    assert again.returncode == 0 and again.vars == tree.tier_vars and "nothing changed" in again.stdout
    upd = run(GEN, "--hotset-ms", "3600000", "--no-chain")
    assert upd.returncode == 0
    values = _exports(_block(upd.vars))
    assert values["CONFLUENT_TIER_HOTSET_MS"] == "3600000" and values["CONFLUENT_TIER_CHAIN"] == "false"
    for args in (["--sse", "rot13"], ["--hotset-ms", "x"], ["--metadata-rf", "0"], ["--endpoint", "s3.example"],
                 ["--obc-name", "Bad_Name"], ["--prefix", 'a"b']):
        r = run(GEN, *args)
        assert r.returncode == 1, (args, r.stdout, r.stderr)
        assert r.vars == tree.tier_vars


def test_generator_keeps_file_mode(tree, run):
    cfg = tree.root / VARS
    cfg.write_text(tree.base_vars)
    os.chmod(cfg, 0o640)
    r = run(GEN, vars_text=tree.base_vars)
    assert r.returncode == 0 and stat.S_IMODE(cfg.stat().st_mode) == 0o640
    os.chmod(cfg, 0o600)


# ---------------------------------------------------------------------------------------------------------------
# preflight, bucket, enable, status, details
# ---------------------------------------------------------------------------------------------------------------
def test_preflight_blocked_without_noobaa_and_ok_with_it(run):
    r = run(f"{P}/1.0_tier_preflight.sh")
    assert r.returncode == 2, r.stdout + r.stderr
    assert "[BLOCKED] StorageClass openshift-storage.noobaa.io not found" in r.stdout
    assert not r.writes
    kafka = [{"match": r"get kafkas\.platform\.confluent\.io kafka -n confluent -o name", "stdout": "kafka/kafka\n"}]
    ok = run(f"{P}/1.0_tier_preflight.sh", responses=SC + NOOBAA + kafka)
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "[OK]      NooBaa (openshift-storage/noobaa) Ready" in ok.stdout
    assert "not on Confluent's certified object-store list" in ok.stdout
    assert not ok.writes


def test_preflight_reports_unconfigured(run, tree):
    r = run(f"{P}/1.0_tier_preflight.sh", vars_text=tree.base_vars)
    assert r.returncode == 1 and "0_tier_prepare_template_config.sh" in r.stderr


def test_bucket_obc_persists_and_builds_the_secret(run):
    r = run(f"{P}/1.1_tier_bucket.sh", responses=SC + BOUND + OBC_CM + OBC_SECRET)
    assert r.returncode == 0, r.stdout + r.stderr
    values = _exports(_block(r.vars))
    assert values["CONFLUENT_TIER_S3_BUCKET"] == "confluent-tiered-storage-abc12"
    assert values["CONFLUENT_TIER_S3_ENDPOINT"] == "http://s3.openshift-storage.svc:80"
    assert values["CONFLUENT_TIER_S3_REGION"] == "us-east-1"
    log = "\n".join(r.calls)
    assert AK not in log + r.stdout + r.stderr and SK not in log + r.stdout + r.stderr
    assert any(c.startswith("oc apply -f -") for c in r.calls)       # the OBC
    assert any(c.startswith(f"oc create secret generic {SECRET}") for c in r.calls)


def test_bucket_dry_run_and_chain_noop(run, tree):
    r = run(f"{P}/1.1_tier_bucket.sh", "--dry-run", responses=SC)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "[DRY-RUN] oc apply ObjectBucketClaim confluent-tiered-storage" in r.stdout
    assert not r.writes and r.vars == tree.tier_vars
    off = tree.tier_vars.replace('export CONFLUENT_TIER_ENABLED="true"', 'export CONFLUENT_TIER_ENABLED="false"')
    c = run(f"{P}/1.1_tier_bucket.sh", "--from-platform-chain", vars_text=off)
    assert c.returncode == 0 and "prepares no bucket" in c.stdout and not c.calls
    b = run(f"{P}/1.1_tier_bucket.sh")
    assert b.returncode == 2 and "[BLOCKED]" in b.stderr and not b.writes


def test_bucket_existing_source(run, tree):
    extra = (f'\nexport CONFLUENT_TIER_BUCKET_SOURCE="existing"\nexport CONFLUENT_TIER_S3_BUCKET="my-bucket"\n'
             f'export CONFLUENT_TIER_S3_ACCESS_KEY="{AK}"\nexport CONFLUENT_TIER_S3_SECRET_KEY="{SK}"\n')
    r = run(f"{P}/1.1_tier_bucket.sh", extra_vars=extra)
    assert r.returncode == 0, r.stdout + r.stderr
    assert not [c for c in r.calls if "objectbucketclaims" in c or "storageclass" in c]
    assert AK not in "\n".join(r.calls) + r.stdout + r.stderr
    miss = run(f"{P}/1.1_tier_bucket.sh", extra_vars=extra.replace(f'"{SK}"', '""'))
    assert miss.returncode == 1 and "CONFLUENT_TIER_S3_SECRET_KEY" in miss.stderr and not miss.writes


def test_enable_refuses_without_secret_and_skip_platform(run, tree):
    filled = tree.tier_vars.replace('export CONFLUENT_TIER_S3_BUCKET=""', 'export CONFLUENT_TIER_S3_BUCKET="tb-1"')
    r = run(f"{P}/1.2_tier_enable.sh", "--yes", vars_text=filled)
    assert r.returncode == 1 and f"secret {SECRET} missing" in r.stderr and not r.writes
    s = run(f"{P}/1.2_tier_enable.sh", "--yes", "--skip-platform", vars_text=filled, responses=SECRET_PRESENT)
    assert s.returncode == 0, s.stdout + s.stderr
    assert "Skipped: --skip-platform" in s.stdout and not s.writes
    d = run(f"{P}/1.2_tier_enable.sh", "--dry-run", vars_text=filled, responses=SECRET_PRESENT,
            extra_vars='\nexport CONFLUENT_DEPLOY_MODE="scripts"\n')
    assert d.returncode == 0, d.stdout + d.stderr
    assert "scripts-mode 1.1 has no --dry-run" in d.stdout and not d.writes



def test_enable_dry_run_before_bucket_and_planned_settings(run, tree):
    filled = tree.tier_vars.replace('export CONFLUENT_TIER_S3_BUCKET=""', 'export CONFLUENT_TIER_S3_BUCKET="tb-1"')
    off = filled.replace('export CONFLUENT_TIER_ENABLED="true"', 'export CONFLUENT_TIER_ENABLED="false"')
    d = run(f"{P}/1.2_tier_enable.sh", "--dry-run", vars_text=off)
    assert d.returncode == 0, d.stdout + d.stderr
    assert f"secret {SECRET} does not exist yet - a real run stops here" in d.stderr
    assert "planned broker settings" in d.stdout and "    confluent.tier.feature=true" in d.stdout
    assert "reloads the saved vars file, where CONFLUENT_TIER_ENABLED is not yet true" in d.stdout
    assert not d.writes and 'export CONFLUENT_TIER_ENABLED="false"' in d.vars
    saved = run(f"{P}/1.2_tier_enable.sh", "--dry-run", vars_text=filled, responses=SECRET_PRESENT)
    assert saved.returncode == 0, saved.stdout + saved.stderr
    assert "does not exist yet" not in saved.stderr and "not yet true" not in saved.stdout


def test_status_effective_config_probes(run, tree):
    filled = tree.tier_vars.replace('export CONFLUENT_TIER_S3_BUCKET=""', 'export CONFLUENT_TIER_S3_BUCKET="tb-1"')
    named = run(f"{P}/1.3_tier_status.sh", vars_text=filled, responses=[
        {"match": r"exec kafka-0 .* kafka-configs .*--entity-type brokers --all --entity-name 0",
         "stdout": "All configs for broker 0 are:\n  confluent.tier.feature=true sensitive=false synonyms={}\n"}])
    assert "effective (kafka-configs (named 0)):" in named.stdout, named.stdout + named.stderr
    assert re.search(r"confluent\.tier\.feature\s+true$", named.stdout, flags=re.M)
    assert not named.writes
    dead = [{"match": r"exec kafka-0 .* kafka-configs .*--entity-type brokers", "rc": 1},
            {"match": r"exec kafka-0 .* sh -c test -r", "rc": 1}]
    inc = run(f"{P}/1.3_tier_status.sh", vars_text=filled, responses=dead)
    assert "effective broker config could not be read" in inc.stderr, inc.stdout + inc.stderr
    assert "not in the Kafka CR and the effective config could not be read" in inc.stdout
    assert "not checked (topic list unavailable)" in inc.stdout and "MISSING (the brokers" not in inc.stdout
    lines = tier.server_overrides(_exports(filled))
    assert lines
    spec = [{"match": r"get kafkas\.platform\.confluent\.io kafka .*configOverrides\.server",
             "stdout": json.dumps(lines)},
            {"match": r"get kafkas\.platform\.confluent\.io kafka .*mountedSecrets", "stdout": SECRET}]
    ok = run(f"{P}/1.3_tier_status.sh", vars_text=filled, responses=dead + spec)
    assert "true in the Kafka CR (effective config inconclusive)" in ok.stdout, ok.stdout + ok.stderr
    assert "NOT true on" not in ok.stdout and "could not be read - run" not in ok.stdout

def test_status_reports_missing_pieces(run):
    r = run(f"{P}/1.3_tier_status.sh")
    assert r.returncode == 1, r.stdout + r.stderr
    assert "MISSING (confluent-tiered-storage) - run 1.1_tier_bucket.sh" in r.stdout
    assert f"MISSING ({SECRET})" in r.stdout
    assert not r.writes


def test_status_verify_needs_enabled(run, tree):
    off = tree.tier_vars.replace('export CONFLUENT_TIER_ENABLED="true"', 'export CONFLUENT_TIER_ENABLED="false"')
    r = run(f"{P}/1.3_tier_status.sh", "--verify", vars_text=off)
    assert r.returncode == 1 and "skipped - CONFLUENT_TIER_ENABLED is not true" in r.stdout
    assert not [c for c in r.calls if "kafka-topics" in c and "--create" in c]


TID = "AbCdEfGhIjKlMnOpQrStUv"
VERIFY_BASE = [
    {"match": r"exec kafka-0 .* kafka-topics .*--describe --topic tier-verify",
     "stdout": f"Topic: tier-verify\tTopicId: {TID}\tPartitionCount: 1\tReplicationFactor: 3\n"},
    {"match": r"exec kafka-0 .* sh -c kafka-console-consumer", "stdout": "5000\n"},
]
UPLOAD = "[2026-12-16 10:00:00,000] INFO Finalized TierSegmentUploadComplete(topicIdPartition={}:tier-verify-0, tierEpoch=0) (kafka.tier)\n"


def _verify_args():
    return ("--verify", "--verify-timeout", "3", "--records", "5000")


def test_status_verify_waits_for_the_upload_log_line(run):
    logs = [{"match": r"logs kafka-\d .*-n confluent", "stdout": UPLOAD.format(TID)}]
    r = run(f"{P}/1.3_tier_status.sh", *_verify_args(), responses=VERIFY_BASE + logs)
    assert "segment upload(s) of tier-verify finalized in the bucket" in r.stdout
    assert "[OK] read back 5000/5000 records" in r.stdout and re.search(r"verify\s+PASSED", r.stdout)
    assert [c for c in r.calls if "kafka-console-consumer" in c]


def test_status_verify_errors_without_upload_line_or_size_drop(run):
    r = run(f"{P}/1.3_tier_status.sh", *_verify_args(), responses=VERIFY_BASE)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "were not moved to the bucket within 3s" in r.stderr and re.search(r"verify\s+FAILED", r.stdout)
    assert not [c for c in r.calls if "kafka-console-consumer" in c]


def test_status_verify_ignores_another_topic_id(run):
    logs = [{"match": r"logs kafka-\d .*-n confluent", "stdout": UPLOAD.format("ZzOtherTopicId000000000")}]
    r = run(f"{P}/1.3_tier_status.sh", *_verify_args(), responses=VERIFY_BASE + logs)
    assert r.returncode == 1, r.stdout + r.stderr
    assert "finalized in the bucket" not in r.stdout and "were not moved to the bucket" in r.stderr
    assert not [c for c in r.calls if "kafka-console-consumer" in c]


def _backingstore(mem=None, name="noobaa-default-backing-store"):
    pv = {"numVolumes": 1, "resources": {"requests": {"storage": "50Gi"}}}
    if mem:
        pv["resources"]["limits"] = {"memory": mem}
    doc = {"items": [{"metadata": {"name": name}, "spec": {"type": "pv-pool", "pvPool": pv}},
                     {"metadata": {"name": "s3-store"}, "spec": {"type": "aws-s3"}}]}
    return [{"match": r"get backingstore -n openshift-storage -o json", "stdout": json.dumps(doc)}]


def test_preflight_warns_on_small_noobaa_backing_store_memory(run):
    kafka = [{"match": r"get kafkas\.platform\.confluent\.io kafka -n confluent -o name", "stdout": "kafka/kafka\n"}]
    for mem in (None, "512Mi"):
        r = run(f"{P}/1.0_tier_preflight.sh", responses=SC + NOOBAA + kafka + _backingstore(mem))
        assert r.returncode == 0, r.stdout + r.stderr
        assert "[WARN]    NooBaa backing store noobaa-default-backing-store (pv-pool) has a" in r.stdout
        assert "409 InvalidBucketState" in r.stdout and "s3-store" not in r.stdout
        assert ("oc patch backingstore noobaa-default-backing-store -n openshift-storage --type merge -p "
                "'{\"spec\":{\"pvPool\":{\"resources\":{\"requests\":{\"memory\":\"2Gi\"},"
                "\"limits\":{\"memory\":\"2Gi\"}}}}}'") in r.stdout
        assert not r.writes


def test_preflight_no_backing_store_warning_at_2gi_and_oomkilled_pod_warns(run):
    kafka = [{"match": r"get kafkas\.platform\.confluent\.io kafka -n confluent -o name", "stdout": "kafka/kafka\n"}]
    ok = run(f"{P}/1.0_tier_preflight.sh", responses=SC + NOOBAA + kafka + _backingstore("2Gi"))
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert "NooBaa backing store noobaa-default-backing-store (pv-pool) memory limit 2Gi" in ok.stdout
    assert "OOM-kill" not in ok.stdout and "OOMKilled" not in ok.stdout
    pods = {"items": [{"metadata": {"name": "noobaa-default-backing-store-noobaa-pod-1a2b", "labels": {"pool": "noobaa-default-backing-store"}},
                       "status": {"containerStatuses": [{"restartCount": 2, "lastState": {"terminated": {"reason": "OOMKilled"}}}]}}]}
    oom = run(f"{P}/1.0_tier_preflight.sh", responses=SC + NOOBAA + kafka + _backingstore("2Gi")
              + [{"match": r"get pods -n openshift-storage -o json", "stdout": json.dumps(pods)}])
    assert oom.returncode == 0, oom.stdout + oom.stderr
    assert "noobaa-default-backing-store-noobaa-pod-1a2b was restarted with reason OOMKilled (2 restart(s))" in oom.stdout


def test_tier_enable_default_is_false(tree):
    assert tier.DEFAULTS["CONFLUENT_TIER_ENABLE_DEFAULT"] == "false"
    assert _exports(_block(tree.tier_vars))["CONFLUENT_TIER_ENABLE_DEFAULT"] == "false"
    assert "confluent.tier.enable=false" in tier.server_overrides(_exports(_block(tree.tier_vars)))


def test_details_section(run, tree):
    details = tree.root / "configs/confluent_platform_config/confluent_instance_details.sh"
    details.write_text('export CONFLUENT_BOOTSTRAP="x"\n')
    r = run(f"{P}/1.4_tier_get_instance_details.sh", responses=BOUND + SECRET_PRESENT)
    assert r.returncode == 0, r.stdout + r.stderr
    text = details.read_text()
    assert text.startswith('export CONFLUENT_BOOTSTRAP="x"\n\n# >>> confluent tiered storage details')
    values = _exports(text)
    assert values["CONFLUENT_TIER_ENABLED_DEPLOYED"] == "true"
    assert values["CONFLUENT_TIER_OBC_NAME_DEPLOYED"] == "confluent-tiered-storage"
    assert values["CONFLUENT_TIER_CREDENTIALS_SECRET_PRESENT"] == "true"
    again = run(f"{P}/1.4_tier_get_instance_details.sh")
    assert again.returncode == 0 and details.read_text().count("confluent tiered storage details (1.4") == 2


# ---------------------------------------------------------------------------------------------------------------
# full installer, utilities
# ---------------------------------------------------------------------------------------------------------------
def test_full_installer_list_steps(run, tree):
    r = run(FULL, "--list-steps")
    assert r.returncode == 0, r.stdout + r.stderr
    steps = re.findall(r"^\[INFO\]   \[(run |skip|off )\] (\S+)", r.stdout, flags=re.M)
    assert [s for _, s in steps] == ["preflight", "bucket", "enable", "status", "instance-details"]
    assert all(k == "run " for k, _ in steps) and not r.calls
    c = run(FULL, "--list-steps", "--from-platform-chain")
    assert "[off ] bucket" in c.stdout
    missing = run(FULL, "--list-steps", vars_text=tree.base_vars)
    assert missing.returncode == 1 and "0_tier_prepare_template_config.sh" in missing.stderr


def test_full_installer_from_chain_leaves_removed_tier_alone(run, tree):
    off = tree.tier_vars.replace('export CONFLUENT_TIER_ENABLED="true"', 'export CONFLUENT_TIER_ENABLED="false"')
    r = run(FULL, "--from-platform-chain", vars_text=off)
    assert r.returncode == 0, r.stdout + r.stderr
    assert "does not enable it again" in r.stdout and not r.writes


def test_disable_dry_runs(run, tree):
    p = run(f"{U}/x.0_tier_disable.sh", "--dry-run")
    assert p.returncode == 0, p.stdout + p.stderr
    assert "[2/3] save CONFLUENT_TIER_ENABLE_DEFAULT=false" in p.stdout and not p.writes and p.vars == tree.tier_vars
    r = run(f"{U}/x.0_tier_disable.sh", "--remove", "--delete-bucket", "--dry-run")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "UNREADABLE" in r.stdout and "[DRY-RUN] oc delete secret" in r.stdout
    assert "[DRY-RUN] oc delete objectbucketclaims" in r.stdout and not r.writes
    bad = run(f"{U}/x.0_tier_disable.sh", "--delete-bucket")
    assert bad.returncode == 1 and "only goes with --remove" in bad.stderr


def test_disable_remove_needs_typed_confirmation(run, tree):
    r = run(f"{U}/x.0_tier_disable.sh", "--remove", "--yes", "--skip-platform", stdin="no\n")
    assert r.returncode == 0 and "Aborted" in r.stdout and r.vars == tree.tier_vars
    ok = run(f"{U}/x.0_tier_disable.sh", "--remove", "--yes", "--skip-platform", stdin="REMOVE\n")
    assert ok.returncode == 0, ok.stdout + ok.stderr
    assert _exports(_block(ok.vars))["CONFLUENT_TIER_ENABLED"] == "false" and not ok.writes


def test_topic_utility(run):
    r = run(f"{U}/x.1_tier_topic.sh", "--enable", "orders", "--hotset-ms", "60000", "--dry-run")
    assert r.returncode == 0, r.stdout + r.stderr
    assert ("[DRY-RUN] kafka-configs --alter --entity-type topics --entity-name orders --add-config "
            "confluent.tier.enable=true,confluent.tier.local.hotset.ms=60000") in r.stdout
    assert not r.writes
    for args in ([], ["--enable", "bad topic"], ["--list", "--hotset-ms", "5"], ["--disable", "t", "--hotset-ms", "x"]):
        e = run(f"{U}/x.1_tier_topic.sh", *args)
        assert e.returncode == 1, (args, e.stdout, e.stderr)
    lst = run(f"{U}/x.1_tier_topic.sh", "--list", responses=[
        {"match": r"exec kafka-0 .* kafka-configs .*--describe --entity-type topics",
         "stdout": "Dynamic configs for topic orders are:\n  confluent.tier.enable=true sensitive=false synonyms={}\n"}])
    assert lst.returncode == 0, lst.stdout + lst.stderr
    assert "  orders: confluent.tier.enable=true" in lst.stdout
