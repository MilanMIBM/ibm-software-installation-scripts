"""Confluent Tiered Storage add-on: rules, broker settings and platform integration (.claude/plans/confluent-addons-wave2 §2).

Covers confluent_tiered_storage.py (check / platform_rules / server_overrides / env translation), the shell helpers
(confluent_tiered_storage_helpers.sh), the CFK renderer (Kafka configOverrides, mountedSecrets, creds-checksum
annotation merged with CPC's, live.tier_secret_present), confluent_operator_config.tier_platform_rules, the
operator helpers' live flag and checksum, the scripts-mode 1.1 broker env / volume snippets and the platform full
installer's steps. Add-on off must change nothing. No cluster: the fake oc of tests/fakes/confluent, temp trees.
"""

import copy
import hashlib
import json
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
HELPERS = REPO / "src/helpers"
sys.path.insert(0, str(HELPERS))
import confluent_cfk_render as cfk  # noqa: E402
import confluent_operator_config as cfg  # noqa: E402
import confluent_tiered_storage as tier  # noqa: E402

# The run fixture (throwaway repo copy + fake oc) of the operator platform tests.
from test_confluent_operator_platform import run, template  # noqa: E402,F401

FIXTURES = REPO / "tests/fixtures/confluent_cfk"
GOLDEN = REPO / "tests/golden/confluent_cfk"
FAKE_TOOL = REPO / "tests/fakes/confluent/fake_tool.py"
P = "scripts/install_confluent_platform"
INSTALL_11 = REPO / P / "1.1_confluent_install.sh"
FULL = REPO / P / "full_installprocess-confluent_platform.sh"
ANN = "confluent.ibm-scripts/tier-creds-checksum"
LIC_ANN = "confluent.ibm-scripts/license-checksum"
SECRET = "confluent-tier-s3-credentials"
CRED_PATH = f"/mnt/secrets/{SECRET}/s3-credentials.properties"
BASE = {"CONFLUENT_TIER_ENABLED": "true", "CONFLUENT_TIER_S3_BUCKET": "tb-0001", "CONFLUENT_TIER_ENABLE_DEFAULT": "true",
        "CONFLUENT_TIER_S3_ENDPOINT": "http://s3.openshift-storage.svc:80"}
SUM = "a" * 64


# ------------------------------------------------------------------------------
# confluent_tiered_storage.py
# ------------------------------------------------------------------------------
def test_defaults_match_the_contract_table():
    assert list(tier.DEFAULTS) == [
        "CONFLUENT_TIER_ENABLED", "CONFLUENT_TIER_CHAIN", "CONFLUENT_TIER_BUCKET_SOURCE", "CONFLUENT_TIER_OBC_NAME",
        "CONFLUENT_TIER_OBC_STORAGE_CLASS", "CONFLUENT_TIER_S3_BUCKET", "CONFLUENT_TIER_S3_ENDPOINT",
        "CONFLUENT_TIER_S3_REGION", "CONFLUENT_TIER_S3_PREFIX", "CONFLUENT_TIER_S3_FORCE_PATH_STYLE",
        "CONFLUENT_TIER_S3_SSE_ALGORITHM", "CONFLUENT_TIER_CREDENTIALS_SECRET", "CONFLUENT_TIER_ENABLE_DEFAULT",
        "CONFLUENT_TIER_HOTSET_MS", "CONFLUENT_TIER_METADATA_RF"]
    assert tier.DEFAULTS["CONFLUENT_TIER_ENABLED"] == "false" and tier.DEFAULTS["CONFLUENT_TIER_S3_REGION"] == "us-east-1"
    assert tier.DEFAULTS["CONFLUENT_TIER_CREDENTIALS_SECRET"] == SECRET
    for name in tier.SECRET_VARS:
        assert name not in tier.ALLOWED_INPUT_VARS and cfk.SECRET_VAR_RE.search(name)
        assert name not in cfk.ALLOWED_INPUT_VARS and name not in cfg.ALLOWED_VARS
    assert set(tier.DEFAULTS) <= cfk.ALLOWED_INPUT_VARS and set(tier.DEFAULTS) <= cfg.ALLOWED_VARS
    assert "CFO_TIER_CREDS_CHECKSUM" in cfk.ALLOWED_INPUT_VARS


def test_enable_default_is_opt_in_by_default():
    assert tier.DEFAULTS["CONFLUENT_TIER_ENABLE_DEFAULT"] == "false"
    lines = tier.server_overrides({k: v for k, v in BASE.items() if k != "CONFLUENT_TIER_ENABLE_DEFAULT"})
    assert "confluent.tier.enable=false" in lines


