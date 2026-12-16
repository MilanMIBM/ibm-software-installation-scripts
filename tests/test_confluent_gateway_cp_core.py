"""Confluent Gateway on plain CP (wave-2 contract .claude/plans/confluent-addons-wave2/README.md section 3): core.

confluent_cpc.py flavor cp, src/helpers/confluent_gateway_helpers.sh, and the CPC wrappers in cpc_scripts_lib.sh
(identical behaviour to the CPC add-on commit b08ad3c). Offline only: no cluster, fake oc.
"""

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
sys.path.insert(0, str(REPO))

from src.helpers import confluent_cpc as cpc  # noqa: E402

HELPERS = REPO / "src/helpers/confluent_gateway_helpers.sh"
PY = REPO / ".venv/bin/python"
PYTHON = str(PY if PY.exists() else sys.executable)
BASE_ENV = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp")}
FAKE_TOOL = REPO / "tests/fakes/confluent/fake_tool.py"
CPC_REF = "b08ad3c"   # the CPC add-on commit: the wrappers must behave as its cpc_scripts_lib.sh did
LIB = "scripts/install_confluent_platform/promote_instance_to_confluent_private_cloud/cpc_scripts_lib.sh"
SECRET = "GW-SECRET-KEY-xyz.987"


def zsh(script, **env):
    return subprocess.run(["zsh", "-f", "-c", f"source {HELPERS}; {script}"], capture_output=True, text=True,
                          env={**BASE_ENV, **env}, timeout=30)


def _doc(live=None, **vars_):
    base = {"PROJECT_CONFLUENT_SERVER": "conf", "CONFLUENT_GATEWAY_ENABLED": "true"}
    return {"vars": {**base, **vars_},
            "live": {"license_present": True, "pull_secret_present": False, "cfk_init_image": None, **(live or {})}}


# ------------------------------------------------------------------------------
# confluent_cpc.py flavor cp
# ------------------------------------------------------------------------------
def test_render_cp_scripts():
    objs = cpc.render_gateway(_doc(CONFLUENT_BROKER_REPLICAS="3"), "scripts", "cp")
    assert [(o["kind"], o["metadata"]["name"]) for o in objs] == [
        ("ConfigMap", "cp-gateway-config"), ("Deployment", "cp-gateway"), ("Service", "cp-gateway")]
    cm, dep, svc = objs
    for o in objs:
        assert o["metadata"]["labels"]["app.kubernetes.io/component"] == "confluent-gateway"
        assert o["metadata"]["labels"]["app.kubernetes.io/name"] == "cp-gateway"
    assert dep["spec"]["selector"]["matchLabels"] == {"app.kubernetes.io/name": "cp-gateway",
                                                      "app.kubernetes.io/component": "confluent-gateway"}
    c = dep["spec"]["template"]["spec"]["containers"][0]
    assert c["image"] == "docker.io/confluentinc/confluent-gateway:1.4.0"
    env = {e["name"]: e for e in c["env"]}
    assert env["GATEWAY_LICENSES"]["valueFrom"]["secretKeyRef"] == {"name": "confluent-gateway-cp-licenses",
                                                                    "key": "licenses.txt"}
    gw = yaml.safe_load(cm["data"]["gateway.yaml"])["gateway"]
    assert gw["name"] == "cp-gateway"
    assert gw["routes"][0]["endpoint"] == "cp-gateway.conf.svc.cluster.local:19092"
    assert "security" not in gw["routes"][0]   # passthrough: the brokers authenticate the client
    assert [p["port"] for p in svc["spec"]["ports"]] == [19092, 19093, 19094, 19095, 9190]
    assert c["resources"] == {"requests": {"cpu": "2", "memory": "4Gi"}, "limits": {"cpu": "4", "memory": "8Gi"}}
    assert "runAsUser" not in json.dumps(dep)


