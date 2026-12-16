"""Confluent Private Cloud (CPC) platform integration (.claude/plans/confluent-private-cloud-promotion §5, agent B).

Covers the CFK renderer (IR overrides, spec.multiTenant, KRaft RBAC, license-checksum annotation, the MT
prerequisite errors), confluent_operator_config.check, the full installer's `private-cloud` step, the scripts-mode
1.1 broker env snippet and the operator-mode license key / checksum plumbing. CPC off must change nothing.

The shell parts use the real src/helpers/confluent_cpc_helpers.sh (agent A) when it exists; until then a minimal
stub with the contract §4 API stands in, so these tests never depend on build order. No cluster: the fake oc from
tests/fakes/confluent, throwaway trees, temp HOME/TMPDIR.
"""

import copy
import hashlib
import json
import os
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

# The run fixture (throwaway repo copy + fake oc) of the operator platform tests.
from test_confluent_operator_platform import run, template  # noqa: E402,F401

FIXTURES = REPO / "tests/fixtures/confluent_cfk"
GOLDEN = REPO / "tests/golden/confluent_cfk"
FAKE_TOOL = REPO / "tests/fakes/confluent/fake_tool.py"
P = "scripts/install_confluent_platform"
INSTALL_11 = REPO / P / "1.1_confluent_install.sh"
CPC_HELPER = "src/helpers/confluent_cpc_helpers.sh"
CHECKSUM_KEY = "confluent.ibm-scripts/license-checksum"
IR = "confluent.intelligent.replication."
CPC_VARS = {
    "CONFLUENT_PRIVATE_CLOUD_ENABLED",
    "CONFLUENT_CPC_INTELLIGENT_REPLICATION",
    "CONFLUENT_CPC_IR_PUSH_MAX_THREADS",
    "CONFLUENT_CPC_IR_PUSH_THREADS_PER_REMOTE_BROKER",
    "CONFLUENT_CPC_IR_PUSH_MAX_MEMORY_BUFFER_BYTES",
    "CONFLUENT_CPC_MULTI_TENANCY",
    "CONFLUENT_CPC_MT_CREATE_TENANT_NAME_SERVICES",
}

# Contract §4 API, only what agent B's code calls. Used when agent A's helper is not in the tree yet.
STUB_HELPER = r"""
cpc_configured() { [[ -n "${CONFLUENT_PRIVATE_CLOUD_ENABLED+x}" ]]; }
cpc_flag() { local v="${(P)1:-$2}"; [[ "${(L)v// /}" == true ]]; }
cpc_enabled() { cpc_flag CONFLUENT_PRIVATE_CLOUD_ENABLED false; }
cpc_license_key() { print -rn -- "${CONFLUENT_CPC_LICENSE_KEY:-${CONFLUENT_LICENSE_KEY:-}}"; }
cpc_ir_enabled() { cpc_enabled && cpc_flag CONFLUENT_CPC_INTELLIGENT_REPLICATION true; }
cpc_scripts_broker_env() {
    cpc_ir_enabled || return 0
    print -r -- "
            - name: KAFKA_CONFLUENT_INTELLIGENT_REPLICATION_ENABLE
              value: 'true'
            - name: KAFKA_CONFLUENT_INTELLIGENT_REPLICATION_PUSH_MAX_THREADS
              value: '${CONFLUENT_CPC_IR_PUSH_MAX_THREADS:-4}'"
}
"""


def ensure_cpc_helper(tree):
    """Agent A's helper when the repo has it, else the stub (the copy in <tree> only)."""
    target = Path(tree) / CPC_HELPER
    if not target.exists():
        if target.is_symlink():
            target.unlink()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(STUB_HELPER)


# ------------------------------------------------------------------------------
# Renderer
# ------------------------------------------------------------------------------
def fixture(case):
    return json.loads((FIXTURES / f"{case}.json").read_text())


def render_files(doc, set_name="platform", args=None):
    manifest = cfk.render(doc, set_name, None, args)
    return {f["path"]: f["text"] for f in manifest["files"]}, manifest