def test_server_overrides_full_and_minimal():
    lines = tier.server_overrides({**BASE, "CONFLUENT_TIER_S3_PREFIX": "kafka/", "CONFLUENT_BROKER_REPLICAS": "1"})
    assert lines == [
        "confluent.tier.feature=true", "confluent.tier.enable=true", "confluent.tier.backend=S3",
        "confluent.tier.s3.bucket=tb-0001", "confluent.tier.s3.region=us-east-1", "confluent.tier.s3.prefix=kafka/",
        "confluent.tier.s3.aws.endpoint.override=http://s3.openshift-storage.svc:80",
        "confluent.tier.s3.ipv6.enabled=false", "confluent.tier.s3.force.path.style.access=true",
        "confluent.tier.s3.sse.algorithm=none", f"confluent.tier.s3.cred.file.path={CRED_PATH}",
        "confluent.tier.local.hotset.ms=86400000", "confluent.tier.metadata.replication.factor=1"]
    aws = tier.server_overrides({"CONFLUENT_TIER_ENABLED": "true", "CONFLUENT_TIER_S3_BUCKET": "b-1",
                                 "CONFLUENT_TIER_ENABLE_DEFAULT": "false", "CONFLUENT_TIER_S3_SSE_ALGORITHM": "aes256",
                                 "CONFLUENT_TIER_S3_FORCE_PATH_STYLE": "false", "CONFLUENT_TIER_METADATA_RF": "2"})
    assert "confluent.tier.enable=false" in aws and "confluent.tier.s3.sse.algorithm=AES256" in aws
    assert not [x for x in aws if "endpoint" in x or "ipv6" in x or "prefix" in x]
    assert "confluent.tier.s3.force.path.style.access=false" in aws
    assert "confluent.tier.metadata.replication.factor=2" in aws
    assert tier.server_overrides({**BASE, "CONFLUENT_TIER_ENABLED": "false"}) == []
    assert tier.server_overrides({}) == []


@pytest.mark.parametrize("prop,env", [
    ("confluent.tier.s3.aws.endpoint.override", "KAFKA_CONFLUENT_TIER_S3_AWS_ENDPOINT_OVERRIDE"),
    ("confluent.tier.local.hotset.ms", "KAFKA_CONFLUENT_TIER_LOCAL_HOTSET_MS"),
    ("a.b_c-d", "KAFKA_A_B__C___D"),
])
def test_env_name_translation(prop, env):
    assert tier.env_name(prop) == env


def test_scripts_env_yaml_style():
    text = tier.scripts_env_yaml({**BASE, "CONFLUENT_TIER_S3_PREFIX": "it's"})
    assert text.startswith("            - name: KAFKA_CONFLUENT_TIER_FEATURE\n              value: 'true'")
    assert "value: 'it''s'" in text and not text.endswith("\n")
    env = yaml.safe_load("env:\n" + text)["env"]
    assert {e["name"]: e["value"] for e in env}["KAFKA_CONFLUENT_TIER_S3_PREFIX"] == "it's"
    assert len(env) == len(tier.server_overrides({**BASE, "CONFLUENT_TIER_S3_PREFIX": "x"}))
    assert tier.scripts_env_yaml({}) == ""


def test_check_findings():
    ok = tier.check({**BASE})
    assert [lvl for lvl, _ in ok] == ["warn"] and ok[0][1] == tier.NOOBAA_WARNING
    findings = tier.check({"CONFLUENT_TIER_BUCKET_SOURCE": "existing", "CONFLUENT_TIER_S3_ENDPOINT": "s3.example",
                           "CONFLUENT_TIER_S3_SSE_ALGORITHM": "rot13", "CONFLUENT_TIER_HOTSET_MS": "-5",
                           "CONFLUENT_TIER_METADATA_RF": "4", "CONFLUENT_BROKER_REPLICAS": "3",
                           "CONFLUENT_TIER_S3_PREFIX": "/x", "CONFLUENT_TIER_CREDENTIALS_SECRET": "Bad_Name",
                           "CONFLUENT_VERSION": "7.5.3", "CONFLUENT_TIER_S3_REGION": "us east"})
    errors = [m for lvl, m in findings if lvl == "error"]
    assert len(errors) == 11, errors
    assert any("needs CONFLUENT_TIER_S3_BUCKET" in e for e in errors)
    assert any("needs CONFLUENT_TIER_S3_ACCESS_KEY" in e for e in errors)
    assert any("needs CONFLUENT_TIER_S3_SECRET_KEY" in e for e in errors)
    assert any("METADATA_RF=4 is larger than CONFLUENT_BROKER_REPLICAS=3" in e for e in errors)
    assert any("Confluent Platform >= 7.6" in e for e in errors)
    assert all(e.startswith("tiered storage: ") for e in errors)
    # keys present only as booleans (the notebook) or as values (drafts)
    keys = {"CONFLUENT_TIER_BUCKET_SOURCE": "existing", "CONFLUENT_TIER_S3_BUCKET": "my-bucket",
            "CONFLUENT_TIER_S3_ACCESS_KEY_present": True, "CONFLUENT_TIER_S3_SECRET_KEY_present": "true"}
    assert not [m for lvl, m in tier.check(keys) if lvl == "error"]
    warns = [m for lvl, m in tier.check({**keys, "CONFLUENT_TIER_S3_ENDPOINT": "https://minio.example:9000",
                                         "CONFLUENT_TIER_ENABLE_DEFAULT": "false", "CONFLUENT_TIER_CHAIN": "maybe"})]
    assert any("certificate trusted" in w for w in warns) and not any("paused" in w for w in warns)
    assert any("CONFLUENT_TIER_CHAIN='maybe'" in w for w in warns)
    assert not any("certificate" in w for _, w in tier.check({**keys, "CONFLUENT_TIER_S3_ENDPOINT":
                                                                "https://s3.us-east-1.amazonaws.com"}))