def test_render_cp_operator_and_trial():
    objs = cpc.render_gateway(_doc({"license_present": False, "pull_secret_present": True},
                                   CONFLUENT_PULL_SECRET="pull", CFO_OWNER_ID="o.conf",
                                   CONFLUENT_GATEWAY_NAME="gw2", CONFLUENT_GATEWAY_REPLICAS="1",
                                   CONFLUENT_GATEWAY_EXPOSE="loadbalancer",
                                   CONFLUENT_GATEWAY_IMAGE="reg.example.com/cg:9",
                                   CONFLUENT_GATEWAY_INIT_IMAGE="reg.example.com/init:1"), "operator", "cp")
    assert len(objs) == 1
    gw = objs[0]
    assert (gw["kind"], gw["metadata"]["name"]) == ("Gateway", "gw2")
    assert gw["metadata"]["labels"]["app.kubernetes.io/component"] == "confluent-gateway"
    spec = gw["spec"]
    assert spec["image"] == {"application": "reg.example.com/cg:9", "init": "reg.example.com/init:1",
                             "pullSecretRef": ["pull"]}
    assert "envVars" not in spec["podTemplate"]          # trial: no GATEWAY_LICENSES
    assert spec["replicas"] == 1 and spec["externalAccess"] == {"type": "loadBalancer"}
    assert spec["routes"][0]["endpoint"] == "gw2.conf.svc.cluster.local:19092"
    assert spec["routes"][0]["security"] == {"client": {"authentication": {"type": "none"}}}


def test_cp_ignores_cpc_vars_and_cpc_ignores_cp_vars():
    cp_only = cpc.render_gateway(_doc(CONFLUENT_CPC_GATEWAY_PORT="20000"), "scripts", "cp")
    assert yaml.safe_load(cp_only[0]["data"]["gateway.yaml"])["gateway"]["routes"][0]["endpoint"].endswith(":19092")
    doc = {"vars": {"PROJECT_CONFLUENT_SERVER": "conf", "CONFLUENT_CPC_GATEWAY_ENABLED": "true"},
           "live": {"license_present": True}}
    plain = cpc.render_gateway(doc, "scripts")
    with_cp = cpc.render_gateway({**doc, "vars": {**doc["vars"], "CONFLUENT_GATEWAY_NAME": "x",
                                                  "CONFLUENT_GATEWAY_PORT": "1"}}, "scripts")
    assert plain == with_cp
    assert plain[1]["metadata"]["labels"]["app.kubernetes.io/component"] == "cpc-gateway"


@pytest.mark.parametrize("vars_,needle", [
    ({"CONFLUENT_GATEWAY_EXPOSE": "route"}, "CONFLUENT_GATEWAY_EXPOSE='route'"),
    ({"CONFLUENT_GATEWAY_NAME": "Bad_Name"}, "CONFLUENT_GATEWAY_NAME='Bad_Name'"),
    ({"CONFLUENT_GATEWAY_ADMIN_PORT": "19093"}, "CONFLUENT_GATEWAY_ADMIN_PORT=19093 collides"),
    ({"CONFLUENT_GATEWAY_MEM_LIMIT": "8 GB"}, "CONFLUENT_GATEWAY_MEM_LIMIT='8 GB'"),
    ({"CONFLUENT_PRIVATE_CLOUD_ENABLED": "true", "CONFLUENT_CPC_GATEWAY_ENABLED": "true",
      "CONFLUENT_GATEWAY_NAME": "confluent-gateway"}, "also the Confluent Private Cloud gateway's name"),
    ({"CONFLUENT_PRIVATE_CLOUD_ENABLED": "true", "CONFLUENT_CPC_GATEWAY_ENABLED": "true",
      "CONFLUENT_GATEWAY_LICENSE_SECRET": "confluent-gateway-licenses"}, "license secret"),
])
def test_check_cp_errors_and_render_refuses(vars_, needle):
    result = cpc.check_cp({"CONFLUENT_GATEWAY_ENABLED": "true", **vars_}, license_present=True)
    assert any(needle in e for e in result["errors"]), result
    with pytest.raises(cpc.CpcError):
        cpc.render_gateway(_doc(**vars_), "scripts", "cp")