def obj(files, kind):
    for path, text in files.items():
        o = yaml.safe_load(text)
        if isinstance(o, dict) and o.get("kind") == kind:
            return o
    raise AssertionError(f"no {kind} in {sorted(files)}")


def errors_of(doc, set_name="platform", args=None):
    with pytest.raises(cfk.RenderError) as exc:
        cfk.render(doc, set_name, None, args)
    return exc.value.errors


def cpc_doc(case="cpc_ir"):
    data = fixture(case)
    return copy.deepcopy(data["input"]), data["renders"][0].get("args")


@pytest.mark.parametrize("case", ["plain", "mds_ldap"])
def test_cpc_off_renders_the_existing_golden_byte_for_byte(case):
    data = fixture(case)
    doc = copy.deepcopy(data["input"])
    # Every CPC var set, the master switch off: nothing may change (hard rule).
    doc["vars"].update({
        "CONFLUENT_PRIVATE_CLOUD_ENABLED": "false",
        "CONFLUENT_CPC_INTELLIGENT_REPLICATION": "true",
        "CONFLUENT_CPC_MULTI_TENANCY": "true",
        "CONFLUENT_CPC_MT_CREATE_TENANT_NAME_SERVICES": "true",
        "CFO_LICENSE_CHECKSUM": "0" * 64,
    })
    for r in data["renders"]:
        files, manifest = render_files(doc, r["set"], r.get("args"))
        for path, text in files.items():
            assert (GOLDEN / case / path).read_text() == text, path
        golden_manifest = json.loads((GOLDEN / case / r["set"] / "manifest.json").read_text())
        assert {k: v for k, v in manifest.items() if k != "files"} == \
            {k: v for k, v in golden_manifest.items() if k != "files"}
        assert all(CHECKSUM_KEY not in t and IR not in t and "multiTenant" not in t for t in files.values())


def test_cpc_ir_overrides_and_checksum_annotation():
    doc, args = cpc_doc("cpc_ir")
    files, _ = render_files(doc, "platform", args)
    kafka, kraft = obj(files, "Kafka"), obj(files, "KRaftController")
    server = kafka["spec"]["configOverrides"]["server"]
    assert server[-4:] == [
        f"{IR}enable=true",
        f"{IR}push.max.threads=8",
        f"{IR}push.threads.per.remote.broker=2",
        f"{IR}push.max.memory.buffer.bytes=209715200",
    ]
    want = {CHECKSUM_KEY: doc["vars"]["CFO_LICENSE_CHECKSUM"]}
    assert kafka["spec"]["podTemplate"]["annotations"] == want
    assert kraft["spec"]["podTemplate"]["annotations"] == want
    assert "multiTenant" not in kafka["spec"] and "authorization" not in kraft["spec"]
    # only Kafka and KRaft carry the annotation
    for path, text in files.items():
        if "kafka-kafka" not in path and "kraftcontroller" not in path:
            assert CHECKSUM_KEY not in text, path


def test_cpc_ir_default_tuning_and_ir_off():
    doc, args = cpc_doc("cpc_ir")
    for name in ("CONFLUENT_CPC_IR_PUSH_MAX_THREADS", "CONFLUENT_CPC_IR_PUSH_THREADS_PER_REMOTE_BROKER",
                 "CONFLUENT_CPC_IR_PUSH_MAX_MEMORY_BUFFER_BYTES"):
        doc["vars"].pop(name)
    server = obj(render_files(doc, "platform", args)[0], "Kafka")["spec"]["configOverrides"]["server"]
    assert [x for x in server if x.startswith(IR)] == [
        f"{IR}enable=true", f"{IR}push.max.threads=4", f"{IR}push.threads.per.remote.broker=1",
        f"{IR}push.max.memory.buffer.bytes=209715200"]
    doc["vars"]["CONFLUENT_CPC_INTELLIGENT_REPLICATION"] = "false"
    kafka = obj(render_files(doc, "platform", args)[0], "Kafka")
    assert not [x for x in kafka["spec"]["configOverrides"]["server"] if x.startswith(IR)]
    assert CHECKSUM_KEY in kafka["spec"]["podTemplate"]["annotations"]  # CPC still on: license roll


