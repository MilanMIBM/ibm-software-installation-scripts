"""Confluent Private Cloud add-on core: confluent_cpc_helpers.sh + confluent_cpc.py + the catalog entry.

Offline only: no cluster, no oc. Contract: .claude/plans/confluent-private-cloud-promotion/README.md section 4.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from src.helpers import confluent_cpc as cpc  # noqa: E402
from src.helpers.version_catalog import catalog_value  # noqa: E402

HELPERS = REPO / "src/helpers/confluent_cpc_helpers.sh"
PY = REPO / ".venv/bin/python"
PYTHON = str(PY if PY.exists() else sys.executable)
BASE_ENV = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": os.environ.get("HOME", "/tmp")}


def zsh(script, **env):
    r = subprocess.run(["zsh", "-f", "-c", f"source {HELPERS}; {script}"], capture_output=True, text=True,
                       env={**BASE_ENV, **env}, timeout=30)
    return r


def status(script, **env):
    return zsh(script, **env).returncode


# ------------------------------------------------------------------------------
# Shell helpers
# ------------------------------------------------------------------------------
def test_source_is_silent_and_defines_the_api():
    r = subprocess.run(["zsh", "-f", "-c", f"source {HELPERS}; source {HELPERS}; "
                        "for f in cpc_configured cpc_enabled cpc_flag cpc_license_key cpc_ir_enabled cpc_mt_enabled "
                        "cpc_gateway_enabled cpc_scripts_broker_env cpc_ir_overrides cpc_metadata_version "
                        "cpc_metadata_version_ok cpc_check_config; do (( ${+functions[$f]} )) || echo MISSING $f; done"],
                       capture_output=True, text=True, env=BASE_ENV)
    assert r.returncode == 0 and r.stdout == "" and r.stderr == ""


@pytest.mark.parametrize("value,expect", [("true", 0), (" TRUE ", 0), ("True", 0), ("false", 1), ("", 1),
                                          ("yes", 1)])
def test_cpc_enabled_truthiness(value, expect):
    assert status("cpc_enabled", CONFLUENT_PRIVATE_CLOUD_ENABLED=value) == expect


def test_cpc_configured_and_flags():
    assert status("cpc_configured") == 1
    assert status("cpc_configured", CONFLUENT_PRIVATE_CLOUD_ENABLED="") == 0
    assert status("cpc_flag CONFLUENT_CPC_X true") == 0
    assert status("cpc_flag CONFLUENT_CPC_X false") == 1
    assert status("cpc_flag CONFLUENT_CPC_X true", CONFLUENT_CPC_X="False") == 1
    on = {"CONFLUENT_PRIVATE_CLOUD_ENABLED": "true"}
    assert status("cpc_ir_enabled", **on) == 0
    assert status("cpc_ir_enabled", CONFLUENT_CPC_INTELLIGENT_REPLICATION="false", **on) == 1
    assert status("cpc_ir_enabled") == 1
    assert status("cpc_gateway_enabled", **on) == 1
    assert status("cpc_gateway_enabled", CONFLUENT_CPC_GATEWAY_ENABLED="true", **on) == 0
    assert status("cpc_mt_enabled", CONFLUENT_CPC_MULTI_TENANCY="true", **on) == 0
    assert status("cpc_mt_enabled", CONFLUENT_CPC_MULTI_TENANCY="true", CONFLUENT_DEPLOY_MODE="scripts", **on) == 1
    assert status("cpc_mt_enabled", CONFLUENT_CPC_MULTI_TENANCY="true") == 1


def test_reply_survives_every_query():
    calls = ["cpc_configured", "cpc_enabled", "cpc_flag CONFLUENT_CPC_GATEWAY_ENABLED false", "cpc_ir_enabled",
             "cpc_mt_enabled", "cpc_gateway_enabled", "cpc_license_key >/dev/null",
             "cpc_scripts_broker_env >/dev/null", "cpc_ir_overrides >/dev/null",
             "cpc_metadata_version_ok 4.1-IV1", "cpc_normalize_metadata_version 4_1_IV1 >/dev/null"]
    script = "; ".join(f"REPLY=keep; match=(m); {c}; print -r -- \"$REPLY $match\"" for c in calls)
    for env in ({}, {"CONFLUENT_PRIVATE_CLOUD_ENABLED": " true ", "CONFLUENT_CPC_MULTI_TENANCY": "true",
                     "CONFLUENT_CPC_GATEWAY_ENABLED": "true", "CONFLUENT_LICENSE_KEY": "k"}):
        assert zsh(script, **env).stdout.splitlines() == ["keep m"] * len(calls)


def test_license_fallback():
    assert zsh("cpc_license_key").stdout == ""
    assert zsh("cpc_license_key", CONFLUENT_LICENSE_KEY="plat").stdout == "plat\n"
    assert zsh("cpc_license_key", CONFLUENT_LICENSE_KEY="plat", CONFLUENT_CPC_LICENSE_KEY=" cpc ").stdout == "cpc\n"


IR_ENV_LINES = (
    "            - name: KAFKA_CONFLUENT_INTELLIGENT_REPLICATION_ENABLE\n"
    "              value: 'true'\n"
    "            - name: KAFKA_CONFLUENT_INTELLIGENT_REPLICATION_PUSH_MAX_THREADS\n"
    "              value: '6'\n"
    "            - name: KAFKA_CONFLUENT_INTELLIGENT_REPLICATION_PUSH_THREADS_PER_REMOTE_BROKER\n"
    "              value: '1'\n"
    "            - name: KAFKA_CONFLUENT_INTELLIGENT_REPLICATION_PUSH_MAX_MEMORY_BUFFER_BYTES\n"
    "              value: '209715200'\n"
)


def test_scripts_broker_env_on_off():
    on = zsh("cpc_scripts_broker_env", CONFLUENT_PRIVATE_CLOUD_ENABLED="true", CONFLUENT_CPC_IR_PUSH_MAX_THREADS="6")
    assert on.stdout == IR_ENV_LINES and on.returncode == 0
    # Slots into the broker env list after _license_env: valid YAML at the same indentation.
    doc = yaml.safe_load("env:\n            - name: A\n              value: 'x'\n" + on.stdout)
    assert [e["name"] for e in doc["env"]][1] == "KAFKA_CONFLUENT_INTELLIGENT_REPLICATION_ENABLE"
    for env in ({}, {"CONFLUENT_PRIVATE_CLOUD_ENABLED": "true", "CONFLUENT_CPC_INTELLIGENT_REPLICATION": "false"}):
        off = zsh("cpc_scripts_broker_env; cpc_ir_overrides", **env)
        assert off.stdout == "" and off.returncode == 0


def test_ir_overrides():
    r = zsh("cpc_ir_overrides", CONFLUENT_PRIVATE_CLOUD_ENABLED="true",
            CONFLUENT_CPC_IR_PUSH_MAX_MEMORY_BUFFER_BYTES="1048576")
    assert r.stdout.splitlines() == [
        "confluent.intelligent.replication.enable=true",
        "confluent.intelligent.replication.push.max.threads=4",
        "confluent.intelligent.replication.push.threads.per.remote.broker=1",
        "confluent.intelligent.replication.push.max.memory.buffer.bytes=1048576",
    ]


@pytest.mark.parametrize("v,ok", [("4.1-IV1", 0), ("4_1_IV1", 0), ("4.2-IV0", 0), ("5.0-IV0", 0), ("4.1-IV3", 0),
                                  ("4.1-IV0", 1), ("4.0-IV3", 1), ("3.9-IV0", 1), ("junk", 1), ("", 1),
                                  ("4.4-IV2A", 0), ("4.1-IV0A", 1), ("UNKNOWN", 1)])
def test_metadata_version_compare(v, ok):
    assert status(f"cpc_metadata_version_ok '{v}'") == ok


def test_metadata_version_parse_and_no_cluster():
    out = ("Feature: kraft.version\tSupportedMinVersion: 0\tSupportedMaxVersion: 1\tFinalizedVersionLevel: 1\tEpoch: 7\n"
           "Feature: metadata.version\tSupportedMinVersion: 3.3-IV3\tSupportedMaxVersion: 4.1-IV1\t"
           "FinalizedVersionLevel: 4.1-IV1\tEpoch: 7\n")
    r = subprocess.run(["zsh", "-f", "-c", f"source {HELPERS}; _cpc_parse_features"], input=out,
                       capture_output=True, text=True, env=BASE_ENV)
    assert r.stdout == "4.1-IV1\n"
    assert zsh("cpc_normalize_metadata_version 4_1_IV1").stdout == "4.1-IV1\n"
    # oc is a stub that fails: nothing printed, status 0.
    r = zsh("oc() { return 1; }; cpc_metadata_version ns1; echo rc=$?", CONFLUENT_DEPLOY_MODE="scripts")
    assert r.stdout == "rc=0\n"


def test_metadata_version_cp_server_level_falls_back_to_broker_log():
    # Live itz-bqahlr (CP 8.4.1): the Apache tool prints "UNKNOWN 0" for the
    # cp-server level 4.4-IV2A; the broker log carries the real level.
    features = ("Feature: metadata.version  SupportedMinVersion: 3.3-IV3  SupportedMaxVersion: 4.4-IV2  "
                "FinalizedVersionLevel: UNKNOWN 0  Epoch: 1187970")
    log = ("[INFO] ... [BrokerMetadataPublisher id=0] Publishing initial metadata at offset "
           "OffsetAndEpoch[offset=155727, epoch=80] with metadata.version Optional[4.4-IV2A].")
    script = (f"oc() {{ case \"$1\" in exec) print -r -- '{features}';; logs) print -r -- '{log}';; esac; }}; "
              "cpc_metadata_version ns1")
    r = zsh(script, CONFLUENT_DEPLOY_MODE="scripts")
    assert r.stdout == "4.4-IV2A\n"
    assert zsh("cpc_normalize_metadata_version 4_4_IV2A").stdout == "4.4-IV2A\n"

def test_check_config_shell_status():
    bad = zsh("cpc_check_config", CONFLUENT_CPC_GATEWAY_ENABLED="true", CONFLUENT_CPC_GATEWAY_EXPOSE="route")
    assert bad.returncode == 1 and "[ERROR] CONFLUENT_CPC_GATEWAY_EXPOSE" in bad.stderr
    good = zsh("cpc_check_config", CONFLUENT_CPC_LICENSE_KEY="k")
    assert good.returncode == 0 and good.stderr == "" and "[WARN]" not in good.stdout


# ------------------------------------------------------------------------------
# check()
# ------------------------------------------------------------------------------
MT_OK = {
    "CONFLUENT_CPC_MULTI_TENANCY": "true",
    "CONFLUENT_DEPLOY_MODE": "operator",
    "CONFLUENT_MDS_ENABLED": "true",
    "CONFLUENT_SASL_PROTOCOL": "SASL_SSL",
    "CONFLUENT_EXTERNAL_KAFKA_ENABLED": "true",
    "CONFLUENT_BROKER_REPLICAS": "3",
}


def _check(values, lic=True, cpc_lic=True):
    return cpc.check(values, license_present=lic, cpc_license_present=cpc_lic)


def test_check_defaults_clean():
    assert _check({}) == {"errors": [], "warnings": []}
    assert _check(MT_OK) == {"errors": [], "warnings": []}
    assert _check({"CONFLUENT_CPC_INTELLIGENT_REPLICATION": True, "CONFLUENT_CPC_IR_PUSH_MAX_THREADS": 8})["errors"] == []


@pytest.mark.parametrize("values,needle", [
    ({"CONFLUENT_CPC_IR_PUSH_MAX_THREADS": "x"}, "CONFLUENT_CPC_IR_PUSH_MAX_THREADS='x' is not a whole number"),
    ({"CONFLUENT_CPC_IR_PUSH_MAX_THREADS": "0"}, "must be >= 1"),
    ({"CONFLUENT_CPC_IR_PUSH_MAX_MEMORY_BUFFER_BYTES": "1.5"}, "not a whole number"),
    ({"CONFLUENT_CPC_IR_PUSH_MAX_THREADS": "2", "CONFLUENT_CPC_IR_PUSH_THREADS_PER_REMOTE_BROKER": "3"},
     "must be <= CONFLUENT_CPC_IR_PUSH_MAX_THREADS=2"),
    ({"CONFLUENT_VERSION": "8.0.1"}, "Intelligent Replication needs Confluent Platform >= 8.1"),
    ({"CONFLUENT_CPC_GATEWAY_ENABLED": "true", "CONFLUENT_CPC_GATEWAY_EXPOSE": "route"},
     "must be one of internal|loadbalancer|nodeport"),
    ({"CONFLUENT_CPC_GATEWAY_ENABLED": "true", "CONFLUENT_CPC_GATEWAY_PORT": "70000"}, "must be <= 65535"),
    ({"CONFLUENT_CPC_GATEWAY_ENABLED": "true", "CONFLUENT_CPC_GATEWAY_ADMIN_PORT": "19093"}, "collides"),
    ({"CONFLUENT_CPC_GATEWAY_ENABLED": "true", "CONFLUENT_CPC_GATEWAY_NAME": "Bad_Name"}, "DNS-1123"),
    ({"CONFLUENT_CPC_GATEWAY_ENABLED": "true", "CONFLUENT_CPC_GATEWAY_MEM_LIMIT": "lots"}, "Kubernetes quantity"),
    ({"CONFLUENT_CPC_TENANTS": "a:1:2"}, "expected name:ingressBps"),
    ({"CONFLUENT_CPC_TENANTS": "Upper:1:2:3"}, "DNS-1123 label"),
    ({"CONFLUENT_CPC_TENANTS": "a:-1:2:3"}, "positive whole number"),
    ({"CONFLUENT_CPC_TENANTS": "a:1:2:3,a:1:2:3"}, "listed twice"),
    ({"CONFLUENT_CPC_TENANTS": "a:1:2:3:bad user"}, "admin user"),
    ({**MT_OK, "CONFLUENT_DEPLOY_MODE": "scripts"},
     "Multi-Tenancy is documented only for Confluent for Kubernetes"),
    ({**MT_OK, "CONFLUENT_MDS_ENABLED": "false"}, "CONFLUENT_MDS_ENABLED=true"),
    ({**MT_OK, "CONFLUENT_SASL_PROTOCOL": "SASL_PLAINTEXT"}, "CONFLUENT_SASL_PROTOCOL=SASL_SSL"),
    ({**MT_OK, "CONFLUENT_EXTERNAL_KAFKA_ENABLED": "false"}, "CONFLUENT_EXTERNAL_KAFKA_ENABLED=true"),
    ({**MT_OK, "CONFLUENT_BROKER_REPLICAS": "2"}, "at least 3 brokers"),
    ({**MT_OK, "CONFLUENT_VERSION": "8.3.0"}, "Multi-Tenancy needs Confluent Platform >= 8.4"),
])
def test_check_errors(values, needle):
    errors = _check(values)["errors"]
    assert any(needle in e for e in errors), errors


def test_check_mt_scripts_mode_only_that_error():
    errors = _check({**MT_OK, "CONFLUENT_DEPLOY_MODE": "scripts", "CONFLUENT_MDS_ENABLED": "false"})["errors"]
    assert len(errors) == 1


@pytest.mark.parametrize("values,lic,cpc_lic,needle", [
    ({}, False, False, "no CONFLUENT_CPC_LICENSE_KEY and no CONFLUENT_LICENSE_KEY"),
    ({}, True, False, "using CONFLUENT_LICENSE_KEY"),
    ({"CONFLUENT_CPC_GATEWAY_ENABLED": "true"}, False, False, "at most 4 routes"),
    ({**MT_OK, "CONFLUENT_CPC_TENANTS": "a:::,b:::,c:::,d:::"}, True, False, "lists 4"),
    ({"CONFLUENT_CPC_TENANTS": "a:1:2:3"}, True, True, "CONFLUENT_CPC_TENANTS is ignored"),
    ({"CONFLUENT_CPC_GATEWAY_ENABLED": "true", "CONFLUENT_SASL_ENABLED": "true",
      "CONFLUENT_SASL_PROTOCOL": "SASL_SSL"}, True, True, "internal CA"),
    ({"CONFLUENT_CPC_GATEWAY_ENABLED": "true", "CONFLUENT_CPC_GATEWAY_EXPOSE": "LoadBalancer"}, True, True,
     "external clients"),
    ({"CONFLUENT_CPC_CHAIN": "maybe"}, True, True, "is not true|false"),
])
def test_check_warnings(values, lic, cpc_lic, needle):
    result = _check(values, lic, cpc_lic)
    assert result["errors"] == []
    assert any(needle in w for w in result["warnings"]), result["warnings"]


def test_check_gateway_license_ok_no_trial_warning():
    assert not any("4 routes" in w for w in _check({"CONFLUENT_CPC_GATEWAY_ENABLED": "true"}, True, False)["warnings"])


# ------------------------------------------------------------------------------
# Rendering
# ------------------------------------------------------------------------------
def _doc(live=None, **vars_):
    base = {"PROJECT_CONFLUENT_SERVER": "conf", "CONFLUENT_CPC_GATEWAY_ENABLED": "true"}
    return {"vars": {**base, **vars_},
            "live": {"license_present": True, "pull_secret_present": False, "cfk_init_image": None, **(live or {})}}


def test_render_gateway_scripts():
    objs = cpc.render_gateway(_doc(CONFLUENT_BROKER_REPLICAS="3", CONFLUENT_BROKER_INTERNAL_PORT="29092"), "scripts")
    assert [o["kind"] for o in objs] == ["ConfigMap", "Deployment", "Service"]
    cm, dep, svc = objs
    assert cm["metadata"]["name"] == "confluent-gateway-config"
    gw = yaml.safe_load(cm["data"]["gateway.yaml"])["gateway"]
    sd = gw["streamingDomains"][0]
    assert sd["kafkaCluster"]["bootstrapServers"] == [
        {"id": "internal", "endpoint": "broker-headless.conf.svc.cluster.local:29092"}]
    assert sd["kafkaCluster"]["nodeIdRanges"][0]["start"] == 1
    assert sd["kafkaCluster"]["nodeIdRanges"][0]["end"] == 3
    route = gw["routes"][0]
    assert route["endpoint"] == "confluent-gateway.conf.svc.cluster.local:19092"
    assert route["brokerIdentificationStrategy"] == {"type": "port"}
    assert "security" not in route   # passthrough (live finding 2026-12-16, wave-2 contract section 10)
    assert gw["admin"] == {"port": 9190, "endpoints": {"metrics": True}}
    ports = svc["spec"]["ports"]
    assert len(ports) == 1 + 3 + 1
    assert [p["name"] for p in ports] == ["bootstrap", "broker-1", "broker-2", "broker-3", "admin"]
    assert [p["port"] for p in ports] == [19092, 19093, 19094, 19095, 9190]
    assert svc["spec"]["type"] == "ClusterIP"
    pod = dep["spec"]["template"]
    c = pod["spec"]["containers"][0]
    env = {e["name"]: e for e in c["env"]}
    assert env["GATEWAY_CONFIG_FILE"]["value"] == "/mnt/config/shared/gateway.yaml"
    assert env["GATEWAY_TMP_DIR"]["value"] == "/tmp/gateway"
    assert env["GATEWAY_LICENSES"]["valueFrom"]["secretKeyRef"] == {"name": "confluent-gateway-licenses",
                                                                    "key": "licenses.txt"}
    assert {m["mountPath"] for m in c["volumeMounts"]} == {"/mnt/config/shared", "/tmp/gateway", "/usr/logs"}
    assert c["livenessProbe"]["httpGet"] == {"path": "/livez", "port": 9190}
    assert c["readinessProbe"]["tcpSocket"] == {"port": 19092}
    assert "runAsUser" not in json.dumps(dep)
    assert "imagePullSecrets" not in pod["spec"]
    assert dep["metadata"]["labels"]["app.kubernetes.io/component"] == "cpc-gateway"
    assert dep["metadata"]["labels"]["app.kubernetes.io/part-of"] == "confluent"
    assert c["image"] == "docker.io/confluentinc/cpc-gateway:1.4.0"
    # Checksum: stable for the same input, changes with the config.
    ann = pod["metadata"]["annotations"][cpc.CHECKSUM_ANNOTATION]
    again = cpc.render_gateway(_doc(CONFLUENT_BROKER_REPLICAS="3"), "scripts")[1]
    assert again["spec"]["template"]["metadata"]["annotations"][cpc.CHECKSUM_ANNOTATION] == ann
    other = cpc.render_gateway(_doc(CONFLUENT_BROKER_REPLICAS="3", CONFLUENT_CPC_GATEWAY_PORT="20000"), "scripts")[1]
    assert other["spec"]["template"]["metadata"]["annotations"][cpc.CHECKSUM_ANNOTATION] != ann


def test_render_gateway_scripts_variants():
    objs = cpc.render_gateway(_doc({"license_present": False, "pull_secret_present": True},
                                   CONFLUENT_SASL_ENABLED="true", CONFLUENT_PULL_SECRET="pull",
                                   CONFLUENT_CPC_GATEWAY_EXPOSE="NodePort", CONFLUENT_BROKER_REPLICAS="1"), "scripts")
    cm, dep, svc = objs
    route = yaml.safe_load(cm["data"]["gateway.yaml"])["gateway"]["routes"][0]
    assert "security" not in route   # SASL on: still passthrough, the brokers authenticate
    assert dep["spec"]["template"]["spec"]["imagePullSecrets"] == [{"name": "pull"}]
    assert "GATEWAY_LICENSES" not in json.dumps(dep)
    assert svc["spec"]["type"] == "NodePort" and len(svc["spec"]["ports"]) == 3


def test_render_gateway_operator():
    objs = cpc.render_gateway(_doc({"pull_secret_present": True}, CONFLUENT_MDS_ENABLED="true",
                                   CONFLUENT_SASL_PROTOCOL="SASL_SSL", CONFLUENT_PULL_SECRET="pull",
                                   CFO_OWNER_ID="me.conf", CONFLUENT_BROKER_REPLICAS="4"), "operator")
    assert len(objs) == 1
    gw = objs[0]
    assert (gw["apiVersion"], gw["kind"]) == ("platform.confluent.io/v1beta1", "Gateway")
    assert gw["metadata"]["labels"]["confluent.ibm-scripts/installed-by"] == "me.conf"
    assert gw["metadata"]["labels"]["app.kubernetes.io/component"] == "cpc-gateway"
    spec = gw["spec"]
    assert spec["replicas"] == 3
    assert spec["image"]["init"].endswith(f"confluent-init-container:{catalog_value('confluent/operator/cfk_init_tag')}")
    assert spec["image"]["pullSecretRef"] == ["pull"]
    assert spec["podTemplate"]["podSecurityContext"] == {}
    assert spec["podTemplate"]["envVars"][0]["name"] == "GATEWAY_LICENSES"
    kc = spec["streamingDomains"][0]["kafkaCluster"]
    assert kc["bootstrapServers"][0]["endpoint"] == "SASL_SSL://kafka.conf.svc.cluster.local:9071"
    assert (kc["nodeIdRanges"][0]["start"], kc["nodeIdRanges"][0]["end"]) == (0, 3)
    # SASL_SSL brokers, still passthrough: type plain would make the gateway terminate SASL (crash, no jaasConfig).
    assert spec["routes"][0]["security"] == {"client": {"authentication": {"type": "none"}}}
    assert "externalAccess" not in spec
    assert "runAsUser" not in json.dumps(gw)
    lb = cpc.render_gateway(_doc({"cfk_init_image": "reg/init:9"}, CONFLUENT_CPC_GATEWAY_EXPOSE="loadbalancer"),
                            "operator")[0]["spec"]
    assert lb["externalAccess"] == {"type": "loadBalancer"}
    assert lb["image"]["init"] == "reg/init:9"
    assert lb["streamingDomains"][0]["kafkaCluster"]["bootstrapServers"][0]["endpoint"].startswith("PLAINTEXT://")


def test_render_gateway_refuses_bad_input():
    with pytest.raises(cpc.CpcError):
        cpc.render_gateway(_doc(CONFLUENT_CPC_GATEWAY_EXPOSE="route"), "scripts")
    with pytest.raises(cpc.CpcError):
        cpc.render_gateway({"vars": {"PROJECT_CONFLUENT_SERVER": "x", "CONFLUENT_CPC_LICENSE_KEY": "k"}}, "scripts")
    with pytest.raises(cpc.CpcError):
        cpc.render_gateway(_doc(PROJECT_CONFLUENT_SERVER=""), "operator")


def test_render_tenants():
    objs = cpc.render_tenants(_doc(CONFLUENT_CPC_TENANTS="team-a:1000:2000:50:alice, team-b:::", CFO_OWNER_ID="o"))
    assert [(o["kind"], o["metadata"]["name"]) for o in objs] == [
        ("LogicalKafkaCluster", "team-a"), ("ConfluentRolebinding", "team-a-tenant-admin"),
        ("LogicalKafkaCluster", "team-b")]
    a, rb, b = objs
    assert a["spec"] == {"name": "team-a", "kafkaClusterRef": {"kind": "Kafka", "name": "kafka", "namespace": "conf"},
                         "quotas": {"ingressByteRate": 1000, "egressByteRate": 2000}, "limits": {"maxPartitions": 50}}
    assert b["spec"] == {"name": "team-b", "kafkaClusterRef": {"kind": "Kafka", "name": "kafka", "namespace": "conf"}}
    assert rb["spec"]["role"] == "TenantAdmin"
    assert rb["spec"]["principal"] == {"type": "user", "name": "alice"}
    assert rb["spec"]["kafkaClusterRef"] == {"kind": "LogicalKafkaCluster", "name": "team-a"}
    assert cpc.render_tenants(_doc()) == []
    with pytest.raises(cpc.CpcError):
        cpc.render_tenants(_doc(CONFLUENT_CPC_TENANTS="Bad:1:1:1"))


# ------------------------------------------------------------------------------
# CLI
# ------------------------------------------------------------------------------
def _cli(*args, stdin=None, env=None):
    return subprocess.run([PYTHON, "-I", str(REPO / "src/helpers/confluent_cpc.py"), *args], input=stdin,
                          capture_output=True, text=True, env={**BASE_ENV, **(env or {})}, timeout=30)


def test_cli_list_inputs_never_lists_the_key():
    names = _cli("list-inputs").stdout.split()
    assert "CONFLUENT_CPC_LICENSE_KEY" not in names and "CONFLUENT_LICENSE_KEY" not in names
    assert "CONFLUENT_CPC_GATEWAY_PORT" in names and "PROJECT_CONFLUENT_SERVER" in names


def test_cli_input_from_env_and_render(tmp_path):
    env = {"PROJECT_CONFLUENT_SERVER": "conf", "CONFLUENT_CPC_LICENSE_KEY": "SECRETKEY",
           "CONFLUENT_CPC_GATEWAY_ENABLED": "true"}
    r = _cli("input-from-env", env=env)
    assert r.returncode == 0 and "SECRETKEY" not in r.stdout
    doc = json.loads(r.stdout)
    assert doc["live"]["license_present"] is True and doc["live"]["cpc_license_present"] is True
    (tmp_path / "stale.yaml").write_text("x")
    out = tmp_path / "gw"
    (out).mkdir()
    (out / "stale.yaml").write_text("x")
    r = _cli("render-gateway", "--mode", "scripts", "--out", str(out), stdin=json.dumps(doc))
    assert r.returncode == 0, r.stderr
    manifest = json.loads(r.stdout)
    assert manifest == json.loads((out / "manifest.json").read_text())
    assert [m["kind"] for m in manifest] == ["ConfigMap", "Deployment", "Service"]
    assert sorted(p.name for p in out.glob("*.yaml")) == [m["file"] for m in manifest]
    r = _cli("render-tenants", "--out", str(tmp_path / "t"),
             stdin=json.dumps({"vars": {"PROJECT_CONFLUENT_SERVER": "conf", "CONFLUENT_CPC_TENANTS": "x:::"}}))
    assert r.returncode == 0 and json.loads(r.stdout)[0]["kind"] == "LogicalKafkaCluster"
    r = _cli("check", "--from-env", "--json", env={**env, "CONFLUENT_CPC_GATEWAY_EXPOSE": "bad"})
    assert r.returncode == 1 and json.loads(r.stdout)["errors"]


def test_catalog_value_resolves():
    assert catalog_value("confluent/cpc/gateway_image") == "confluentinc/cpc-gateway:1.4.0"
    r = zsh(f"source {REPO}/src/helpers/version_resolver.sh; vr_catalog confluent/cpc/gateway_image")
    assert r.stdout.strip() == "confluentinc/cpc-gateway:1.4.0"