def test_check_cp_warnings_and_off():
    assert cpc.check_cp({}) == {"errors": [], "warnings": []}
    assert cpc.check_cp({"CONFLUENT_GATEWAY_ENABLED": "false", "CONFLUENT_GATEWAY_EXPOSE": "bad"})["errors"] == []
    on = {"CONFLUENT_GATEWAY_ENABLED": "true"}
    assert any("trial mode" in w for w in cpc.check_cp(on)["warnings"])
    platform_key = cpc.check_cp(on, license_present=True)["warnings"]
    assert any("Gateway add-on entitlement" in w for w in platform_key)
    assert cpc.check_cp(on, license_present=True, gateway_license_present=True)["warnings"] == []
    # CPC on, different names: works, with a warning; CPC block absent means CPC off (no default "true").
    cpc_on = cpc.check_cp({**on, "CONFLUENT_PRIVATE_CLOUD_ENABLED": "true", "CONFLUENT_CPC_GATEWAY_ENABLED": "true"},
                          True, True)
    assert cpc_on["errors"] == [] and any("Private Cloud is enabled" in w for w in cpc_on["warnings"])
    assert any("8.4" in w for w in cpc.check_cp({**on, "CONFLUENT_VERSION": "7.9.0"}, True, True)["warnings"])
    assert any("SASL_SSL" in w for w in cpc.check_cp({**on, "CONFLUENT_SASL_ENABLED": "true",
                                                      "CONFLUENT_SASL_PROTOCOL": "SASL_SSL"}, True, True)["warnings"])
    assert any("not true|false" in w for w in cpc.check_cp({"CONFLUENT_GATEWAY_CHAIN": "yes"})["warnings"])


def test_check_gateway_cp_notebook_signature():
    out = cpc.check_gateway_cp({"CONFLUENT_GATEWAY_ENABLED": "true", "CONFLUENT_GATEWAY_EXPOSE": "x",
                                "CONFLUENT_GATEWAY_LICENSE_KEY": "SHOULD-BE-IGNORED",
                                "CONFLUENT_GATEWAY_LICENSE_KEY_present": True})
    assert all(isinstance(i, tuple) and i[0] in ("error", "warn") for i in out)
    assert ("error", "CONFLUENT_GATEWAY_EXPOSE='x' must be one of internal|loadbalancer|nodeport") in out
    assert not any("trial" in m for _, m in out)
    assert "SHOULD-BE-IGNORED" not in json.dumps(out)
    assert any("trial" in m for _, m in cpc.check_gateway_cp({"CONFLUENT_GATEWAY_ENABLED": True}))
    assert cpc.check_gateway_cp({}) == []


def _cli(*args, stdin=None, env=None):
    return subprocess.run([PYTHON, "-I", str(REPO / "src/helpers/confluent_cpc.py"), *args], input=stdin,
                          capture_output=True, text=True, env={**BASE_ENV, **(env or {})}, timeout=30)


def test_cli_flavor_cp(tmp_path):
    names = _cli("list-inputs", "--flavor", "cp").stdout.split()
    assert "CONFLUENT_GATEWAY_PORT" in names and "CONFLUENT_CPC_GATEWAY_NAME" in names
    assert not [n for n in names if n.endswith("_KEY")]
    assert _cli("list-inputs").stdout.split() == sorted(cpc.ALLOWED_INPUT_VARS)
    env = {"PROJECT_CONFLUENT_SERVER": "conf", "CONFLUENT_GATEWAY_ENABLED": "true", "CONFLUENT_LICENSE_KEY": SECRET}
    r = _cli("input-from-env", "--flavor", "cp", env=env)
    assert r.returncode == 0 and SECRET not in r.stdout
    doc = json.loads(r.stdout)
    assert doc["live"]["license_present"] is True and doc["live"]["gateway_license_present"] is False
    out = tmp_path / "gw"
    r = _cli("render-gateway", "--flavor", "cp", "--mode", "operator", "--out", str(out), stdin=json.dumps(doc))
    assert r.returncode == 0, r.stderr
    assert [m["file"] for m in json.loads(r.stdout)] == ["01-gateway-cp-gateway.yaml"]
    r = _cli("check", "--flavor", "cp", "--from-env", "--json", env={**env, "CONFLUENT_GATEWAY_EXPOSE": "bad"})
    assert r.returncode == 1 and json.loads(r.stdout)["errors"]
    r = _cli("check", "--flavor", "cp", "--from-env", "--license-present", "false", "--gateway-license-present",
             "false", env=env)
    assert r.returncode == 0 and "trial mode" in r.stdout


# ------------------------------------------------------------------------------
# confluent_gateway_helpers.sh
# ------------------------------------------------------------------------------
API = ("gw_configured gw_enabled gw_defaults gw_var gw_license_key gw_check_config gw_secret gw_render gw_apply "
       "gw_wait gw_present gw_delete gw_status gw_endpoints gw_license_mode")


