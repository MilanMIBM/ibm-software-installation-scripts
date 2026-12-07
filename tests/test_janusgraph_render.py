"""JanusGraph templates and renderer (implementation contract §4, §7).

Renders every template under src/helpers/janusgraph_templates/ for three value sets and compares with
tests/golden/janusgraph/<case>/. Regenerate the goldens with:

    UPDATE_GOLDEN_JANUSGRAPH=1 .venv/bin/python -m pytest tests/test_janusgraph_render.py -q

No cluster, no network. All passwords here are fake.
"""

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[1]
TPL = REPO / "src/helpers/janusgraph_templates"
RENDER = REPO / "src/helpers/janusgraph_render.py"
GOLDEN = REPO / "tests/golden/janusgraph"
UPDATE = os.environ.get("UPDATE_GOLDEN_JANUSGRAPH") == "1"

sys.path.insert(0, str(REPO / "src/helpers"))
import janusgraph_render  # noqa: E402

BASE = {
    "JANUSGRAPH_NAME": "janusgraph",
    "JANUSGRAPH_NAMESPACE": "janusgraph",
    "JANUSGRAPH_CQL_USER": "janusgraph",
    "JANUSGRAPH_VERSION": "1.2.0",
    "JG_IMAGE": "docker.io/janusgraph/janusgraph@sha256:de20eecf766f639ed31c5c3d6c18e0f82669b83d9ec91f477935643eb7ea2b65",
    "JG_CQL_PASSWORD": "fake-cql-password",
    "JG_GREMLIN_PASSWORD": "fake-gremlin-password",
    "JG_HMAC_SECRET": "fake-hmac-secret",
}

CASES = {
    # wxd, 1-node DC, in-cluster service route, no index backend, 1 replica
    "wxd_service_none": {
        **BASE,
        "JANUSGRAPH_GRAPHS": "graph",
        "JG_CQL_HOST": "datastax606-dc606-service.cpd-operands.svc",
        "JG_LOCAL_DC": "dc606", "JG_NTS_DC": "dc606", "JG_RF": "1",
        "JG_HCD_NS": "cpd-operands", "JG_HCD_CLUSTER": "datastax606",
    },
    # MC standalone, 3-node DC through the CQL gateway, 2 replicas, public route
    "mc_gateway_2replicas": {
        **BASE,
        "JANUSGRAPH_NAME": "graphs-mc", "JANUSGRAPH_NAMESPACE": "graphs", "JANUSGRAPH_CQL_USER": "graphs_mc",
        "JANUSGRAPH_KEYSPACE_PREFIX": "graphs_mc",
        "JANUSGRAPH_GRAPHS": "social, fraud ,inventory",
        "JANUSGRAPH_REPLICAS": "2", "JANUSGRAPH_CQL_ROUTE": "gateway", "JANUSGRAPH_ENDPOINT_MODE": "public",
        "JANUSGRAPH_ROUTE_TIMEOUT": "5m", "JANUSGRAPH_HEAP": "2g", "JANUSGRAPH_MEMORY": "4Gi",
        "JANUSGRAPH_PROPS_EXTRA": "ids.block-size=20000\nquery.batch=true",
        "JG_CQL_HOST": "hcd-db-service.dtx-k4qr604i.svc",
        "JG_LOCAL_DC": "dc1", "JG_NTS_DC": "db", "JG_RF": "3",
        "JG_HCD_NS": "dtx-k4qr604i", "JG_HCD_CLUSTER": "hcd",
    },
    # wxd with the Lucene index backend (replicas asked for 2, forced to 1)
    "wxd_lucene": {
        **BASE,
        "JANUSGRAPH_GRAPHS": "graph,search",
        "JANUSGRAPH_INDEX_BACKEND": "lucene", "JANUSGRAPH_REPLICAS": "2",
        "JANUSGRAPH_INDEX_STORAGE_CLASS": "ocs-external-storagecluster-ceph-rbd", "JANUSGRAPH_INDEX_PVC_SIZE": "10Gi",
        "JG_CQL_HOST": "datastax606-dc606-service.cpd-operands.svc",
        "JG_LOCAL_DC": "dc606", "JG_NTS_DC": "dc606", "JG_RF": "1",
        "JG_HCD_NS": "cpd-operands", "JG_HCD_CLUSTER": "datastax606",
    },
}