def test_cpc_on_without_checksum_has_no_annotations():
    doc, args = cpc_doc("cpc_ir")
    doc["vars"].pop("CFO_LICENSE_CHECKSUM")
    files, _ = render_files(doc, "platform", args)
    assert "annotations" not in obj(files, "Kafka")["spec"]["podTemplate"]


def test_cpc_ir_validation_errors():
    doc, args = cpc_doc("cpc_ir")
    doc["vars"]["CONFLUENT_CPC_IR_PUSH_THREADS_PER_REMOTE_BROKER"] = "9"
    assert any("must be <= CONFLUENT_CPC_IR_PUSH_MAX_THREADS=8" in e for e in errors_of(doc, "platform", args))
    doc, args = cpc_doc("cpc_ir")
    doc["vars"]["CONFLUENT_CPC_IR_PUSH_MAX_THREADS"] = "many"
    assert "CONFLUENT_CPC_IR_PUSH_MAX_THREADS='many' is not an integer" in errors_of(doc, "platform", args)
    doc, args = cpc_doc("cpc_ir")
    doc["vars"]["CFO_LICENSE_CHECKSUM"] = "not-a-digest"
    assert "CFO_LICENSE_CHECKSUM must be a lowercase sha256 hex digest" in errors_of(doc, "platform", args)


def test_cpc_mt_fields():
    doc, args = cpc_doc("cpc_mt")
    files, manifest = render_files(doc, "platform", args)
    kafka, kraft = obj(files, "Kafka"), obj(files, "KRaftController")
    assert kafka["spec"]["multiTenant"] == {"enabled": True, "createTenantNameServices": True}
    assert kraft["spec"]["authorization"] == kafka["spec"]["authorization"] == {
        "type": "rbac", "superUsers": ["User:confluent-admin", "User:mds-admin"]}
    mds = kraft["spec"]["dependencies"]["mdsKafkaCluster"]
    assert mds["bootstrapEndpoint"] == "kafka.confluent.svc.cluster.local:9071"
    assert mds["authentication"] == {"type": "plain", "jaasConfig": {"secretRef": "confluent-sasl-cfk-client"}}
    assert mds["tls"] == {"enabled": True, "secretRef": "confluent-kafka-internal-tls"}
    assert kraft["spec"]["dependencies"]["metricsClient"]  # kept
    assert any("staticForHostBasedRouting" in w and "OpenShift routes" in w for w in manifest["warnings"])
    doc["vars"]["CONFLUENT_CPC_MT_CREATE_TENANT_NAME_SERVICES"] = "false"
    assert obj(render_files(doc, "platform", args)[0], "Kafka")["spec"]["multiTenant"] == {"enabled": True}


def test_cpc_mt_prerequisite_errors():
    data = fixture("mds_ldap")
    doc = copy.deepcopy(data["input"])
    doc["vars"].update({"CONFLUENT_PRIVATE_CLOUD_ENABLED": "true", "CONFLUENT_CPC_MULTI_TENANCY": "true",
                        "CONFLUENT_BROKER_REPLICAS": "1", "CONFLUENT_REPLICATION_FACTOR": "1",
                        "CONFLUENT_MIN_INSYNC_REPLICAS": "1"})
    errs = errors_of(doc, "platform", data["renders"][0].get("args"))
    assert any(e.startswith("CONFLUENT_CPC_MULTI_TENANCY=true needs CONFLUENT_SASL_PROTOCOL=SASL_SSL") for e in errs)
    assert any(e.startswith("CONFLUENT_CPC_MULTI_TENANCY=true needs CONFLUENT_EXTERNAL_KAFKA_ENABLED=true")
               for e in errs)
    assert "CONFLUENT_CPC_MULTI_TENANCY=true needs CONFLUENT_BROKER_REPLICAS >= 3 (got 1)" in errs
    doc, args = cpc_doc("cpc_mt")
    doc["vars"]["CONFLUENT_MDS_ENABLED"] = "false"
    errs = errors_of(doc, "platform", args)
    assert any(e.startswith("CONFLUENT_CPC_MULTI_TENANCY=true needs CONFLUENT_MDS_ENABLED=true") for e in errs)