def test_platform_rules():
    assert tier.platform_rules({"CONFLUENT_TIER_ENABLED": "false", "CONFLUENT_TIER_HOTSET_MS": "x"}) == ([], [])
    assert tier.platform_rules({**BASE}) == ([], [])
    assert tier.platform_rules({**BASE}, secret_present=True) == ([], [])
    errors, _ = tier.platform_rules({**BASE}, secret_present=False)
    assert errors == [f"tiered storage: secret {SECRET} missing - run "
                      "install_confluent_tiered_storage_addon/1.1_tier_bucket.sh"]
    errors, _ = tier.platform_rules({"CONFLUENT_TIER_ENABLED": "true"})
    assert errors == ["tiered storage: CONFLUENT_TIER_S3_BUCKET is empty - run "
                      "install_confluent_tiered_storage_addon/1.1_tier_bucket.sh"]
    # the S3 keys only matter to 1.1_tier_bucket.sh, never to the platform render
    errors, _ = tier.platform_rules({**BASE, "CONFLUENT_TIER_BUCKET_SOURCE": "existing"})
    assert errors == []


def test_cli_never_takes_a_key(tmp_path):
    env = {"PATH": "/usr/bin:/bin", **BASE, "CONFLUENT_TIER_S3_ACCESS_KEY": "AKSECRET",
           "CONFLUENT_TIER_S3_SECRET_KEY": "SKSECRET", "CONFLUENT_TIER_BUCKET_SOURCE": "existing"}
    py = [sys.executable, str(HELPERS / "confluent_tiered_storage.py")]
    listed = subprocess.run(py + ["list-inputs"], capture_output=True, text=True, check=True).stdout.split()
    assert "CONFLUENT_TIER_S3_ACCESS_KEY" not in listed and "CONFLUENT_TIER_ENABLED" in listed
    for cmd in (["check", "--from-env"], ["overrides", "--from-env"], ["scripts-env", "--from-env"]):
        r = subprocess.run(py + cmd, env=env, capture_output=True, text=True, check=False)
        assert r.returncode == 0, r.stderr
        assert "AKSECRET" not in r.stdout + r.stderr and "SKSECRET" not in r.stdout + r.stderr
    r = subprocess.run(py + ["render-check", "--from-env", "--secret-present", "false"], env=env,
                       capture_output=True, text=True, check=False)
    assert r.returncode == 1 and "secret confluent-tier-s3-credentials missing" in r.stderr
    r = subprocess.run(py + ["check", "--from-env", "--access-key-present", "false"], env=env,
                       capture_output=True, text=True, check=False)
    assert r.returncode == 1 and "needs CONFLUENT_TIER_S3_ACCESS_KEY" in r.stderr


# ------------------------------------------------------------------------------
# Shell helpers
# ------------------------------------------------------------------------------
@pytest.fixture
def helper_tree(tmp_path):
    tree = tmp_path / "repo"
    shutil.copytree(HELPERS, tree / "src/helpers", ignore=shutil.ignore_patterns("__pycache__"))
    (tree / ".venv").symlink_to(REPO / ".venv")
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name in ("oc", "kubectl", "helm", "sleep"):
        (bin_dir / name).symlink_to(FAKE_TOOL)
    return tree


def _zsh(tmp_path, script, env=None, responses=()):
    resp = tmp_path / "responses.json"
    resp.write_text(json.dumps(list(responses)))
    (tmp_path / "responses.json.counts").unlink(missing_ok=True)
    log = tmp_path / "calls.log"
    log.unlink(missing_ok=True)
    full = {"PATH": f"{tmp_path / 'bin'}:/usr/bin:/bin", "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
            "FAKE_LOG": str(log), "FAKE_RESPONSES": str(resp), **(env or {})}
    r = subprocess.run(["zsh", "-c", script], env=full, capture_output=True, text=True, timeout=90, check=False)
    r.calls = log.read_text().splitlines() if log.exists() else []
    return r


def _src(tree):
    return f'source "{tree}/src/helpers/confluent_tiered_storage_helpers.sh"\n'


def test_helpers_source_silently_and_configured(helper_tree, tmp_path):
    r = _zsh(tmp_path, _src(helper_tree) + "tier_configured && print yes || print no; tier_enabled || print off")
    assert r.stdout == "no\noff\n" and r.stderr == "" and r.calls == []
    r = _zsh(tmp_path, _src(helper_tree) + "tier_configured && print yes; tier_enabled || print off; "
             "tier_overrides; tier_scripts_broker_env; tier_scripts_broker_mounts; tier_scripts_broker_volumes",
             {"CONFLUENT_TIER_HOTSET_MS": "5"})
    assert r.stdout == "yes\noff\n" and r.calls == []



def test_helpers_configured_ignores_instance_details_report(helper_tree, tmp_path):
    # 1.4's report names (sourced from confluent_instance_details.sh) never make the add-on "configured".
    r = _zsh(tmp_path, _src(helper_tree) + "tier_configured && print yes || print no",
             {"CONFLUENT_TIER_ENABLED_DEPLOYED": "true", "CONFLUENT_TIER_S3_BUCKET_DEPLOYED": "b",
              "CONFLUENT_TIER_CREDENTIALS_SECRET_PRESENT": "true"})
    assert r.stdout == "no\n" and r.calls == []
    r = _zsh(tmp_path, _src(helper_tree) + "tier_configured && print yes || print no",
             {"CONFLUENT_TIER_ENABLED_DEPLOYED": "true", "CONFLUENT_TIER_ENABLED": "false"})
    assert r.stdout == "yes\n"