FILES = ["configmgmt.properties", "credentials.properties", "template-extra.properties", "janusgraph-server.yaml"]
K8S = ["k8s/deployment.yaml", "k8s/service.yaml", "k8s/route.yaml", "k8s/pdb.yaml",
       "k8s/networkpolicy-allow-cql.yaml", "k8s/secret-config.yaml", "k8s/pvc-lucene.yaml"]


def templates_for(case):
    out = FILES + K8S
    if CASES[case].get("JANUSGRAPH_INDEX_BACKEND") != "lucene":
        out = [t for t in out if t != "k8s/pvc-lucene.yaml"]
    return out


def render_case(case):
    v = dict(CASES[case])
    out = {f: janusgraph_render.render(TPL / f"{f}.j2", v) for f in FILES}
    v["JG_CONFIGMGMT_PROPERTIES"] = out["configmgmt.properties"]
    v["JG_CREDENTIALS_PROPERTIES"] = out["credentials.properties"]
    v["JG_SERVER_YAML"] = out["janusgraph-server.yaml"]
    for k in K8S:
        if k in templates_for(case):
            out[k] = janusgraph_render.render(TPL / f"{k}.j2", v)
    return out


RENDERED = {c: render_case(c) for c in CASES}
PARAMS = [(c, t) for c in CASES for t in templates_for(c)]


def props(text):
    return dict(line.split("=", 1) for line in text.splitlines() if line and not line.startswith("#"))


@pytest.mark.parametrize("case,tpl", PARAMS, ids=[f"{c}:{t}" for c, t in PARAMS])
def test_golden(case, tpl):
    path = GOLDEN / case / tpl
    got = RENDERED[case][tpl]
    if UPDATE:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(got)
    assert path.exists(), f"missing golden {path} - run with UPDATE_GOLDEN_JANUSGRAPH=1"
    assert got == path.read_text()


def test_goldens_hold_only_fake_secrets():
    for p in GOLDEN.rglob("*"):
        if p.is_file():
            for line in p.read_text().splitlines():
                if re.search(r"(storage\.password|defaultPassword|hmacSecret)", line):
                    assert "fake-" in line, f"{p}: {line}"


@pytest.mark.parametrize("case,tpl", [(c, t) for c, t in PARAMS if t.endswith(".yaml")])
def test_yaml_parses(case, tpl):
    docs = [d for d in yaml.safe_load_all(RENDERED[case][tpl]) if d]
    if tpl == "k8s/pdb.yaml" and int(CASES[case].get("JANUSGRAPH_REPLICAS", "1")) < 2:
        assert docs == []
    elif tpl == "k8s/pdb.yaml" and CASES[case].get("JANUSGRAPH_INDEX_BACKEND") == "lucene":
        assert docs == [], "lucene forces 1 replica, so no PDB"
    else:
        assert docs, tpl


@pytest.mark.parametrize("case", CASES)
def test_k8s_labels(case):
    for tpl in templates_for(case):
        if tpl.startswith("k8s/"):
            for d in yaml.safe_load_all(RENDERED[case][tpl]):
                if d:
                    labels = d["metadata"]["labels"]
                    assert labels["app.kubernetes.io/managed-by"] == "janusgraph-scripts"
                    assert labels["app.kubernetes.io/instance"] == CASES[case]["JANUSGRAPH_NAME"]
                    assert labels["app.kubernetes.io/part-of"] == "janusgraph"


@pytest.mark.parametrize("case", CASES)
def test_deployment_security(case):
    d = yaml.safe_load(RENDERED[case]["k8s/deployment.yaml"])
    pod = d["spec"]["template"]
    assert pod["metadata"]["annotations"]["openshift.io/required-scc"] == "restricted-v2"
    assert "runAsUser" not in RENDERED[case]["k8s/deployment.yaml"]
    assert pod["spec"]["securityContext"]["runAsNonRoot"] is True
    c = pod["spec"]["containers"][0]
    assert c["command"] == ["/opt/janusgraph/bin/janusgraph-server.sh", "/etc/opt/jg/janusgraph-server.yaml"]
    assert c["securityContext"] == {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}}
    assert c["startupProbe"]["failureThreshold"] == 60 and c["startupProbe"]["periodSeconds"] == 5
    assert "readinessProbe" in c
    heap = CASES[case].get("JANUSGRAPH_HEAP", "1g")
    assert c["env"] == [{"name": "JAVA_OPTIONS", "value": f"-Xms{heap} -Xmx{heap}"}]
    mounts = {m["mountPath"]: m for m in c["volumeMounts"]}
    assert mounts["/etc/opt/jg"]["readOnly"] and mounts["/etc/opt/jg-gremlin"]["readOnly"]
    assert d["spec"]["selector"]["matchLabels"].items() <= pod["metadata"]["labels"].items()