def test_cpc_license_key_never_reaches_the_renderer():
    assert "CONFLUENT_CPC_LICENSE_KEY" not in cfk.ALLOWED_INPUT_VARS
    assert cfk.SECRET_VAR_RE.search("CONFLUENT_CPC_LICENSE_KEY")
    assert CPC_VARS | {"CFO_LICENSE_CHECKSUM"} <= cfk.ALLOWED_INPUT_VARS
    listed = subprocess.run([sys.executable, str(HELPERS / "confluent_cfk_render.py"), "list-inputs"],
                            capture_output=True, text=True, check=True).stdout.split()
    assert "CONFLUENT_CPC_LICENSE_KEY" not in listed and "CFO_LICENSE_CHECKSUM" in listed
    doc = cfk.input_from_env({"PROJECT_CONFLUENT_SERVER": "confluent", "CONFLUENT_CPC_LICENSE_KEY": "SECRET",
                              "CONFLUENT_PRIVATE_CLOUD_ENABLED": "true"}, {})
    assert "CONFLUENT_CPC_LICENSE_KEY" not in doc["vars"] and "SECRET" not in json.dumps(doc)
    doc, args = cpc_doc("cpc_ir")
    doc["vars"]["CONFLUENT_CPC_LICENSE_KEY"] = "SECRET"
    assert "secret values must never reach the renderer: CONFLUENT_CPC_LICENSE_KEY" in errors_of(doc, "platform", args)


# ------------------------------------------------------------------------------
# confluent_operator_config.check (notebook warnings, cfo_check_config)
# ------------------------------------------------------------------------------
def _cfg_values(**extra):
    values = {"CONFLUENT_DEPLOY_MODE": "operator", "CONFLUENT_VERSION": "8.4.0", "CONFLUENT_C3_VERSION": "2.7.0",
              "PROJECT_CONFLUENT_SERVER": "confluent", "CONFLUENT_BROKER_REPLICAS": "3"}
    values.update(extra)
    return values


def test_operator_config_cpc_rules():
    assert CPC_VARS <= cfg.ALLOWED_VARS and "CONFLUENT_CPC_LICENSE_KEY" not in cfg.ALLOWED_VARS
    base = cfg.check(_cfg_values(), scope="platform", license_present=True)
    off = cfg.check(_cfg_values(CONFLUENT_PRIVATE_CLOUD_ENABLED="false", CONFLUENT_CPC_MULTI_TENANCY="true",
                                CONFLUENT_CPC_IR_PUSH_MAX_THREADS="x"), scope="platform", license_present=True)
    assert off == base
    on = cfg.check(_cfg_values(CONFLUENT_PRIVATE_CLOUD_ENABLED="true", CONFLUENT_CPC_MULTI_TENANCY="true",
                               CONFLUENT_BROKER_REPLICAS="1", CONFLUENT_CPC_IR_PUSH_THREADS_PER_REMOTE_BROKER="5"),
                   scope="platform", license_present=True)
    new = [e for e in on["errors"] if e not in base["errors"]]
    assert len(new) == 5, new  # threads, MDS, SASL_SSL, external, replicas
    assert cfg.CPC_MT_ROUTE_WARNING in on["warnings"]
    ok = cfg.check(_cfg_values(CONFLUENT_PRIVATE_CLOUD_ENABLED="true", CONFLUENT_CPC_MULTI_TENANCY="true",
                               CONFLUENT_MDS_ENABLED="true", CONFLUENT_SASL_ENABLED="true",
                               CONFLUENT_SASL_PROTOCOL="SASL_SSL", CONFLUENT_EXTERNAL_KAFKA_ENABLED="true"),
                   scope="platform", license_present=True)
    assert not [e for e in ok["errors"] if "CPC" in e]