def test_helpers_overrides_env_mounts(helper_tree, tmp_path):
    env = {**BASE, "CONFLUENT_TIER_S3_ACCESS_KEY": "AKSECRET"}
    r = _zsh(tmp_path, _src(helper_tree) + "tier_overrides", env)
    assert r.stdout.splitlines() == tier.server_overrides(BASE)
    r = _zsh(tmp_path, _src(helper_tree) + "tier_scripts_broker_env", env)
    assert r.stdout.rstrip("\n") == tier.scripts_env_yaml(BASE)
    r = _zsh(tmp_path, _src(helper_tree) + "tier_scripts_broker_mounts; tier_scripts_broker_volumes",
             {**env, "CONFLUENT_TIER_CREDENTIALS_SECRET": "s3c"})
    assert r.stdout == ("\n            - name: tier-s3-credentials\n              mountPath: /mnt/secrets/s3c\n"
                        "              readOnly: true\n\n        - name: tier-s3-credentials\n          secret:\n"
                        "            secretName: s3c\n            defaultMode: 0400\n")
    r = _zsh(tmp_path, _src(helper_tree) + "tier_render_check --secret-present false; print rc=$?", env)
    assert "rc=1" in r.stdout and "missing" in r.stderr and "AKSECRET" not in r.stdout + r.stderr


def test_credentials_secret_from_obc_never_leaks(helper_tree, tmp_path):
    import base64
    b = lambda s: base64.b64encode(s.encode()).decode()  # noqa: E731
    responses = [{"match": r"get secret confluent-tiered-storage .*AWS_ACCESS_KEY_ID", "stdout": b("AKOBC123")},
                 {"match": r"get secret confluent-tiered-storage .*AWS_SECRET_ACCESS_KEY", "stdout": b("SKOBC456")}]
    r = _zsh(tmp_path, _src(helper_tree) + "tier_ensure_credentials_secret confluent; print rc=$?", BASE, responses)
    assert "rc=0" in r.stdout, r.stdout + r.stderr
    log = "\n".join(r.calls)
    assert "AKOBC123" not in log + r.stdout + r.stderr and "SKOBC456" not in log + r.stdout + r.stderr
    create = [c for c in r.calls if c.startswith("oc create secret generic")][0]
    assert f"oc create secret generic {SECRET} -n confluent --from-file=s3-credentials.properties=" in create
    assert any(c.startswith("oc label --local -f - app.kubernetes.io/part-of=confluent "
                            "confluent.ibm-scripts/addon=tiered-storage") for c in r.calls)
    assert not list(tmp_path.glob("tier-cred.*"))   # temp dir removed
    # OBC secret not ready
    r = _zsh(tmp_path, _src(helper_tree) + "tier_ensure_credentials_secret confluent; print rc=$?", BASE)
    assert "rc=1" in r.stdout and "is the ObjectBucketClaim Bound" in r.stderr
    # dry run: no read of the keys, no write
    r = _zsh(tmp_path, _src(helper_tree) + "tier_ensure_credentials_secret confluent", {**BASE, "DRY_RUN": "true"})
    assert "[DRY-RUN] secret/" in r.stdout and r.calls == []


def test_credentials_secret_from_existing_keys(helper_tree, tmp_path):
    env = {**BASE, "CONFLUENT_TIER_BUCKET_SOURCE": "existing", "CONFLUENT_TIER_S3_ACCESS_KEY": "AKX",
           "CONFLUENT_TIER_S3_SECRET_KEY": "SKX"}
    r = _zsh(tmp_path, _src(helper_tree) + "tier_ensure_credentials_secret confluent; print rc=$?", env)
    assert "rc=0" in r.stdout and "AKX" not in "\n".join(r.calls) and "SKX" not in "\n".join(r.calls)
    assert not [c for c in r.calls if "get secret" in c]
    r = _zsh(tmp_path, _src(helper_tree) + "tier_ensure_credentials_secret confluent; print rc=$?",
             {**env, "CONFLUENT_TIER_S3_SECRET_KEY": ""})
    assert "rc=1" in r.stdout and r.calls == []


def test_checksum_presence_and_cleanup(helper_tree, tmp_path):
    data = '{"s3-credentials.properties":"YWNjZXNz"}'
    responses = [{"match": rf"get secret {SECRET} -n confluent -o jsonpath=\{{\.data\}}", "stdout": data},
                 {"match": rf"get secret {SECRET} -n confluent -o name", "stdout": f"secret/{SECRET}\n"}]
    r = _zsh(tmp_path, _src(helper_tree) + "tier_creds_checksum confluent; tier_secret_present confluent && print here",
             BASE, responses)
    assert r.stdout.splitlines() == [hashlib.sha256(data.encode()).hexdigest(), "here"]
    r = _zsh(tmp_path, _src(helper_tree) + "tier_creds_checksum confluent; tier_secret_present confluent || print gone",
             BASE)
    assert r.stdout == "gone\n"
    # cleanup: silent no-op when unconfigured, dry-run, real
    r = _zsh(tmp_path, _src(helper_tree) + "tier_uninstall_cleanup confluent")
    assert r.stdout == "" and r.stderr == "" and r.calls == []
    r = _zsh(tmp_path, _src(helper_tree) + "tier_uninstall_cleanup confluent", {**BASE, "DRY_RUN": "true"})
    assert "[DRY-RUN] oc delete secret" in r.stdout and "objectbucketclaims" in r.stdout and r.calls == []
    r = _zsh(tmp_path, _src(helper_tree) + "tier_uninstall_cleanup confluent", BASE)
    assert r.calls == [f"oc delete secret {SECRET} -n confluent --ignore-not-found",
                       "oc delete objectbucketclaims.objectbucket.io confluent-tiered-storage -n confluent "
                       "--ignore-not-found --wait=true"]
    r = _zsh(tmp_path, _src(helper_tree) + "tier_uninstall_cleanup confluent",
             {**BASE, "CONFLUENT_TIER_BUCKET_SOURCE": "existing"})
    assert len(r.calls) == 1   # an existing bucket is never deleted