def test_lucene_forces_one_replica_and_recreate():
    d = yaml.safe_load(RENDERED["wxd_lucene"]["k8s/deployment.yaml"])
    assert d["spec"]["replicas"] == 1
    assert d["spec"]["strategy"] == {"type": "Recreate"}
    vols = {v["name"]: v for v in d["spec"]["template"]["spec"]["volumes"]}
    assert vols["index"]["persistentVolumeClaim"]["claimName"] == "janusgraph-index"
    pvc = yaml.safe_load(RENDERED["wxd_lucene"]["k8s/pvc-lucene.yaml"])
    assert pvc["spec"]["accessModes"] == ["ReadWriteOnce"]
    extra = props(RENDERED["wxd_lucene"]["template-extra.properties"])
    assert extra["index.search.backend"] == "lucene"
    assert extra["schema.default"] == "none"
    for case in ("wxd_service_none", "mc_gateway_2replicas"):
        dd = yaml.safe_load(RENDERED[case]["k8s/deployment.yaml"])
        assert "strategy" not in dd["spec"]
        assert "index.search.backend" not in RENDERED[case]["template-extra.properties"]


def test_replicas_and_pdb():
    d = yaml.safe_load(RENDERED["mc_gateway_2replicas"]["k8s/deployment.yaml"])
    assert d["spec"]["replicas"] == 2
    pdb = yaml.safe_load(RENDERED["mc_gateway_2replicas"]["k8s/pdb.yaml"])
    assert pdb["spec"]["maxUnavailable"] == 1


def test_route_timeout_and_tls():
    for case in CASES:
        r = yaml.safe_load(RENDERED[case]["k8s/route.yaml"])
        assert r["metadata"]["annotations"]["haproxy.router.openshift.io/timeout"] == CASES[case].get(
            "JANUSGRAPH_ROUTE_TIMEOUT", "2m")
        assert r["spec"]["tls"] == {"termination": "edge", "insecureEdgeTerminationPolicy": "Redirect"}


@pytest.mark.parametrize("case", CASES)
@pytest.mark.parametrize("f", ["configmgmt.properties", "credentials.properties"])
def test_properties(case, f):
    v = CASES[case]
    p = props(RENDERED[case][f])
    assert p["storage.cql.init-wait-time"] == "2000"
    assert p["storage.cql.local-datacenter"] == v["JG_LOCAL_DC"]
    assert p["storage.cql.replication-strategy-class"] == "NetworkTopologyStrategy"
    assert p["storage.cql.replication-strategy-options"] == f"{v['JG_NTS_DC']},{v['JG_RF']}"
    assert p["storage.cql.read-consistency-level"] == p["storage.cql.write-consistency-level"] == "LOCAL_QUORUM"
    assert p["graph.management-auto-close-stale-instances"] == "true"
    assert p["storage.username"] == v["JANUSGRAPH_CQL_USER"]
    graphs = [g for g in v["JANUSGRAPH_GRAPHS"].split(",") if g.strip()]
    assert f"advanced.session-leak.threshold = {4 + 2 * len(graphs)}" in p["storage.cql.internal.string-configuration"]
    prefix = v.get("JANUSGRAPH_KEYSPACE_PREFIX", v["JANUSGRAPH_NAME"].replace("-", "_"))
    want = "configmgmt" if f.startswith("configmgmt") else "credentials"
    assert p["storage.cql.keyspace"] == f"{prefix}_{want}"
    if v.get("JANUSGRAPH_CQL_ROUTE") == "gateway":
        assert "storage.hostname" not in p
        assert 'basic.cloud.secure-connect-bundle = "/etc/opt/jg-scb/scb.zip"' in p["storage.cql.internal.string-configuration"]
    else:
        assert p["storage.hostname"] == v["JG_CQL_HOST"] and p["storage.port"] == "9042"
    for line in v.get("JANUSGRAPH_PROPS_EXTRA", "").splitlines():
        assert line in RENDERED[case][f].splitlines()


