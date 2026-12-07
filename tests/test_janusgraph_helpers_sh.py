"""janusgraph_helpers.sh with the fake cluster tools (implementation-contract.md §3, §7).

Each test sources the helpers from a temp copy of src/helpers (never the working tree in place), with the fake
oc first on PATH behind a thin wrapper that also records the stdin of every `oc exec` (the fake itself does not),
a temp HOME and MCM_CLUSTER_ROOT. Nothing reaches a cluster or the network.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
FAKE_TOOL = REPO / "tests/fakes/confluent/fake_tool.py"
FIX = REPO / "tests/fixtures/janusgraph"
WRITE_VERBS = {"apply", "create", "delete", "patch", "label", "annotate", "adm", "secrets", "exec", "rollout",
               "wait", "set", "scale", "replace"}
GROOVY = ("graph_names", "create_graph", "drop_graph", "evict_graph", "close_stale")
CQLSH_DEPLOY = r"^exec -i -n cpd-operands deploy/datastax606-dc606-cqlsh "
PODS = r"^get pods -n janusgraph -l app\.kubernetes\.io/part-of=janusgraph,app\.kubernetes\.io/instance=janusgraph -o json"

WRAPPER = """#!/bin/bash
for a in "$@"; do
  if [ "$a" = exec ]; then
    n=$(ls "$STDIN_DIR" | wc -l | tr -d ' ')
    cat > "$STDIN_DIR/$n.in"
    break
  fi