# ------------------------------------------------------------------------------
# CFK renderer
# ------------------------------------------------------------------------------
def fixture(case):
    return json.loads((FIXTURES / f"{case}.json").read_text())


def render_files(doc, set_name="platform", args=None):
    manifest = cfk.render(doc, set_name, None, args)
    return {f["path"]: f["text"] for f in manifest["files"]}, manifest


def kafka_of(files):
    for text in files.values():
        o = yaml.safe_load(text)
        if isinstance(o, dict) and o.get("kind") == "Kafka":
            return o
    raise AssertionError("no Kafka")


def errors_of(doc, set_name="platform", args=None):
    with pytest.raises(cfk.RenderError) as exc:
        cfk.render(doc, set_name, None, args)
    return exc.value.errors


def tier_doc():
    return copy.deepcopy(fixture("tier_s3")["input"])


@pytest.mark.parametrize("case", ["plain", "mds_ldap", "cpc_ir", "sasl_ssl_repo"])
def test_tier_off_renders_the_existing_golden_byte_for_byte(case):
    data = fixture(case)
    doc = copy.deepcopy(data["input"])
    doc["vars"].update({k: v for k, v in fixture("tier_s3")["input"]["vars"].items() if k.startswith("CONFLUENT_TIER")})
    doc["vars"]["CONFLUENT_TIER_ENABLED"] = "false"
    doc["vars"]["CFO_TIER_CREDS_CHECKSUM"] = SUM
    for r in data["renders"]:
        files, _ = render_files(doc, r["set"], r.get("args"))
        for path, text in files.items():
            assert (GOLDEN / case / path).read_text() == text, path
        assert all("confluent.tier" not in t and "mountedSecrets" not in t and ANN not in t for t in files.values())


def test_tier_on_kafka_spec():
    files, manifest = render_files(tier_doc())
    kafka = kafka_of(files)
    server = kafka["spec"]["configOverrides"]["server"]
    want = tier.server_overrides(tier_doc()["vars"])
    assert server[-len(want):] == want
    assert kafka["spec"]["mountedSecrets"] == [{"secretRef": SECRET}]
    assert kafka["spec"]["podTemplate"]["annotations"] == {ANN: tier_doc()["vars"]["CFO_TIER_CREDS_CHECKSUM"]}
    for path, text in files.items():   # only Kafka changes
        if "kafka-kafka" not in path:
            assert "confluent.tier" not in text and ANN not in text, path
    assert not [w for w in manifest["warnings"] if "tiered" in w]


def test_tier_without_checksum_has_no_annotation():
    doc = tier_doc()
    doc["vars"].pop("CFO_TIER_CREDS_CHECKSUM")
    kafka = kafka_of(render_files(doc)[0])
    assert "annotations" not in kafka["spec"]["podTemplate"] and kafka["spec"]["mountedSecrets"]


def test_tier_and_cpc_annotations_merge():
    doc = copy.deepcopy(fixture("cpc_ir")["input"])
    doc["vars"].update({k: v for k, v in tier_doc()["vars"].items() if "TIER" in k})
    doc["live"]["tier_secret_present"] = True
    kafka = kafka_of(render_files(doc)[0])
    assert kafka["spec"]["podTemplate"]["annotations"] == {
        LIC_ANN: doc["vars"]["CFO_LICENSE_CHECKSUM"], ANN: doc["vars"]["CFO_TIER_CREDS_CHECKSUM"]}
    server = kafka["spec"]["configOverrides"]["server"]
    ir = [i for i, x in enumerate(server) if x.startswith("confluent.intelligent.replication.")]
    ts = [i for i, x in enumerate(server) if x.startswith("confluent.tier.")]
    assert ir and ts and max(ir) < min(ts)   # tier lines after the CPC lines


def test_tier_render_errors():
    doc = tier_doc()
    doc["live"].pop("tier_secret_present")
    assert errors_of(doc) == [f"tiered storage: secret {SECRET} missing - run "
                              "install_confluent_tiered_storage_addon/1.1_tier_bucket.sh"]
    doc = tier_doc()
    doc["vars"]["CONFLUENT_TIER_S3_BUCKET"] = ""
    assert any("CONFLUENT_TIER_S3_BUCKET is empty" in e for e in errors_of(doc))
    doc = tier_doc()
    doc["vars"]["CFO_TIER_CREDS_CHECKSUM"] = "nope"
    assert "CFO_TIER_CREDS_CHECKSUM must be a lowercase sha256 hex digest" in errors_of(doc)
    doc = tier_doc()
    doc["vars"]["CONFLUENT_TIER_S3_SECRET_KEY"] = "SK"
    assert "secret values must never reach the renderer: CONFLUENT_TIER_S3_SECRET_KEY" in errors_of(doc)
    doc = tier_doc()
    doc["vars"]["CONFLUENT_TIER_METADATA_RF"] = "9"
    assert any("METADATA_RF=9 is larger than CONFLUENT_BROKER_REPLICAS=3" in e for e in errors_of(doc))