def test_gremlin_graph_classes():
    r = RENDERED["wxd_service_none"]
    assert props(r["configmgmt.properties"])["gremlin.graph"] == "org.janusgraph.core.ConfiguredGraphFactory"
    assert props(r["configmgmt.properties"])["graph.graphname"] == "ConfigurationManagementGraph"
    assert props(r["credentials.properties"])["gremlin.graph"] == "org.janusgraph.core.JanusGraphFactory"
    assert "graph.graphname" not in props(r["credentials.properties"])


def test_gateway_mounts_scb():
    d = yaml.safe_load(RENDERED["mc_gateway_2replicas"]["k8s/deployment.yaml"])
    c = d["spec"]["template"]["spec"]["containers"][0]
    assert any(m["mountPath"] == "/etc/opt/jg-scb" for m in c["volumeMounts"])
    vols = {v["name"]: v for v in d["spec"]["template"]["spec"]["volumes"]}
    assert vols["scb"]["secret"]["secretName"] == "graphs-mc-scb"
    d1 = yaml.safe_load(RENDERED["wxd_service_none"]["k8s/deployment.yaml"])
    assert "scb" not in {v["name"] for v in d1["spec"]["template"]["spec"]["volumes"]}


@pytest.mark.parametrize("case", CASES)
def test_server_yaml(case):
    text = RENDERED[case]["janusgraph-server.yaml"]
    y = yaml.safe_load(text)
    plugins = y["scriptEngines"]["gremlin-groovy"]["plugins"]
    assert not [k for k in plugins if "ScriptFileGremlinPlugin" in k], "sample init script breaks multi-graph mode"
    assert "org.janusgraph.graphdb.tinkerpop.plugin.JanusGraphGremlinPlugin" in plugins
    assert y["evaluationTimeout"] == 120000
    assert y["channelizer"].endswith("WsAndHttpChannelizer")
    assert y["graphManager"] == "org.janusgraph.graphdb.management.JanusGraphManager"
    assert y["graphs"] == {"ConfigurationManagementGraph": "/etc/opt/jg/configmgmt.properties"}
    auth = y["authentication"]
    assert auth["authenticator"].endswith("SaslAndHMACAuthenticator")
    assert auth["authenticationHandler"].endswith("SaslAndHMACAuthenticationHandler")
    assert auth["config"]["credentialsDb"] == "/etc/opt/jg/credentials.properties"
    assert auth["config"]["defaultPassword"] == "fake-gremlin-password"
    assert auth["config"]["hmacSecret"] == "fake-hmac-secret"


def test_secret_config_carries_rendered_files():
    for case in CASES:
        s = yaml.safe_load(RENDERED[case]["k8s/secret-config.yaml"])
        assert s["metadata"]["name"] == f"{CASES[case]['JANUSGRAPH_NAME']}-config"
        for f in ("configmgmt.properties", "credentials.properties", "janusgraph-server.yaml"):
            assert s["stringData"][f] == RENDERED[case][f]


def test_networkpolicy():
    n = yaml.safe_load(RENDERED["mc_gateway_2replicas"]["k8s/networkpolicy-allow-cql.yaml"])
    assert n["metadata"]["namespace"] == "dtx-k4qr604i"
    assert n["spec"]["podSelector"]["matchLabels"] == {"cassandra.datastax.com/cluster": "hcd"}
    rule = n["spec"]["ingress"][0]
    assert rule["ports"] == [{"protocol": "TCP", "port": 9042}]
    assert rule["from"][0]["namespaceSelector"]["matchLabels"] == {"kubernetes.io/metadata.name": "graphs"}


# --- renderer CLI ---------------------------------------------------------------------------------------

def _cli(args, env=None):
    e = {"PATH": "/usr/bin:/bin", "HOME": "/tmp"}
    e.update(env or {})
    return subprocess.run([sys.executable, str(RENDER), *args], capture_output=True, text=True, env=e, timeout=60)


def test_cli_values_file_and_mode(tmp_path):
    vals = tmp_path / "v.json"
    vals.write_text(json.dumps(CASES["wxd_service_none"]))
    out = tmp_path / "sub" / "configmgmt.properties"
    r = _cli(["--template", str(TPL / "configmgmt.properties.j2"), "--out", str(out), "--values", str(vals)])
    assert r.returncode == 0, r.stderr
    assert out.read_text() == RENDERED["wxd_service_none"]["configmgmt.properties"]
    assert stat.S_IMODE(out.stat().st_mode) == 0o600