# ------------------------------------------------------------------------------
# Full installer: private-cloud step
# ------------------------------------------------------------------------------
STEP_RE = re.compile(r"^\[INFO\]   \[(run |skip|off )\] (\S+)", re.MULTILINE)
CPC_BLOCK = (
    "# >>> confluent private cloud (added by promote_instance_to_confluent_private_cloud) >>>\n"
    'export CONFLUENT_PRIVATE_CLOUD_ENABLED="true"\n'
    'export CONFLUENT_CPC_CHAIN="true"\n'
    "# <<< confluent private cloud (added by promote_instance_to_confluent_private_cloud) <<<\n"
)


@pytest.mark.parametrize("mode", ["operator", "scripts"])
def test_full_installer_lists_private_cloud_only_when_configured(run, mode):  # noqa: F811
    ensure_cpc_helper(run.tree)
    cmd = f"zsh {P}/full_installprocess-confluent_platform.sh --list-steps"
    r0 = run(cmd, mode=mode)
    assert r0.returncode == 0, r0.stdout + r0.stderr
    steps0 = [s for _, s in STEP_RE.findall(r0.stdout)]
    assert "private-cloud" not in steps0 and "private" not in r0.stdout.lower()

    r = run(cmd, mode=mode, extra_vars=CPC_BLOCK)
    assert r.returncode == 0, r.stdout + r.stderr
    found = STEP_RE.findall(r.stdout)
    steps = [s for _, s in found]
    i = steps.index("private-cloud")
    assert steps[i - 1] == "instance-details" and steps[i + 1] == "iceberg"
    assert dict((s, t) for t, s in found)["private-cloud"] == "run "
    assert [s for s in steps if s != "private-cloud"] == steps0
    assert r.calls == []

    r = run(cmd, mode=mode, extra_vars=CPC_BLOCK.replace('CHAIN="true"', 'CHAIN="false"'))
    assert dict((s, t) for t, s in STEP_RE.findall(r.stdout))["private-cloud"] == "off "
    r = run(cmd, mode=mode, extra_vars=CPC_BLOCK, env={"DO_CPC_ADDON": "false"})
    assert dict((s, t) for t, s in STEP_RE.findall(r.stdout))["private-cloud"] == "off "
    # registered also when CPC is configured but switched off (the promote/deactivate chain decides)
    r = run(cmd, mode=mode, extra_vars=CPC_BLOCK.replace('ENABLED="true"', 'ENABLED="false"'))
    assert "private-cloud" in [s for _, s in STEP_RE.findall(r.stdout)]


def test_full_installer_private_cloud_command():
    text = (REPO / P / "full_installprocess-confluent_platform.sh").read_text()
    assert ('"${SCRIPT_DIR}/promote_instance_to_confluent_private_cloud/full_installprocess-confluent_private_cloud.sh" '
            "\\\n        --from-platform-chain") in text


# ------------------------------------------------------------------------------
# Scripts mode 1.1: broker env snippet
# ------------------------------------------------------------------------------
def _snippet_11():
    text = INSTALL_11.read_text()
    start = text.index('_license_env=""\n')
    end = text.index("unset _cpc_helpers _license_value\n") + len("unset _cpc_helpers _license_value\n")
    return text[start:end]


@pytest.fixture
def helper_tree(tmp_path):
    tree = tmp_path / "repo"
    shutil.copytree(HELPERS, tree / "src/helpers", ignore=shutil.ignore_patterns("__pycache__"))
    ensure_cpc_helper(tree)
    (tree / ".venv").symlink_to(REPO / ".venv")
    return tree


def _zsh(script, env, tmp_path, extra_path=None):
    full = {"PATH": f"{extra_path + ':' if extra_path else ''}/usr/bin:/bin", "HOME": str(tmp_path),
            "TMPDIR": str(tmp_path)}
    full.update(env)
    return subprocess.run(["zsh", "-c", script], env=full, capture_output=True, text=True, timeout=60, check=False)


def _license_env(helper_tree, tmp_path, env):
    script = ("set -euo pipefail\n_nl=$'\\n'\n" + _snippet_11() + "print -rn -- \"${_license_env}\"\n")
    return _zsh(script, {"_CP4D_REPO_ROOT": str(helper_tree), **env}, tmp_path)