done
exec "$REAL_OC" "$@"
"""


def b64(s):
    import base64
    return base64.b64encode(s.encode()).decode()


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    root = tmp_path_factory.mktemp("jg-repo")
    shutil.copytree(REPO / "src/helpers", root / "src/helpers", ignore=shutil.ignore_patterns("__pycache__"))
    groovy = root / "src/helpers/janusgraph_templates/groovy"
    groovy.mkdir(parents=True, exist_ok=True)
    for name in GROOVY:   # owner B writes the real ones; stubs keep these tests independent of them
        f = groovy / f"{name}.groovy"
        if not f.exists():
            f.write_text(f"// stub {name}\n")
    if (REPO / ".venv").exists():
        (root / ".venv").symlink_to(REPO / ".venv")
    return root


@pytest.fixture
def run(tree, tmp_path):
    bin_dir, real_dir, stdin_dir = tmp_path / "bin", tmp_path / "real", tmp_path / "stdin"
    for d in (bin_dir, real_dir, stdin_dir):
        d.mkdir()
    (real_dir / "oc").symlink_to(FAKE_TOOL)
    (bin_dir / "oc").write_text(WRAPPER)
    (bin_dir / "oc").chmod(0o755)
    for name in ("kubectl", "helm", "curl", "sleep"):
        (bin_dir / name).symlink_to(FAKE_TOOL)
    log = tmp_path / "calls.log"

    def _run(script, env=None, responses=None):
        full = {"PATH": f"{bin_dir}:/usr/bin:/bin", "HOME": str(tmp_path), "FAKE_LOG": str(log),
                "MCM_CLUSTER_ROOT": str(tmp_path / "cluster"), "TMPDIR": str(tmp_path),
                "_CP4D_REPO_ROOT": str(tree), "REAL_OC": str(real_dir / "oc"), "STDIN_DIR": str(stdin_dir),
                "ENV_TARGET_FILE": str(tmp_path / "janusgraph_config/janusgraph_vars.sh")}
        if responses is not None:
            p = tmp_path / "responses.json"
            p.write_text(json.dumps(responses))
            full["FAKE_RESPONSES"] = str(p)
        full.update(env or {})
        r = subprocess.run(["zsh", "-c", f'source "${{_CP4D_REPO_ROOT}}/src/helpers/janusgraph_helpers.sh"; {script}'],
                           check=False, env=full, capture_output=True, text=True, timeout=120,
                           stdin=subprocess.DEVNULL)
        r.calls = log.read_text().splitlines() if log.exists() else []
        r.writes = [c for c in r.calls if c.split()[0] in ("oc", "kubectl") and len(c.split()) > 1
                    and c.split()[1] in WRITE_VERBS]
        r.stdins = [(stdin_dir / f"{i}.in").read_text() for i in range(len(list(stdin_dir.iterdir())))]
        return r

    return _run


def fix(name):
    return (FIX / name).read_text()


def wxd_responses(extra=()):
    return [
        *extra,
        {"match": r"^get cassandradatacenters\.cassandra\.datastax\.com -n cpd-operands -o json$",
         "stdout": fix("cassdc_list_cpd_operands.json")},
        {"match": r"^get cassandradatacenters\.cassandra\.datastax\.com -n cpd-operands -o jsonpath",
         "stdout": "dc606\n"},
        {"match": r"^get cassandradatacenters\.cassandra\.datastax\.com dc606 -n cpd-operands -o json$",
         "stdout": fix("cassdc_dc606.json")},
        {"match": r"^get secret datastax606-superuser -n cpd-operands -o jsonpath=\{\.data\.username\}",
         "stdout": b64("datastax606-superuser")},
        {"match": r"^get secret datastax606-superuser -n cpd-operands -o jsonpath=\{\.data\.password\}",
         "stdout": b64("s3cr3t-super")},
    ]


WXD_ENV = {"JANUSGRAPH_BACKEND": "wxd", "JANUSGRAPH_HCD_NAMESPACE": "cpd-operands"}
SHOW = 'echo "NS=$JG_HCD_NS CL=$JG_HCD_CLUSTER DC=$JG_HCD_DC DCN=$JG_HCD_DC_NAME SIZE=$JG_HCD_SIZE ' \
       'TYPE=$JG_HCD_SERVER_TYPE VER=$JG_HCD_VERSION SU=$JG_SUPERUSER_SECRET HOST=$JG_CQL_HOST PORT=$JG_CQL_PORT"'


# --- backend resolution ---------------------------------------------------------------------------------------

def test_resolve_wxd_auto_dc_read_only(run):
    r = run(f"jg_resolve_backend; {SHOW}", env=WXD_ENV, responses=wxd_responses())
    assert r.returncode == 0, r.stderr
    assert ("NS=cpd-operands CL=datastax606 DC=dc606 DCN=dc606 SIZE=1 TYPE=hcd VER=2.0.7 SU=datastax606-superuser "
            "HOST=datastax606-dc606-service.cpd-operands.svc PORT=9042") in r.stdout
    assert r.writes == []


def test_resolve_wxd_by_datacenter_name(run):
    r = run(f"jg_resolve_backend; {SHOW}", env={**WXD_ENV, "JANUSGRAPH_HCD_DC": "dc606"}, responses=wxd_responses())
    assert r.returncode == 0, r.stderr
    assert "DC=dc606" in r.stdout and r.writes == []


def test_resolve_mc_by_project_annotation(run):
    responses = [
        {"match": r"^get namespaces -l mission-control\.datastax\.com/is-project=true -o json",
         "stdout": fix("namespaces_projects.json")},
        {"match": r"^get cassandradatacenters\.cassandra\.datastax\.com -n dtx-k4qr604i -o jsonpath",
         "stdout": "hcd-db\n"},
        {"match": r"^get cassandradatacenters\.cassandra\.datastax\.com hcd-db -n dtx-k4qr604i -o json$",
         "stdout": fix("cassdc_hcd_db.json")},
    ]
    r = run(f"jg_resolve_backend; {SHOW}", env={"JANUSGRAPH_BACKEND": "mc", "JANUSGRAPH_MC_PROJECT": "hcd"},
            responses=responses)
    assert r.returncode == 0, r.stderr
    assert ("NS=dtx-k4qr604i CL=hcd DC=hcd-db DCN=db SIZE=3 TYPE=hcd VER=2.0.8 SU=hcd-superuser "
            "HOST=hcd-hcd-db-service.dtx-k4qr604i.svc") in r.stdout
    assert r.writes == []


def test_resolve_mc_unknown_project_dies(run):
    r = run("jg_resolve_backend", env={"JANUSGRAPH_BACKEND": "mc", "JANUSGRAPH_MC_PROJECT": "nope"},
            responses=[{"match": r"^get namespaces -l", "stdout": fix("namespaces_projects.json")}])
    assert r.returncode != 0 and "No Mission Control project 'nope'" in r.stderr


def test_resolve_external_makes_no_call(run):
    env = {"JANUSGRAPH_BACKEND": "external", "JANUSGRAPH_EXTERNAL_CQL_HOST": "cass.example.svc",
           "JANUSGRAPH_EXTERNAL_SUPERUSER_SECRET": "cass-su", "JANUSGRAPH_HCD_LOCAL_DC": "dc1",
           "JANUSGRAPH_EXTERNAL_DC_SIZE": "5", "JANUSGRAPH_EXTERNAL_HCD_VERSION": "2.0.8"}
    r = run(f"jg_resolve_backend; {SHOW}", env=env)
    assert r.returncode == 0, r.stderr
    assert "NS=janusgraph CL=external" in r.stdout and "SIZE=5" in r.stdout and "HOST=cass.example.svc PORT=9042" in r.stdout
    assert r.calls == []


# --- compatibility --------------------------------------------------------------------------------------------

@pytest.mark.parametrize("stype,ver,jg,ok,msg", [
    ("hcd", "2.0.7", "1.2.0", True, ""),
    ("hcd", "2.0.9", "1.2.0", True, "not in the tested list"),
    ("hcd", "2.1.0", "1.2.0", True, "no tested pairing"),
    ("hcd", "1.2.4", "1.2.0", False, "HCD 1.2.4 is not supported"),
    ("dse", "6.9.3", "1.2.0", False, "Server type 'dse' is not supported"),
    ("hcd", "2.0.7", "1.1.0", False, "JanusGraph 1.1.0 is not supported"),
])
def test_check_compat(run, stype, ver, jg, ok, msg):
    r = run("jg_check_compat; echo OK", env={"JG_HCD_SERVER_TYPE": stype, "JG_HCD_VERSION": ver,
                                            "JANUSGRAPH_VERSION": jg})
    assert (r.returncode == 0 and "OK" in r.stdout) == ok, r.stdout + r.stderr
    if msg:
        assert msg in r.stderr
    assert r.calls == []


def test_check_compat_pairing_mismatch_from_catalog(run, tmp_path):
    cat = tmp_path / "catalog.json"
    cat.write_text(json.dumps({"janusgraph": {"default": "1.3.0", "images": {}, "hcd_min": "2.0",
                                              "hcd_compat": {"2.0": ["1.2.0"]}, "hcd_tested": ["2.0.7"]}}))
    r = run("jg_check_compat", env={"JG_VERSION_CATALOG": str(cat), "JG_HCD_SERVER_TYPE": "hcd",
                                    "JG_HCD_VERSION": "2.0.7", "JANUSGRAPH_VERSION": "1.3.0"})
    assert r.returncode != 0 and "not paired with HCD 2.0.x (supported: 1.2.0)" in r.stderr


# --- replication factor ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("want,size,rf,warn", [("3", "1", "1", True), ("3", "5", "3", False), ("2", "3", "2", True)])
def test_rf_capped(run, want, size, rf, warn):
    r = run('jg_rf; echo "RF=$JG_RF"', env={"JANUSGRAPH_RF": want, "JG_HCD_SIZE": size})
    assert r.returncode == 0 and f"RF={rf}" in r.stdout
    assert ("not highly available" in r.stderr) == warn
    assert r.calls == []


# --- CQL and local DC -----------------------------------------------------------------------------------------

def test_discover_local_dc_password_only_on_stdin(run):
    responses = wxd_responses([{"match": CQLSH_DEPLOY, "stdout": fix("cqlsh_local_dc_dc606.txt")}])
    r = run('jg_resolve_backend; jg_discover_local_dc; echo "LOCAL=$JG_LOCAL_DC NTS=$JG_NTS_DC"',
            env=WXD_ENV, responses=responses)
    assert r.returncode == 0, r.stderr
    assert "LOCAL=dc606 NTS=dc606" in r.stdout
    execs = [c for c in r.calls if c.split()[1] == "exec"]
    assert len(execs) == 1 and "deploy/datastax606-dc606-cqlsh" in execs[0]
    assert "s3cr3t-super" not in "\n".join(r.calls)              # never in argv
    assert r.stdins == ["s3cr3t-super\nSELECT data_center FROM system.local;\n"]
    assert [w.split()[1] for w in r.writes] == ["exec"]


def test_discover_local_dc_gateway_route_uses_dc1(run):
    responses = wxd_responses([{"match": CQLSH_DEPLOY, "stdout": fix("cqlsh_local_dc_dc606.txt")}])
    r = run('jg_resolve_backend; jg_discover_local_dc; echo "LOCAL=$JG_LOCAL_DC NTS=$JG_NTS_DC"',
            env={**WXD_ENV, "JANUSGRAPH_CQL_ROUTE": "gateway"}, responses=responses)
    assert "LOCAL=dc1 NTS=dc606" in r.stdout, r.stderr


def test_discover_local_dc_override_warns_on_mismatch_without_calls(run):
    r = run('jg_discover_local_dc; echo "LOCAL=$JG_LOCAL_DC"',
            env={"JANUSGRAPH_HCD_LOCAL_DC": "other", "JG_HCD_DC_NAME": "dc606"})
    assert "LOCAL=other" in r.stdout and "differs from the datacenter name 'dc606'" in r.stderr
    assert r.calls == []


def test_cql_exec_falls_back_to_cassandra_pod(run):
    pods = {"items": [{"metadata": {"name": "datastax606-dc606-wxd-rack-sts-0"},
                       "status": {"conditions": [{"type": "Ready", "status": "True"}]}}]}
    responses = wxd_responses([
        {"match": r"^get deployment datastax606-dc606-cqlsh", "rc": 1, "stderr": "NotFound"},
        {"match": r"^get pods -n cpd-operands -l cassandra\.datastax\.com/cluster=datastax606", "stdout": json.dumps(pods)},
        {"match": r"^exec -i -n cpd-operands datastax606-dc606-wxd-rack-sts-0 -c cassandra", "stdout": fix("cqlsh_local_dc_dc606.txt")},
    ])
    r = run('jg_resolve_backend; jg_discover_local_dc; echo "LOCAL=$JG_LOCAL_DC"', env=WXD_ENV, responses=responses)
    assert r.returncode == 0, r.stderr
    assert "LOCAL=dc606" in r.stdout


def test_cql_exec_refused_for_external(run, tmp_path):
    q = tmp_path / "q.cql"
    q.write_text("SELECT 1;")
    r = run(f"jg_cql_exec ns sec {q}", env={"JANUSGRAPH_BACKEND": "external"})
    assert r.returncode != 0 and "no cqlsh pod for external" in r.stderr and r.calls == []


def test_keyspace_rf_check_reports_drift(run):
    responses = wxd_responses([{"match": CQLSH_DEPLOY, "stdout": fix("cqlsh_replication.txt")}])
    r = run('jg_resolve_backend; JG_NTS_DC=dc606 JG_RF=1 jg_keyspace_rf_check; echo "DRIFT=$REPLY"',
            env={**WXD_ENV, "JANUSGRAPH_GRAPHS": "social,missing"}, responses=responses)
    assert r.returncode == 0, r.stderr
    assert "DRIFT=2" in r.stdout
    assert "social: {'class': 'org.apache.cassandra.locator.SimpleStrategy'" in r.stderr
    assert "missing: not found" in r.stderr
    assert "janusgraph_configmgmt" not in r.stderr


# --- image ----------------------------------------------------------------------------------------------------

def test_image_ref_public_and_private(run):
    r = run('jg_image_ref; echo "IMG=$JG_IMAGE"')
    assert "IMG=docker.io/janusgraph/janusgraph@sha256:de20eecf766f639ed31c5c3d6c18e0f82669b83d9ec91f477935643eb7ea2b65" in r.stdout
    r = run('jg_image_ref; echo "IMG=$JG_IMAGE"', env={"JANUSGRAPH_IMAGE_SOURCE": "private",
                                                     "JANUSGRAPH_PRIVATE_REGISTRY_HOST": "reg.example:5000"})
    assert "IMG=reg.example:5000/janusgraph/janusgraph@sha256:de20eecf" in r.stdout
    r = run("jg_image_ref", env={"JANUSGRAPH_IMAGE_SOURCE": "private"})
    assert r.returncode != 0 and "JANUSGRAPH_PRIVATE_REGISTRY_HOST" in r.stderr
    assert r.calls == []


# --- render ---------------------------------------------------------------------------------------------------

def test_render_values_from_env_mode_0600(run, tree, tmp_path):
    if not (REPO / "src/helpers/janusgraph_render.py").exists():
        pytest.skip("janusgraph_render.py (owner B) not written yet")
    tpl = tmp_path / "t.j2"
    tpl.write_text("name={{ JANUSGRAPH_NAME }} dc={{ JG_NTS_DC }}\n")
    out = tmp_path / "out/t.txt"
    r = run(f"jg_render {tpl} {out}", env={"JG_NTS_DC": "dc606"})
    assert r.returncode == 0, r.stderr
    assert out.read_text() == "name=janusgraph dc=dc606\n"
    assert oct(out.stat().st_mode & 0o777) == "0o600"


# --- Gremlin --------------------------------------------------------------------------------------------------

def gremlin_responses(*extra):
    return [{"match": PODS, "stdout": fix("pods_janusgraph.json")}, *extra]


def test_pods_ready_only(run):
    r = run("jg_pods", responses=gremlin_responses())
    assert r.stdout.split() == ["janusgraph-7d9f-aaaaa", "janusgraph-7d9f-bbbbb"] and r.writes == []


def test_gremlin_request_body_and_unwrap(run, tree):
    responses = gremlin_responses({"match": r"^exec -i -n janusgraph janusgraph-7d9f-aaaaa -- sh -c",
                                   "stdout": fix("gremlin_close_stale.json")})
    groovy = tree / "src/helpers/janusgraph_templates/groovy/close_stale.groovy"
    r = run(f"jg_gremlin pod/janusgraph-7d9f-aaaaa {groovy} '{{\"live\":[\"a\"]}}'", responses=responses)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == [{"social": ["0a8300541-janusgraph-old8"]}]
    body = json.loads(r.stdins[0])
    assert body == {"gremlin": groovy.read_text(), "bindings": {"live": ["a"]}}
    call = [c for c in r.calls if " exec " in f" {c} "][0]
    assert "/etc/opt/jg-gremlin/password" in call and "localhost:8182" in call


def test_gremlin_error_status_dies(run, tree):
    responses = gremlin_responses({"match": r"^exec ", "stdout": fix("gremlin_error.json")})
    groovy = tree / "src/helpers/janusgraph_templates/groovy/graph_names.groovy"
    r = run(f"jg_gremlin janusgraph-7d9f-aaaaa {groovy}", responses=responses)
    assert r.returncode != 0 and "status 598" in r.stderr and "evaluationTimeout" in r.stderr


def test_graph_names(run):
    responses = gremlin_responses({"match": r"^exec ", "stdout": fix("gremlin_graph_names.json")})
    r = run("jg_graph_names", responses=responses)
    assert r.stdout.split() == ["fraud", "social"]


def test_graph_create_new_lucene_sequence(run):
    created = fix("gremlin_created.json")
    names_after = json.dumps({"status": {"code": 200}, "result": {"data": {"@type": "g:List",
                                                                           "@value": ["fraud", "orders", "social"]}}})
    responses = wxd_responses(gremlin_responses(
        {"match": r"^exec .* janusgraph-7d9f-aaaaa ", "stdout": fix("gremlin_graph_names.json"), "max": 1},
        {"match": r"^exec .* janusgraph-7d9f-aaaaa ", "stdout": created, "max": 1},
        {"match": r"^exec .* janusgraph-7d9f-aaaaa ", "stdout": names_after, "max": 1},
        {"match": CQLSH_DEPLOY, "stdout": fix("cqlsh_keyspaces.txt"), "max": 1},
        {"match": CQLSH_DEPLOY, "stdout": fix("cqlsh_keyspaces.txt").replace("social", "social\n orders")},
    ))
    r = run("jg_resolve_backend >/dev/null; jg_graph_create orders", env={**WXD_ENV, "JANUSGRAPH_INDEX_BACKEND": "lucene"},
            responses=responses)
    assert r.returncode == 0, r.stderr
    assert "Graph orders: created" in r.stdout
    create_body = json.loads(r.stdins[2])     # stdins: names, keyspaces(cql), create, names, keyspaces
    assert create_body["bindings"] == {"name": "orders", "indexDirRoot": "/var/lib/janusgraph/index"}
    assert "stub create_graph" in create_body["gremlin"] or "create" in create_body["gremlin"]


def test_graph_create_refuses_foreign_keyspace(run):
    responses = wxd_responses(gremlin_responses(
        {"match": r"^exec .* janusgraph-7d9f-aaaaa ", "stdout": fix("gremlin_graph_names.json")},
        {"match": CQLSH_DEPLOY, "stdout": fix("cqlsh_keyspaces.txt")},
    ))
    r = run("jg_resolve_backend >/dev/null; jg_graph_create reaper_db", env=WXD_ENV, responses=responses)
    assert r.returncode != 0 and "reserved" in r.stderr
    r = run("jg_resolve_backend >/dev/null; jg_graph_create system_auth2", env=WXD_ENV, responses=responses)
    assert r.returncode != 0 and "reserved" in r.stderr
    foreign = fix("cqlsh_keyspaces.txt").replace("social", "social\n ledger")
    next(e for e in responses if e["match"] == CQLSH_DEPLOY)["stdout"] = foreign
    r = run("jg_resolve_backend >/dev/null; jg_graph_create ledger", env=WXD_ENV, responses=responses)
    assert r.returncode != 0 and "Keyspace 'ledger' already exists and is not a graph" in r.stderr
    assert not any("drop" in s or "create_graph" in s for s in r.stdins)


@pytest.mark.parametrize("bad", ["Orders", "1x", "has-dash", "a" * 49])
def test_graph_name_validation(run, bad):
    r = run(f"jg_graph_create '{bad}'")
    assert r.returncode != 0 and "must match" in r.stderr and r.calls == []


def test_graph_drop_evicts_on_every_other_pod(run):
    three = json.loads(fix("pods_janusgraph.json"))
    three["items"][2]["status"]["conditions"][0]["status"] = "True"     # three ready pods
    ok = json.dumps({"status": {"code": 200}, "result": {"data": {"@type": "g:List", "@value": ["done"]}}})
    responses = [{"match": PODS, "stdout": json.dumps(three)}, {"match": r"^exec ", "stdout": ok}]
    r = run("jg_graph_drop social", responses=responses)
    assert r.returncode == 0, r.stderr
    execs = [c.split()[5] for c in r.calls if c.split()[1] == "exec"]
    assert execs == ["janusgraph-7d9f-aaaaa", "janusgraph-7d9f-bbbbb", "janusgraph-7d9f-ccccc"]
    assert [json.loads(s)["bindings"] for s in r.stdins] == [{"name": "social"}] * 3
    assert "stub drop_graph" in json.loads(r.stdins[0])["gremlin"] or "drop" in json.loads(r.stdins[0])["gremlin"]
    assert all("evict" in json.loads(s)["gremlin"] for s in r.stdins[1:])
    assert "binding stays on the other pods" in r.stderr
    assert not any(" rollout " in f" {c} " for c in r.calls)


def test_graph_drop_restart(run):
    ok = json.dumps({"status": {"code": 200}, "result": {"data": {"@type": "g:List", "@value": ["dropped"]}}})
    r = run("jg_graph_drop social --restart", responses=gremlin_responses({"match": r"^exec ", "stdout": ok}))
    assert r.returncode == 0, r.stderr
    assert "oc rollout restart deployment/janusgraph -n janusgraph" in r.calls


def test_close_stale_binds_live_pods(run):
    responses = gremlin_responses({"match": r"^exec ", "stdout": fix("gremlin_close_stale.json")})
    r = run("jg_close_stale", responses=responses)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == {"social": ["0a8300541-janusgraph-old8"]}
    assert json.loads(r.stdins[0])["bindings"] == {"live": ["janusgraph-7d9f-aaaaa", "janusgraph-7d9f-bbbbb"]}


# --- config ---------------------------------------------------------------------------------------------------

def test_require_config_needs_vars_file(run):
    r = run("jg_require_config", env={"ENV_TARGET_FILE": "/x/cpd_vars.sh"})
    assert r.returncode != 0 and "janusgraph_vars.sh is not loaded" in r.stderr


def test_require_config_backend_specific(run):
    base = {"OCP_URL": "https://api.x:6443", "OC_LOGIN": "true"}
    r = run("jg_require_config; echo OK", env={**base, "JANUSGRAPH_BACKEND": "external"})
    assert r.returncode != 0
    assert "JANUSGRAPH_EXTERNAL_CQL_HOST JANUSGRAPH_EXTERNAL_SUPERUSER_SECRET JANUSGRAPH_HCD_LOCAL_DC" in r.stderr
    r = run("jg_require_config; echo OK", env={**base, **WXD_ENV})
    assert r.returncode == 0 and "OK" in r.stdout, r.stderr
    r = run("jg_require_config", env={**base, **WXD_ENV, "JANUSGRAPH_INDEX_BACKEND": "opensearch"})
    assert r.returncode != 0 and "x_janusgraph_attach_index_backend.sh" in r.stderr