def test_cli_env_mode_ignores_other_vars(tmp_path):
    env = dict(CASES["wxd_service_none"])
    env["OTHER_VAR"] = "x"
    out = tmp_path / "service.yaml"
    r = _cli(["--template", str(TPL / "k8s/service.yaml.j2"), "--out", str(out)], env)
    assert r.returncode == 0, r.stderr
    assert out.read_text() == RENDERED["wxd_service_none"]["k8s/service.yaml"]


def test_cli_strict_undefined(tmp_path):
    vals = dict(CASES["wxd_service_none"])
    del vals["JG_CQL_HOST"]
    (tmp_path / "v.json").write_text(json.dumps(vals))
    r = _cli(["--template", str(TPL / "configmgmt.properties.j2"), "--out", str(tmp_path / "o"),
              "--values", str(tmp_path / "v.json")])
    assert r.returncode == 2
    assert "JG_CQL_HOST" in r.stderr
    assert not (tmp_path / "o").exists()


def test_strict_undefined_lucene_storage_class():
    vals = dict(CASES["wxd_lucene"])
    del vals["JANUSGRAPH_INDEX_STORAGE_CLASS"]
    with pytest.raises(Exception, match="JANUSGRAPH_INDEX_STORAGE_CLASS"):
        janusgraph_render.render(TPL / "k8s/pvc-lucene.yaml.j2", vals)


def test_docstring_lists_every_value_name():
    used = set()
    for p in TPL.rglob("*.j2"):
        used |= set(re.findall(r"\b((?:JANUSGRAPH|JG)_[A-Z0-9_]+)\b", p.read_text()))
    doc = janusgraph_render.__doc__
    missing = sorted(n for n in used if n not in doc)
    assert not missing, missing


# --- groovy admin scripts -------------------------------------------------------------------------------

GROOVY = TPL / "groovy"
BINDINGS = {
    "graph_names.groovy": set(),
    "init_template.groovy": {"extraJson"},
    "create_graph.groovy": {"name", "indexDirRoot"},
    "drop_graph.groovy": {"name"},
    "evict_graph.groovy": {"name"},
    "close_stale.groovy": {"live"},
    "update_storage_password.groovy": set(),
    # utilities (P2-B)
    "open_instances.groovy": {"live"},
    "index_action.groovy": {"graphName", "indexName", "action"},
    "rotate_gremlin_password.groovy": set(),
    "attach_index.groovy": {"action", "settings", "withAuth", "withTrustStore"},
}


def test_groovy_set_complete():
    assert {p.name for p in GROOVY.glob("*.groovy")} == set(BINDINGS)


@pytest.mark.parametrize("name", sorted(BINDINGS))
def test_groovy_no_interpolation_or_secrets(name):
    text = (GROOVY / name).read_text()
    code = "\n".join(l for l in text.splitlines() if not l.strip().startswith("//"))
    assert "${" not in code and not re.search(r'"[^"\n]*\$[a-zA-Z]', code), "no GString interpolation"
    assert "fake-" not in text and "password=" not in text
    for b in BINDINGS[name]:
        assert re.search(rf"\b{b}\b", code), f"{name} must use binding {b}"


def test_groovy_proven_snippets():
    g = {p.name: p.read_text() for p in GROOVY.glob("*.groovy")}
    assert 'new File("/etc/opt/jg/configmgmt.properties").withReader { p.load(it) }' in g["init_template.groovy"]
    assert '["gremlin.graph", "graph.graphname", "storage.cql.keyspace"]' in g["init_template.groovy"]
    assert "createTemplateConfiguration" in g["init_template.groovy"]
    assert "updateConfiguration(name" in g["create_graph.groovy"] and "index.search.directory" in g["create_graph.groovy"]
    assert "forceCloseInstance" in g["close_stale.groovy"] and 'endsWith("(current)")' in g["close_stale.groovy"]
    assert "JanusGraphManager.getInstance()" in g["evict_graph.groovy"] and "removeGraph(name)" in g["evict_graph.groovy"]
    assert "ConfiguredGraphFactory.drop(name)" in g["drop_graph.groovy"]
    assert "updateTemplateConfiguration" in g["update_storage_password.groovy"]