def test_renderer_input_from_env_drops_keys():
    env = {"PROJECT_CONFLUENT_SERVER": "confluent", **BASE, "CONFLUENT_TIER_S3_ACCESS_KEY": "AK",
           "CONFLUENT_TIER_S3_SECRET_KEY": "SK", "CFO_TIER_CREDS_CHECKSUM": SUM}
    doc = cfk.input_from_env(env, {})
    assert "CONFLUENT_TIER_S3_ACCESS_KEY" not in doc["vars"] and "CONFLUENT_TIER_S3_SECRET_KEY" not in doc["vars"]
    assert doc["vars"]["CFO_TIER_CREDS_CHECKSUM"] == SUM
    listed = subprocess.run([sys.executable, str(HELPERS / "confluent_cfk_render.py"), "list-inputs"],
                            capture_output=True, text=True, check=True).stdout.split()
    assert "CFO_TIER_CREDS_CHECKSUM" in listed and "CONFLUENT_TIER_S3_SECRET_KEY" not in listed


# ------------------------------------------------------------------------------
# confluent_operator_config / operator helpers
# ------------------------------------------------------------------------------
def _cfg_values(**extra):
    values = {"CONFLUENT_DEPLOY_MODE": "operator", "CONFLUENT_VERSION": "8.4.0", "CONFLUENT_C3_VERSION": "2.7.0",
              "PROJECT_CONFLUENT_SERVER": "confluent", "CONFLUENT_BROKER_REPLICAS": "3"}
    values.update(extra)
    return values


def test_operator_config_tier_rules():
    base = cfg.check(_cfg_values(), scope="platform", license_present=True)
    off = cfg.check(_cfg_values(CONFLUENT_TIER_ENABLED="false", CONFLUENT_TIER_HOTSET_MS="x"), scope="platform",
                    license_present=True)
    assert off == base
    on = cfg.check(_cfg_values(CONFLUENT_TIER_ENABLED="true", CONFLUENT_TIER_HOTSET_MS="x"), scope="platform",
                   license_present=True)
    new = [e for e in on["errors"] if e not in base["errors"]]
    assert len(new) == 2 and all(e.startswith("tiered storage: ") for e in new), new
    ok = cfg.check(_cfg_values(**BASE), scope="platform", license_present=True)
    assert ok["errors"] == base["errors"]
    assert cfg.tier_platform_rules(_cfg_values(CONFLUENT_TIER_ENABLED="true")) == \
        tier.platform_rules(_cfg_values(CONFLUENT_TIER_ENABLED="true"))


def test_olm_live_json_tier_flag(tmp_path):
    out = tmp_path / "live.json"
    olm = [sys.executable, str(HELPERS / "confluent_operator_olm.py"), "live-json", "--out", str(out)]
    subprocess.run(olm + ["--tier-secret-present", "true"], check=True, capture_output=True)
    assert json.loads(out.read_text())["tier_secret_present"] is True
    subprocess.run(olm, check=True, capture_output=True)
    assert "tier_secret_present" not in json.loads(out.read_text())


def _op(helper_tree, tmp_path, body, env, responses=()):
    (helper_tree / "scripts").mkdir(exist_ok=True)
    shutil.copy2(REPO / "scripts/operator_install_helpers.sh", helper_tree / "scripts/operator_install_helpers.sh")
    script = f'source "{helper_tree}/src/helpers/confluent_operator_helpers.sh"\n' + body
    full = {"_CP4D_REPO_ROOT": str(helper_tree), "MCM_STATE_FILE": str(tmp_path / "mcm.sh"),
            "MCM_CLUSTER_ROOT": str(tmp_path / "cluster"), "ENV_TARGET_FILE": str(tmp_path / "confluent_vars.sh"),
            "PROJECT_CONFLUENT_SERVER": "confluent", "FAKE_OC_GET_DEFAULT": "absent", **env}
    return _zsh(tmp_path, script, full, responses)


RENDER_PROBE = r"""
cfo_live_json() { print -r -- '{}' > "$2"; }
cfo_python() {
    case "$2" in
        list-inputs) print -r -- CFO_TIER_CREDS_CHECKSUM ;;
        input-from-env) print -r -- "TK=${CFO_TIER_CREDS_CHECKSUM-unset}" >&2; print -r -- '{}' ;;
        *) return 1 ;;
    esac
}
cfo_render platform "$TMPDIR/out" 2>&1 | grep '^TK=' || true
print -r -- "after=${CFO_TIER_CREDS_CHECKSUM-unset}"
"""


def test_operator_checksum_plumbing(helper_tree, tmp_path):
    data = '{"s3-credentials.properties":"eA=="}'
    responses = [{"match": rf"get secret {SECRET} -n confluent -o jsonpath=\{{\.data\}}", "stdout": data}]
    r = _op(helper_tree, tmp_path, RENDER_PROBE, {}, responses)
    assert r.stdout.splitlines() == ["TK=unset", "after=unset"], r.stdout + r.stderr
    r = _op(helper_tree, tmp_path, RENDER_PROBE, BASE, responses)
    assert r.stdout.splitlines() == [f"TK={hashlib.sha256(data.encode()).hexdigest()}", "after=unset"], r.stderr
    r = _op(helper_tree, tmp_path, RENDER_PROBE, BASE)   # Secret missing: no annotation (the renderer errors)
    assert r.stdout.splitlines() == ["TK=unset", "after=unset"]