def test_1_1_broker_env_identical_without_cpc(helper_tree, tmp_path):
    expected = "\n            - name: KAFKA_CONFLUENT_LICENSE\n              value: 'PLATFORM-KEY'"
    for env in ({}, {"CONFLUENT_PRIVATE_CLOUD_ENABLED": "false", "CONFLUENT_CPC_LICENSE_KEY": "CPC-KEY",
                     "CONFLUENT_CPC_MULTI_TENANCY": "true"}):
        r = _license_env(helper_tree, tmp_path, {"CONFLUENT_LICENSE_KEY": "PLATFORM-KEY", **env})
        assert r.returncode == 0, r.stderr
        assert r.stdout == expected and r.stderr == ""
    r = _license_env(helper_tree, tmp_path, {"CONFLUENT_LICENSE_KEY": ""})
    assert r.returncode == 0 and r.stdout == ""
    # the StatefulSet still interpolates the variable at the same place
    assert "value: '${_broker_protocol_map}'${_broker_mds_env}${_broker_external_env}${_license_env}\n" \
        in INSTALL_11.read_text()


def test_1_1_broker_env_with_cpc(helper_tree, tmp_path):
    env = {"CONFLUENT_LICENSE_KEY": "PLATFORM-KEY", "CONFLUENT_PRIVATE_CLOUD_ENABLED": "true",
           "CONFLUENT_CPC_LICENSE_KEY": "CPC-KEY", "CONFLUENT_CPC_INTELLIGENT_REPLICATION": "true"}
    r = _license_env(helper_tree, tmp_path, env)
    assert r.returncode == 0, r.stderr
    out = r.stdout
    assert out.startswith("\n            - name: KAFKA_CONFLUENT_LICENSE\n              value: 'CPC-KEY'\n")
    assert "PLATFORM-KEY" not in out
    assert "            - name: KAFKA_CONFLUENT_INTELLIGENT_REPLICATION_ENABLE\n              value: 'true'" in out
    assert "\n\n" not in out and not out.endswith("\n")
    env_list = yaml.safe_load("env:" + out)["env"]
    assert env_list[0]["name"] == "KAFKA_CONFLUENT_LICENSE"
    # IR off: license line only
    r = _license_env(helper_tree, tmp_path, {**env, "CONFLUENT_CPC_INTELLIGENT_REPLICATION": "false"})
    assert r.stdout == "\n            - name: KAFKA_CONFLUENT_LICENSE\n              value: 'CPC-KEY'"
    # MT in scripts mode: a warning, the install goes on
    r = _license_env(helper_tree, tmp_path, {**env, "CONFLUENT_CPC_MULTI_TENANCY": "true"})
    assert r.returncode == 0
    assert "[WARN] CONFLUENT_CPC_MULTI_TENANCY=true: Multi-Tenancy needs operator mode" in r.stdout


def test_1_1_without_cpc_helper_behaves_as_off(helper_tree, tmp_path):
    (helper_tree / CPC_HELPER).unlink()
    r = _license_env(helper_tree, tmp_path, {"CONFLUENT_LICENSE_KEY": "PLATFORM-KEY",
                                             "CONFLUENT_PRIVATE_CLOUD_ENABLED": "true",
                                             "CONFLUENT_CPC_LICENSE_KEY": "CPC-KEY"})
    assert r.returncode == 0, r.stderr
    assert r.stdout == "\n            - name: KAFKA_CONFLUENT_LICENSE\n              value: 'PLATFORM-KEY'"


# ------------------------------------------------------------------------------
# Operator mode: license key + checksum
# ------------------------------------------------------------------------------
def _op(helper_tree, tmp_path, body, env):
    (helper_tree / "scripts").mkdir(exist_ok=True)
    if not (helper_tree / "scripts/operator_install_helpers.sh").exists():
        shutil.copy2(REPO / "scripts/operator_install_helpers.sh", helper_tree / "scripts/operator_install_helpers.sh")
    bin_dir = tmp_path / "bin"
    if not bin_dir.exists():
        bin_dir.mkdir()
        for name in ("oc", "kubectl", "helm", "sleep"):
            (bin_dir / name).symlink_to(FAKE_TOOL)
    script = f'source "{helper_tree}/src/helpers/confluent_operator_helpers.sh"\n' + body
    full = {"_CP4D_REPO_ROOT": str(helper_tree), "FAKE_LOG": str(tmp_path / "calls.log"),
            "MCM_STATE_FILE": str(tmp_path / "mcm.sh"), "MCM_CLUSTER_ROOT": str(tmp_path / "cluster"),
            "ENV_TARGET_FILE": str(tmp_path / "confluent_vars.sh"), "PROJECT_CONFLUENT_SERVER": "confluent",
            "FAKE_OC_GET_DEFAULT": "absent", **env}
    return _zsh(script, full, tmp_path, extra_path=str(bin_dir))