def test_helpers_source_silently_and_define_the_api():
    r = subprocess.run(["zsh", "-f", "-c", f"source {HELPERS}; source {HELPERS}; for f in {API}; do "
                        "(( ${+functions[$f]} )) || echo MISSING $f; done"],
                       capture_output=True, text=True, env=BASE_ENV)
    assert r.returncode == 0 and r.stdout == "" and r.stderr == ""


def test_gw_configured_only_on_contract_vars():
    assert zsh("gw_configured").returncode == 1
    assert zsh("gw_configured", CONFLUENT_GATEWAY_DEPLOYED="true",
               CONFLUENT_GATEWAY_BOOTSTRAP_INTERNAL="x").returncode == 1
    assert zsh("gw_configured", CONFLUENT_GATEWAY_REPLICAS="").returncode == 0
    assert zsh("gw_enabled", CONFLUENT_GATEWAY_ENABLED=" TRUE ").returncode == 0
    assert zsh("gw_enabled", CONFLUENT_GATEWAY_ENABLED="false").returncode == 1


def test_gw_var_defaults_and_license():
    r = zsh("gw_var cp NAME; gw_var cpc NAME; gw_var cp LICENSE_SECRET; gw_var cp PORT", CONFLUENT_GATEWAY_PORT="1")
    assert r.stdout.split() == ["cp-gateway", "confluent-gateway", "confluent-gateway-cp-licenses", "1"]
    assert zsh("gw_license_key cp").stdout == ""
    assert zsh("gw_license_key cp", CONFLUENT_LICENSE_KEY="p").stdout.strip() == "p"
    assert zsh("gw_license_key cp", CONFLUENT_LICENSE_KEY="p", CONFLUENT_GATEWAY_LICENSE_KEY="g").stdout.strip() == "g"
    assert zsh("gw_license_key cp", CONFLUENT_GATEWAY_LICENSE_KEY="g", GW_TRIAL="true").stdout == ""
    assert zsh("gw_license_key cpc", CONFLUENT_CPC_LICENSE_KEY="c", CONFLUENT_GATEWAY_LICENSE_KEY="g").stdout.strip() == "c"
    r = zsh("gw_defaults cp; print -r -- ${+CONFLUENT_GATEWAY_ENABLED} $CONFLUENT_GATEWAY_NAME $CONFLUENT_GATEWAY_MEM_LIMIT",
            CONFLUENT_GATEWAY_NAME="keep")
    assert r.stdout.split() == ["0", "keep", "8Gi"]
    assert zsh("gw_defaults nope").returncode == 1


def test_gw_check_config_cp_never_passes_the_key():
    r = zsh("gw_check_config cp", PROJECT_CONFLUENT_SERVER="conf", CONFLUENT_GATEWAY_ENABLED="true",
            CONFLUENT_GATEWAY_LICENSE_KEY=SECRET, CONFLUENT_GATEWAY_EXPOSE="bad")
    assert r.returncode == 1 and "CONFLUENT_GATEWAY_EXPOSE='bad'" in r.stderr
    assert SECRET not in r.stdout + r.stderr
    ok = zsh("gw_check_config cp", CONFLUENT_GATEWAY_ENABLED="true", CONFLUENT_GATEWAY_LICENSE_KEY=SECRET)
    assert ok.returncode == 0 and ok.stdout == ""


# ------------------------------------------------------------------------------
# CPC wrappers: same output and the same oc calls as the b08ad3c library
# ------------------------------------------------------------------------------
def _git_show(path):
    r = subprocess.run(["git", "show", f"{CPC_REF}:{path}"], cwd=REPO, capture_output=True, text=True)
    if r.returncode != 0:
        pytest.skip(f"baseline {CPC_REF} not available")
    return r.stdout


@pytest.fixture(scope="module")
def lib_tree(tmp_path_factory):
    root = tmp_path_factory.mktemp("gw-lib")
    shutil.copytree(REPO / "src/helpers", root / "src/helpers",
                    ignore=shutil.ignore_patterns("__pycache__"))
    (root / ".venv").symlink_to(REPO / ".venv")
    lib_dir = root / Path(LIB).parent
    lib_dir.mkdir(parents=True)
    shutil.copy2(REPO / LIB, lib_dir / "current.sh")
    (lib_dir / "baseline.sh").write_text(_git_show(LIB))
    bindir = root / "bin"
    bindir.mkdir()
    for name in ("oc", "sleep"):
        (bindir / name).symlink_to(FAKE_TOOL)
    return root