def test_operator_live_json_tier_flag(helper_tree, tmp_path):
    body = 'cfo_live_json platform "$TMPDIR/live.json"; cat "$TMPDIR/live.json"'
    r = _op(helper_tree, tmp_path, body, {})
    assert r.returncode == 0, r.stderr
    assert "tier_secret_present" not in json.loads(r.stdout)
    r = _op(helper_tree, tmp_path, body, BASE)
    assert json.loads(r.stdout)["tier_secret_present"] is False
    r = _op(helper_tree, tmp_path, body, BASE,
            [{"match": rf"get secret {SECRET} -n confluent -o name", "stdout": f"secret/{SECRET}\n"}])
    assert json.loads(r.stdout)["tier_secret_present"] is True


# ------------------------------------------------------------------------------
# Scripts-mode 1.1
# ------------------------------------------------------------------------------
def _snippet(start, end):
    text = INSTALL_11.read_text()
    i = text.index(start)
    return text[i:text.index(end, i) + len(end)]


def _license_env(helper_tree, tmp_path, env, responses=()):
    body = _snippet('_license_env=""\n', "unset _cpc_helpers _license_value\n")
    script = "set -euo pipefail\n_nl=$'\\n'\nNS=confluent\n" + body + 'print -rn -- "${_license_env}"\n'
    return _zsh(tmp_path, script, {"_CP4D_REPO_ROOT": str(helper_tree), **env}, responses)


PRESENT = [{"match": rf"get secret {SECRET} -n confluent -o name", "stdout": f"secret/{SECRET}\n"}]


def test_1_1_env_unchanged_without_tier(helper_tree, tmp_path):
    lic = "\n            - name: KAFKA_CONFLUENT_LICENSE\n              value: 'K'"
    for env in ({}, {"CONFLUENT_TIER_ENABLED": "false", "CONFLUENT_TIER_S3_BUCKET": "b-1"}):
        r = _license_env(helper_tree, tmp_path, {"CONFLUENT_LICENSE_KEY": "K", **env})
        assert r.returncode == 0 and r.stdout == lic and r.stderr == "" and r.calls == []
    # helper missing = off
    (helper_tree / "src/helpers/confluent_tiered_storage_helpers.sh").unlink()
    r = _license_env(helper_tree, tmp_path, {"CONFLUENT_LICENSE_KEY": "K", **BASE})
    assert r.returncode == 0 and r.stdout == lic and r.calls == []


def test_1_1_env_with_tier(helper_tree, tmp_path):
    r = _license_env(helper_tree, tmp_path, {"CONFLUENT_LICENSE_KEY": "K", **BASE}, PRESENT)
    assert r.returncode == 0, r.stderr
    assert r.stdout == ("\n            - name: KAFKA_CONFLUENT_LICENSE\n              value: 'K'\n"
                        + tier.scripts_env_yaml(BASE))
    r = _license_env(helper_tree, tmp_path, {"CONFLUENT_LICENSE_KEY": "", **BASE}, PRESENT)
    assert r.stdout == "\n" + tier.scripts_env_yaml(BASE) and "\n\n" not in r.stdout
    # with CPC: license, IR lines, then tier lines
    r = _license_env(helper_tree, tmp_path, {"CONFLUENT_LICENSE_KEY": "K", "CONFLUENT_PRIVATE_CLOUD_ENABLED": "true",
                                             **BASE}, PRESENT)
    names = [e["name"] for e in yaml.safe_load("env:" + r.stdout)["env"]]
    assert names[0] == "KAFKA_CONFLUENT_LICENSE" and names[-1] == "KAFKA_CONFLUENT_TIER_METADATA_REPLICATION_FACTOR"
    assert max(i for i, n in enumerate(names) if "INTELLIGENT" in n) < names.index("KAFKA_CONFLUENT_TIER_FEATURE")


def test_1_1_fails_early_without_secret_or_bucket(helper_tree, tmp_path):
    r = _license_env(helper_tree, tmp_path, {"CONFLUENT_LICENSE_KEY": "K", **BASE})
    assert r.returncode == 1
    assert (f"[ERROR] tiered storage: secret {SECRET} missing - run "
            "install_confluent_tiered_storage_addon/1.1_tier_bucket.sh") in r.stderr
    r = _license_env(helper_tree, tmp_path, {"CONFLUENT_LICENSE_KEY": "K", **BASE, "CONFLUENT_TIER_S3_BUCKET": ""},
                     PRESENT)
    assert r.returncode == 1 and "CONFLUENT_TIER_S3_BUCKET is empty" in r.stderr


def _volumes(helper_tree, tmp_path, env, responses=()):
    body = _snippet("# Tiered Storage: the S3 credentials Secret at /mnt/secrets/<secret>", "\nfi\n")
    script = (f'set -euo pipefail\nsource "{helper_tree}/src/helpers/confluent_tiered_storage_helpers.sh"\n'
              "NS=confluent\n_broker_mds_mounts='M'\n_broker_volumes='V'\n_broker_auth_annotation='A'\n" + body
              + 'print -r -- "${_broker_mds_mounts}|${_broker_volumes}|${_broker_auth_annotation}"\n')
    return _zsh(tmp_path, script, env, responses)