RENDER_PROBE = r"""
cfo_live_json() { print -r -- '{}' > "$2"; }
cfo_python() {
    case "$2" in
        list-inputs) print -r -- CFO_LICENSE_CHECKSUM ;;
        input-from-env) print -r -- "CK=${CFO_LICENSE_CHECKSUM-unset}" >&2; print -r -- '{}' ;;
        *) return 1 ;;
    esac
}
cfo_render platform "$TMPDIR/out" 2>&1 | grep '^CK=' || true
print -r -- "after=${CFO_LICENSE_CHECKSUM-unset}"
"""


def test_operator_license_key_and_checksum(helper_tree, tmp_path):
    body = '_cfo_license_key; print -r -- "key=${REPLY}"\n' + RENDER_PROBE
    r = _op(helper_tree, tmp_path, body, {"CONFLUENT_LICENSE_KEY": "PLATFORM-KEY"})
    assert r.returncode == 0, r.stderr
    assert r.stdout.splitlines() == ["key=PLATFORM-KEY", "CK=unset", "after=unset"]
    r = _op(helper_tree, tmp_path, body, {"CONFLUENT_LICENSE_KEY": "PLATFORM-KEY",
                                          "CONFLUENT_PRIVATE_CLOUD_ENABLED": "true",
                                          "CONFLUENT_CPC_LICENSE_KEY": "CPC-KEY"})
    assert r.returncode == 0, r.stderr
    digest = hashlib.sha256(b"CPC-KEY").hexdigest()
    assert r.stdout.splitlines() == ["key=CPC-KEY", f"CK={digest}", "after=unset"]
    assert "CPC-KEY" not in r.stderr


def test_operator_license_secret_uses_cpc_key(helper_tree, tmp_path):
    body = 'cfo_ensure_license_secret confluent; print -r -- "present=${CFO_LICENSE_PRESENT}"\n'
    env = {"CONFLUENT_LICENSE_KEY": "", "CONFLUENT_PRIVATE_CLOUD_ENABLED": "true", "CONFLUENT_CPC_LICENSE_KEY": "K"}
    r = _op(helper_tree, tmp_path, body, env)
    assert "present=true" in r.stdout, r.stdout + r.stderr
    calls = (tmp_path / "calls.log").read_text()
    assert "confluent-license" in calls and "No CONFLUENT_LICENSE_KEY" not in r.stderr
    (tmp_path / "calls.log").unlink()
    r = _op(helper_tree, tmp_path, body, {**env, "CONFLUENT_PRIVATE_CLOUD_ENABLED": "false"})
    assert "present=false" in r.stdout, r.stdout + r.stderr


def test_uninstallers_guard_cpc_on_cpc_configured():
    scripts_x0 = (REPO / P / "utility_scripts_confluent_platform/x.0_confluent_uninstall.sh").read_text()
    op_x0 = (REPO / P / "utility_scripts_confluent_platform/operator/x.0_confluent_uninstall.sh").read_text()
    # --help of the scripts-mode x.0 prints fixed lines 19-45: the header must not move.
    assert scripts_x0.splitlines()[18] == "# " + "=" * 78
    assert scripts_x0.splitlines()[19] == "# Confluent Platform - uninstall"
    for text in (scripts_x0, op_x0):
        assert "cpc_configured" in text
    assert "app.kubernetes.io/component=cpc-gateway" in scripts_x0
    assert "logicalkafkaclusters.platform.confluent.io" in op_x0 and "gateways.platform.confluent.io" in op_x0