SCENARIOS = {
    "apply-dry": "DRY_RUN=true cpcl_gateway_apply conf",
    "apply": "DRY_RUN=false cpcl_gateway_apply conf",
    "delete-dry": "DRY_RUN=true cpcl_gateway_delete conf",
    "delete": "DRY_RUN=false cpcl_gateway_delete conf",
    "status": "cpcl_gateway_status conf; print rc=$?",
    "present": "cpcl_gateway_present conf; print rc=$?",
    "endpoints": "cpcl_gateway_endpoints conf",
    "wait": "cpcl_gateway_wait conf; print rc=$?",
    "secret": "DRY_RUN=false cpcl_gateway_secret conf",
}
RESPONSES = [
    {"tool": "oc", "match": r"get gateways\.platform\.confluent\.io confluent-gateway .*jsonpath=\{\.status\.phase\}",
     "stdout": "RUNNING"},
    {"tool": "oc", "match": r"get gateways\.platform\.confluent\.io confluent-gateway .*-o name",
     "stdout": "gateway.platform.confluent.io/confluent-gateway\n"},
    {"tool": "oc", "match": r"get deployment confluent-gateway .*-o name", "stdout": "deployment.apps/confluent-gateway\n"},
    {"tool": "oc", "match": r"readyReplicas", "stdout": "3"},
    {"tool": "oc", "match": r"\.spec\.replicas", "stdout": "3"},
    {"tool": "oc", "match": r"get service confluent-gateway", "stdout": "service/confluent-gateway\n"},
    {"tool": "oc", "match": r"get services ", "stdout": "confluent-gateway|LoadBalancer|lb.example.com|31000\n"},
    {"tool": "oc", "match": r"^exec ", "rc": 127},
    {"tool": "oc", "match": r"get pods .*Ready", "stdout": "True True "},
]


def _run_lib(tree, which, script, mode, tmp_path, license_key):
    log = tmp_path / f"{which}.log"
    resp = tmp_path / f"{which}-resp.json"
    resp.write_text(json.dumps(RESPONSES))
    for stale in tmp_path.glob("*.counts"):
        stale.unlink()
    lib = tree / Path(LIB).parent / f"{which}.sh"
    body = (f"_CP4D_REPO_ROOT={tree}; source {tree}/src/helpers/confluent_helpers.sh; "
            f"source {tree}/src/helpers/confluent_cpc_helpers.sh; source {lib}; cpcl_defaults; {script}")
    env = {**BASE_ENV, "PATH": f"{tree}/bin:/usr/bin:/bin", "FAKE_LOG": str(log), "FAKE_RESPONSES": str(resp),
           "TMPDIR": f"{tmp_path}/", "PROJECT_CONFLUENT_SERVER": "conf", "CONFLUENT_DEPLOY_MODE": mode,
           "CONFLUENT_CPC_GATEWAY_ENABLED": "true", "CONFLUENT_PRIVATE_CLOUD_ENABLED": "true",
           "CFO_POLL_INTERVAL": "1", "CONFLUENT_ROLLOUT_TIMEOUT": "2s", "CONFLUENT_PULL_SECRET": "pull"}
    if license_key:
        env["CONFLUENT_CPC_LICENSE_KEY"] = license_key
    r = subprocess.run(["zsh", "-f", "-c", body], capture_output=True, text=True, env=env, timeout=60)
    calls = log.read_text() if log.exists() else ""
    norm = lambda s: re.sub(r"(cpc-(?:render|gw)\.)[A-Za-z0-9]+", r"\1X", s.replace(str(tmp_path), "<T>"))  # noqa: E731
    # The calls are compared as a sorted list: the three oc of the secret pipeline log in any order.
    return r.returncode, norm(r.stdout), norm(r.stderr), sorted(norm(calls).splitlines())


@pytest.mark.parametrize("mode", ["scripts", "operator"])
@pytest.mark.parametrize("name", sorted(SCENARIOS))
def test_cpc_wrappers_match_the_cpc_commit(lib_tree, tmp_path, mode, name):
    for key in ("", SECRET):
        base = _run_lib(lib_tree, "baseline", SCENARIOS[name], mode, tmp_path, key)
        cur = _run_lib(lib_tree, "current", SCENARIOS[name], mode, tmp_path, key)
        assert cur == base
        assert SECRET not in cur[1] + cur[2] + "".join(cur[3])