def test_1_1_volumes_mounts_annotation(helper_tree, tmp_path):
    r = _volumes(helper_tree, tmp_path, {"_tier_on": "false", **BASE})
    assert r.stdout == "M|V|A\n" and r.calls == []
    data = '{"k":"v"}'
    r = _volumes(helper_tree, tmp_path, {"_tier_on": "true", **BASE},
                 [{"match": r"jsonpath=\{\.data\}", "stdout": data}])
    mounts, vols, ann = r.stdout.rstrip("\n").split("|")
    assert mounts == "M\n            - name: tier-s3-credentials\n              mountPath: /mnt/secrets/" + SECRET + \
        "\n              readOnly: true"
    assert vols.startswith("V\n        - name: tier-s3-credentials\n          secret:\n            secretName: " + SECRET)
    assert ann == f"A\n        {ANN}: '{hashlib.sha256(data.encode()).hexdigest()}'"
    text = INSTALL_11.read_text()
    assert text.index("# Tiered Storage: the S3 credentials Secret at") < text.index("_broker_mds_mounts+=\"${_broker_sasl_mounts}\"")
    assert "value: '${_broker_protocol_map}'${_broker_mds_env}${_broker_external_env}${_license_env}\n" in text


# ------------------------------------------------------------------------------
# Platform full installer steps
# ------------------------------------------------------------------------------
STEP_RE = re.compile(r"^\[INFO\]   \[(run |skip|off )\] (\S+)", re.MULTILINE)
TIER_BLOCK = (
    "# >>> confluent tiered storage (added by install_confluent_tiered_storage_addon) >>>\n"
    'export CONFLUENT_TIER_ENABLED="true"\n'
    'export CONFLUENT_TIER_CHAIN="true"\n'
    "# <<< confluent tiered storage (added by install_confluent_tiered_storage_addon) <<<\n"
)
CPC_BLOCK = 'export CONFLUENT_PRIVATE_CLOUD_ENABLED="true"\n'
GW_STUB = 'gw_configured() { [[ -n "${CONFLUENT_GATEWAY_ENABLED+x}" ]]; }\n'


@pytest.mark.parametrize("mode", ["operator", "scripts"])
def test_full_installer_tier_steps_only_when_configured(run, mode):  # noqa: F811
    cmd = f"zsh {P}/full_installprocess-confluent_platform.sh --list-steps"
    r0 = run(cmd, mode=mode)
    assert r0.returncode == 0, r0.stdout + r0.stderr
    steps0 = [s for _, s in STEP_RE.findall(r0.stdout)]
    assert not [s for s in steps0 if "tier" in s or s == "gateway"] and "tiered" not in r0.stdout

    r = run(cmd, mode=mode, extra_vars=TIER_BLOCK + CPC_BLOCK)
    assert r.returncode == 0, r.stdout + r.stderr
    found = STEP_RE.findall(r.stdout)
    steps = [s for _, s in found]
    b, t = steps.index("tiered-storage-bucket"), steps.index("tiered-storage")
    assert steps[b + 1] == "install" and steps[b - 1] == "prep"
    assert steps[t - 1] == "instance-details" and steps[t + 1] == "private-cloud"
    assert [s for s in steps if s not in ("tiered-storage-bucket", "tiered-storage", "private-cloud")] == steps0
    kinds = {s: k for k, s in found}
    assert kinds["tiered-storage-bucket"] == "run " and kinds["tiered-storage"] == "run "
    assert r.calls == []

    r = run(cmd, mode=mode, extra_vars=TIER_BLOCK.replace('CHAIN="true"', 'CHAIN="false"'))
    kinds = {s: k for k, s in STEP_RE.findall(r.stdout)}
    assert kinds["tiered-storage-bucket"] == "off " and kinds["tiered-storage"] == "off "
    r = run(cmd, mode=mode, extra_vars=TIER_BLOCK, env={"DO_TIER_ADDON": "false"})
    kinds = {s: k for k, s in STEP_RE.findall(r.stdout)}
    assert kinds["tiered-storage-bucket"] == "run " and kinds["tiered-storage"] == "off "


def test_full_installer_gateway_step_when_gw_configured(run):  # noqa: F811
    cmd = f"zsh {P}/full_installprocess-confluent_platform.sh --list-steps"
    # A stand-in confluent_gateway_helpers.sh (agent G's file) when the tree has none.
    prep = ("h=src/helpers/confluent_gateway_helpers.sh; [[ -f $h ]] || print -r -- "
            f"'{GW_STUB.strip()}' > $h; ")
    r = run(prep + cmd, extra_vars=CPC_BLOCK)
    assert "gateway" not in [s for _, s in STEP_RE.findall(r.stdout)]
    r = run(prep + cmd, extra_vars=CPC_BLOCK + 'export CONFLUENT_GATEWAY_ENABLED="true"\n')
    steps = [s for _, s in STEP_RE.findall(r.stdout)]
    g = steps.index("gateway")
    assert steps[g - 1] == "private-cloud" and steps[g + 1] == "iceberg"
    r = run(prep + cmd, extra_vars='export CONFLUENT_GATEWAY_ENABLED="true"\nexport CONFLUENT_GATEWAY_CHAIN="false"\n')
    assert {s: k for k, s in STEP_RE.findall(r.stdout)}["gateway"] == "off "


def test_full_installer_commands():
    text = FULL.read_text()
    assert ('"${SCRIPT_DIR}/install_confluent_tiered_storage_addon/1.1_tier_bucket.sh" --from-platform-chain'
            in text)
    assert ('"${SCRIPT_DIR}/install_confluent_tiered_storage_addon/full_installprocess-confluent_tiered_storage.sh" '
            "\\\n        --from-platform-chain") in text
    assert '"${SCRIPT_DIR}/install_confluent_gateway_addon/full_installprocess-confluent_gateway.sh"' in text
