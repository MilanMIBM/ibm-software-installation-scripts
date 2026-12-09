"""scripts/install_janusgraph install steps 1.0-3.1 and the full chain (implementation-contract.md section 10.2, 10.6).

Every script runs from a temp copy of the repo pieces it needs, with the fake `oc` first on PATH (behind a wrapper
that records the stdin of every `oc exec`), a temp HOME and a generated janusgraph_vars.sh. Nothing reaches a
cluster or the network.
"""

import base64
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
FAKE_TOOL = REPO / "tests/fakes/confluent/fake_tool.py"
FIX = REPO / "tests/fixtures/janusgraph"
JG = "scripts/install_janusgraph"
STEPS = {
    "1.0": f"{JG}/1_prepare_backend/1.0_resolve_hcd_backend.sh",
    "1.1": f"{JG}/1_prepare_backend/1.1_prepare_hcd_role.sh",
    "1.2": f"{JG}/1_prepare_backend/1.2_verify_cql_connectivity.sh",
    "2.0": f"{JG}/2_deploy_janusgraph/2.0_prepare_namespace.sh",
    "2.1": f"{JG}/2_deploy_janusgraph/2.1_render_manifests.sh",
    "2.2": f"{JG}/2_deploy_janusgraph/2.2_deploy_janusgraph.sh",
    "2.3": f"{JG}/2_deploy_janusgraph/2.3_expose_gremlin.sh",
    "2.4": f"{JG}/2_deploy_janusgraph/2.4_get_instance_details.sh",
    "3.0": f"{JG}/3_post_install/3.0_init_graphs.sh",
    "3.1": f"{JG}/3_post_install/3.1_smoke_test.sh",
    "3.2": f"{JG}/3_post_install/3.2_toggle_external_access.sh",
    "chain": f"{JG}/0_x_full_quick_install_script/full_janusgraph_installprocess.sh",
}
MUTATING = {"apply", "create", "delete", "patch", "label", "annotate", "adm", "rollout", "scale", "replace", "set"}
CQLSH = r"^exec -i -n cpd-operands deploy/datastax606-dc606-cqlsh "
POD = "janusgraph-7d9f-aaaaa"
PODS = r"^get pods -n janusgraph -l app\.kubernetes\.io/part-of=janusgraph,app\.kubernetes\.io/instance=janusgraph -o json"

WRAPPER = """#!/bin/bash
rec=0
for a in "$@"; do [ "$a" = exec ] && rec=1; done
if [ "$1" = apply ] && [[ " $* " == *" -f - "* ]]; then rec=1; fi
if [ $rec = 1 ]; then
  n=$(ls "$STDIN_DIR" | wc -l | tr -d ' ')
  cat > "$STDIN_DIR/$n.in"
fi
exec "$REAL_OC" "$@"
"""

VARS = """[[ "${ENV_TARGET:-}" == janusgraph || "${ENV_TARGET:-}" == *janusgraph_vars.sh ]] || return 0
export OCP_URL='https://api.fake:6443'
export OC_LOGIN='oc whoami'
export JANUSGRAPH_BACKEND='%(backend)s'
export JANUSGRAPH_HCD_NAMESPACE='cpd-operands'
export JANUSGRAPH_MC_PROJECT='hcd'
export JANUSGRAPH_NAME='janusgraph'
export JANUSGRAPH_NAMESPACE='janusgraph'
export JANUSGRAPH_GRAPHS='%(graphs)s'
export JANUSGRAPH_INDEX_BACKEND='%(index)s'
export JANUSGRAPH_ENDPOINT_MODE='%(mode)s'
export JANUSGRAPH_INDEX_STORAGE_CLASS='fake-rbd'
"""


def b64(s):
    return base64.b64encode(s.encode()).decode()


def fix(name):
    return (FIX / name).read_text()


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    root = tmp_path_factory.mktemp("jg-steps")
    shutil.copy2(REPO / "env_bootstrap.sh", root / "env_bootstrap.sh")
    shutil.copytree(REPO / "src/helpers", root / "src/helpers", ignore=shutil.ignore_patterns("__pycache__"))
    (root / "scripts").mkdir()
    shutil.copy2(REPO / "scripts/source_env_setup.sh", root / "scripts/source_env_setup.sh")
    shutil.copytree(REPO / JG, root / JG)
    if (REPO / ".venv").exists():
        (root / ".venv").symlink_to(REPO / ".venv")
    return root


@pytest.fixture
def step(tree, tmp_path):
    bin_dir, real_dir, stdin_dir = tmp_path / "bin", tmp_path / "real", tmp_path / "stdin"
    for d in (bin_dir, real_dir, stdin_dir):
        d.mkdir()
    (real_dir / "oc").symlink_to(FAKE_TOOL)
    (bin_dir / "oc").write_text(WRAPPER)
    (bin_dir / "oc").chmod(0o755)
    for name in ("kubectl", "helm", "curl", "sleep"):
        (bin_dir / name).symlink_to(FAKE_TOOL)
    log = tmp_path / "calls.log"
    configs = tree / "configs"
    shutil.rmtree(configs, ignore_errors=True)

    def _run(key, *args, backend="wxd", graphs="social", index="none", mode="local", env=None, responses=None):
        (configs / "janusgraph_config").mkdir(parents=True, exist_ok=True)
        (configs / "janusgraph_config/janusgraph_vars.sh").write_text(
            VARS % {"backend": backend, "graphs": graphs, "index": index, "mode": mode})
        for f in list(stdin_dir.iterdir()) + [log]:
            f.unlink(missing_ok=True)
        full = {"PATH": f"{bin_dir}:/usr/bin:/bin:/opt/homebrew/bin", "HOME": str(tmp_path), "FAKE_LOG": str(log),
                "TMPDIR": str(tmp_path), "REAL_OC": str(real_dir / "oc"), "STDIN_DIR": str(stdin_dir),
                "MCM_STATE_FILE": str(tmp_path / "mcm.sh"), "JANUSGRAPH_DEPLOY_TIMEOUT": "30"}
        if responses is not None:
            p = tmp_path / "responses.json"
            p.write_text(json.dumps(responses))
            full["FAKE_RESPONSES"] = str(p)
        full.update(env or {})
        r = subprocess.run(["zsh", str(tree / STEPS.get(key, key)), *args], cwd=tree, env=full, capture_output=True,
                           text=True, timeout=180, check=False, stdin=subprocess.DEVNULL)
        r.calls = log.read_text().splitlines() if log.exists() else []
        r.writes = [c for c in r.calls if c.split()[0] == "oc" and len(c.split()) > 1 and c.split()[1] in MUTATING
                    and "--dry-run=server" not in c]
        r.stdins = [(stdin_dir / f"{i}.in").read_text() for i in range(len(list(stdin_dir.iterdir())))]
        r.rendered = configs / "janusgraph_config/rendered/janusgraph"
        return r

    _run.tree = tree
    return _run


def wxd(extra=()):
    return [
        *extra,
        {"match": r"^get cassandradatacenters\.cassandra\.datastax\.com -n cpd-operands -o name$",
         "stdout": "cassandradatacenter.cassandra.datastax.com/dc606\n"},
        {"match": r"^get cassandradatacenters\.cassandra\.datastax\.com -n cpd-operands -o json$",
         "stdout": fix("cassdc_list_cpd_operands.json")},
        {"match": r"^get cassandradatacenters\.cassandra\.datastax\.com -n cpd-operands -o jsonpath", "stdout": "dc606\n"},
        {"match": r"^get cassandradatacenters\.cassandra\.datastax\.com dc606 -n cpd-operands -o json$",
         "stdout": fix("cassdc_dc606.json")},
        {"match": r"^get secret datastax606-superuser -n cpd-operands -o jsonpath=\{\.data\.username\}",
         "stdout": b64("datastax606-superuser")},
        {"match": r"^get secret datastax606-superuser -n cpd-operands -o jsonpath=\{\.data\.password\}",
         "stdout": b64("s3cr3t-super")},
        {"match": CQLSH + r".*", "stdout": fix("cqlsh_local_dc_dc606.txt")},
    ]


def secrets(cql=True, gremlin=True):
    out = []
    if cql:
        out += [{"match": r"^get secret janusgraph-cql -n janusgraph -o jsonpath=\{\.data\.username\}", "stdout": b64("janusgraph")},
                {"match": r"^get secret janusgraph-cql -n janusgraph -o jsonpath=\{\.data\.password\}", "stdout": b64("cqlPW123")}]
    if gremlin:
        out += [{"match": r"^get secret janusgraph-gremlin -n janusgraph -o jsonpath=\{\.data\.username\}", "stdout": b64("admin")},
                {"match": r"^get secret janusgraph-gremlin -n janusgraph -o jsonpath=\{\.data\.password\}", "stdout": b64("gremPW456")},
                {"match": r"^get secret janusgraph-gremlin -n janusgraph -o jsonpath=\{\.data\.hmacSecret\}", "stdout": b64("hmacSEC789")}]
    return out


# --- every script: syntax, help -------------------------------------------------------------------------------

@pytest.mark.parametrize("key", list(STEPS))
def test_syntax_and_executable(key):
    f = REPO / STEPS[key]
    assert os.access(f, os.X_OK), f"{f} is not executable"
    assert subprocess.run(["zsh", "-n", str(f)], capture_output=True).returncode == 0


@pytest.mark.parametrize("key", [k for k in STEPS if k != "chain"])
def test_help_runs_without_cluster(step, key):
    r = step(key, "-h")
    assert r.returncode == 0, r.stderr
    assert "--dry-run" in r.stdout or "--backend" in r.stdout
    assert r.writes == []


@pytest.mark.parametrize("key", [k for k in STEPS if k != "chain"])
def test_unknown_option_refused(step, key):
    r = step(key, "--nope")
    assert r.returncode != 0 and "Unknown option: --nope" in r.stderr
    assert r.writes == []


# --- 1.0 resolve ----------------------------------------------------------------------------------------------

def test_resolve_prints_summary(step):
    r = step("1.0", responses=wxd())
    assert r.returncode == 0, r.stderr
    for text in ("cpd-operands", "datastax606", "dc606", "hcd 2.0.7, 1 node(s)", "Replication factor", "1",
                 "datastax606-dc606-service.cpd-operands.svc:9042", "1.2.0 (docker.io/janusgraph/janusgraph@sha256:"):
        assert text in r.stdout, text
    assert r.writes == []


def test_no_datacenter_exits_3_with_next_steps_wxd(step):
    r = step("1.0", responses=[{"match": r"^get cassandradatacenters\.cassandra\.datastax\.com -n cpd-operands -o name", "stdout": ""}])
    assert r.returncode == 3
    assert "no HCD datacenter found in cpd-operands" in r.stderr
    assert "4.5_provision_datastax_hcd.sh" in r.stderr and "full_janusgraph_installprocess.sh" in r.stderr
    assert r.writes == []


def test_no_datacenter_exits_3_with_next_steps_mc(step):
    responses = [{"match": r"^get namespaces -l mission-control\.datastax\.com/is-project=true", "stdout": fix("namespaces_projects.json")},
                 {"match": r"^get cassandradatacenters\.cassandra\.datastax\.com -n dtx-k4qr604i -o name", "stdout": ""}]
    r = step("1.0", backend="mc", responses=responses)
    assert r.returncode == 3
    assert "project hcd" in r.stderr and "Mission Control UI" in r.stderr and "3.4_create_hcd_cluster.sh --project hcd" in r.stderr


# --- 1.1 role -------------------------------------------------------------------------------------------------

def test_role_dry_run_makes_no_writes_and_masks_password(step):
    r = step("1.1", "--dry-run", responses=wxd([{"match": r"^get secret janusgraph-cql -n janusgraph$", "rc": 1, "stderr": "NotFound"},
                                                 {"match": r"^get namespace janusgraph$", "rc": 1, "stderr": "NotFound"}]))
    assert r.returncode == 0, r.stderr
    assert r.writes == []
    assert 'CREATE ROLE IF NOT EXISTS "janusgraph"' in r.stdout and "PASSWORD = '***'" in r.stdout
    assert "GRANT CREATE ON ALL KEYSPACES TO \"janusgraph\"" in r.stdout
    assert not [x for x in r.stdins if "CREATE ROLE" in x]     # the CQL was only printed


def test_role_creates_secret_and_role_without_password_in_argv(step):
    responses = wxd([{"match": r"^get secret janusgraph-cql -n janusgraph$", "rc": 1, "stderr": "NotFound", "max": 1},
                     {"match": r"^get namespace janusgraph$", "rc": 1, "stderr": "NotFound", "max": 1},
                     *secrets(gremlin=False)])
    r = step("1.1", responses=responses)
    assert r.returncode == 0, r.stderr
    secret_json = [s for s in r.stdins if s.startswith("{")][0]
    secret = json.loads(secret_json)
    assert secret["metadata"]["name"] == "janusgraph-cql" and secret["metadata"]["namespace"] == "janusgraph"
    assert secret["metadata"]["labels"]["app.kubernetes.io/managed-by"] == "janusgraph-scripts"
    assert base64.b64decode(secret["data"]["username"]) == b"janusgraph"
    assert len(base64.b64decode(secret["data"]["password"])) == 24
    cql = [s for s in r.stdins if "CREATE ROLE" in s][0]
    first, rest = cql.split("\n", 1)
    assert first == "s3cr3t-super"            # superuser password: stdin only
    assert 'CREATE ROLE IF NOT EXISTS "janusgraph" WITH PASSWORD = \'cqlPW123\' AND LOGIN = true;' in rest
    assert 'ALTER ROLE' not in rest and 'GRANT CREATE ON ALL KEYSPACES TO "janusgraph"' in rest
    argv = "\n".join(r.calls)
    assert "cqlPW123" not in argv and "s3cr3t-super" not in argv
    assert "Role janusgraph ready" in r.stdout


def test_role_remove_drops_role_and_secret(step):
    r = step("1.1", "--remove", "--yes", responses=wxd(secrets(gremlin=False)))
    assert r.returncode == 0, r.stderr
    assert any("DROP ROLE IF EXISTS \"janusgraph\"" in s for s in r.stdins)
    assert any(c.startswith("oc delete secret janusgraph-cql") for c in r.calls)
    assert not any("DROP KEYSPACE" in s for s in r.stdins)


# --- 1.2 verify -----------------------------------------------------------------------------------------------

def test_verify_probe_keyspace_uses_nts_and_role_login(step):
    responses = wxd(secrets(gremlin=False))
    r = step("1.2", responses=responses)
    assert r.returncode == 0, r.stderr
    probe = [s for s in r.stdins if "janusgraph_probe" in s][0]
    assert probe.startswith("cqlPW123\n")
    assert "CREATE KEYSPACE IF NOT EXISTS janusgraph_probe WITH replication = {'class': 'NetworkTopologyStrategy', 'dc606': 1};" in probe
    assert "DROP KEYSPACE janusgraph_probe;" in probe
    assert "CQL OK as janusgraph" in r.stdout


def test_verify_dry_run_no_exec(step):
    r = step("1.2", "--dry-run", responses=wxd(secrets(gremlin=False)))
    assert r.returncode == 0 and r.writes == []
    assert "janusgraph_probe" in r.stdout
    assert not [s for s in r.stdins if "janusgraph_probe" in s]


# --- 2.0 namespace --------------------------------------------------------------------------------------------

def test_namespace_creates_gremlin_secret_no_scc(step):
    responses = wxd([{"match": r"^get namespace janusgraph$", "rc": 1, "stderr": "NotFound", "max": 1},
                     {"match": r"^get secret janusgraph-gremlin -n janusgraph$", "rc": 1, "stderr": "NotFound"},
                     {"match": r"^get networkpolicy -n cpd-operands", "stdout": json.dumps({"items": []})}])
    r = step("2.0", responses=responses)
    assert r.returncode == 0, r.stderr
    assert not any(" adm " in f" {c} " or "scc" in c for c in r.calls)
    secret_calls = [c for c in r.calls if c.startswith("oc apply -f -")]
    assert len(secret_calls) >= 2     # namespace + Secret
    assert "No NetworkPolicy isolates the HCD pods" in r.stdout


def _np(selector):
    return json.dumps({"items": [{"spec": {"podSelector": selector, "policyTypes": ["Ingress"]}}]})


def test_namespace_never_creates_policy_by_default(step):
    pol = _np({"matchLabels": {"cassandra.datastax.com/cluster": "datastax606"}})
    r = step("2.0", responses=wxd([{"match": r"^get networkpolicy -n cpd-operands", "stdout": pol}]))
    assert r.returncode == 0, r.stderr
    assert not any("networkpolicy-allow-cql.yaml" in c and c.startswith("oc apply -f") for c in r.calls)
    assert "isolates the database pods" in r.stderr + r.stdout


def test_namespace_applies_policy_only_with_opt_in(step):
    pol = _np({"matchLabels": {"cassandra.datastax.com/cluster": "datastax606"}})
    r = step("2.0", responses=wxd([{"match": r"^get networkpolicy -n cpd-operands", "stdout": pol}]),
             env={"JANUSGRAPH_ALLOW_CQL_NETWORKPOLICY": "true"})
    assert r.returncode == 0, r.stderr
    assert any("networkpolicy-allow-cql.yaml" in c and c.startswith("oc apply -f") for c in r.calls)
    text = (r.rendered / "networkpolicy-allow-cql.yaml").read_text()
    assert "allow-janusgraph-cql-janusgraph" in text and "port: 9042" in text


def test_namespace_ignores_policies_for_other_apps(step):
    pol = _np({"matchExpressions": [{"key": "k8s.enterprisedb.io/cluster", "operator": "In", "values": ["x"]}]})
    r = step("2.0", responses=wxd([{"match": r"^get networkpolicy -n cpd-operands", "stdout": pol}]),
             env={"JANUSGRAPH_ALLOW_CQL_NETWORKPOLICY": "true"})
    assert r.returncode == 0, r.stderr
    assert not any("networkpolicy-allow-cql.yaml" in c for c in r.calls)
    assert "No NetworkPolicy isolates the HCD pods" in r.stdout


# --- 2.1 render -----------------------------------------------------------------------------------------------

def test_render_dry_run_has_no_secrets_and_no_writes(step):
    r = step("2.1", "--dry-run", responses=wxd([{"match": r"^get secret janusgraph-cql -n janusgraph$", "rc": 1, "stderr": "NotFound"}]))
    assert r.returncode == 0, r.stderr
    assert r.writes == []
    props = (r.rendered / "configmgmt.properties").read_text()
    assert "storage.password=<generated-at-install>" in props


def test_render_real_files_private_and_correct(step):
    r = step("2.1", responses=wxd(secrets()))
    assert r.returncode == 0, r.stderr
    props = (r.rendered / "configmgmt.properties").read_text()
    for want in ("storage.password=cqlPW123", "storage.cql.local-datacenter=dc606", "NetworkTopologyStrategy",
                 "storage.cql.replication-strategy-options=dc606,1", "storage.cql.init-wait-time=2000",
                 "storage.cql.keyspace=janusgraph_configmgmt", "storage.hostname=datastax606-dc606-service.cpd-operands.svc"):
        assert want in props, want
    dep = (r.rendered / "deployment.yaml").read_text()
    assert "openshift.io/required-scc: restricted-v2" in dep and "runAsUser" not in dep
    assert "docker.io/janusgraph/janusgraph@sha256:" in dep
    sec = (r.rendered / "secret-config.yaml").read_text()
    assert "cqlPW123" in sec and "gremPW456" in sec and "hmacSEC789" in sec
    for f in r.rendered.iterdir():
        assert oct(f.stat().st_mode & 0o777) == "0o600", f
    assert oct(r.rendered.stat().st_mode & 0o777) == "0o700"
    assert not (r.rendered / "pvc-lucene.yaml").exists()
    assert r.writes == []
    assert "cqlPW123" not in r.stdout + r.stderr


def test_render_lucene_makes_pvc_and_single_replica(step):
    r = step("2.1", index="lucene", env={"JANUSGRAPH_REPLICAS": "3"}, responses=wxd(secrets()))
    assert r.returncode == 0, r.stderr
    assert (r.rendered / "pvc-lucene.yaml").exists()
    dep = (r.rendered / "deployment.yaml").read_text()
    assert "replicas: 1" in dep and "Recreate" in dep
    assert "index.search.backend=lucene" in (r.rendered / "template-extra.properties").read_text()


# --- 2.2 deploy -----------------------------------------------------------------------------------------------

def render_first(step, **kw):
    r = step("2.1", responses=wxd(secrets()), **kw)
    assert r.returncode == 0, r.stderr


READY = {"match": r"^get deployment janusgraph -n janusgraph -o jsonpath=\{\.metadata\.generation", "stdout": "1 1 1 1 1 1"}


def test_deploy_requires_render(step):
    r = step("2.2", responses=wxd())
    assert r.returncode != 0 and "run 2.1_render_manifests.sh first" in r.stderr


def test_deploy_dry_run_applies_nothing(step):
    render_first(step)
    r = step("2.2", "--dry-run", responses=wxd())
    assert r.returncode == 0, r.stderr
    assert r.writes == []
    assert [c for c in r.calls if "--dry-run=server" in c]


def test_deploy_applies_in_order_and_restarts_on_config_change(step):
    render_first(step)
    responses = wxd([READY,
                     {"match": r"^get secret janusgraph-config -n janusgraph -o jsonpath=\{\.data\}", "stdout": "{\"a\":\"1\"}", "max": 1},
                     {"match": r"^get secret janusgraph-config -n janusgraph -o jsonpath=\{\.data\}", "stdout": "{\"a\":\"2\"}"},
                     {"match": PODS, "stdout": fix("pods_janusgraph.json")}])
    r = step("2.2", responses=responses)
    assert r.returncode == 0, r.stderr
    applied = [c.split("/")[-1] for c in r.calls if c.startswith("oc apply -f ") and "--dry-run" not in c]
    assert applied == ["secret-config.yaml", "deployment.yaml", "service.yaml"]
    assert any(c.startswith("oc rollout restart deployment/janusgraph -n janusgraph") for c in r.calls)
    assert "Deployment janusgraph: 1/1 ready (100%)" in r.stdout
    assert "Closing stale graph instances" in r.stdout


def test_deploy_no_restart_when_config_unchanged(step):
    render_first(step)
    responses = wxd([READY, {"match": r"^get secret janusgraph-config -n janusgraph -o jsonpath=\{\.data\}", "stdout": "{\"a\":\"1\"}"}])
    r = step("2.2", responses=responses)
    assert r.returncode == 0, r.stderr
    assert not any("rollout restart" in c for c in r.calls)


def test_deploy_times_out_with_hint(step):
    render_first(step)
    responses = wxd([{"match": r"^get deployment janusgraph -n janusgraph -o jsonpath=\{\.metadata\.generation", "stdout": "1 1 1 1 0 0"}])
    r = step("2.2", "--timeout", "1", responses=responses)
    assert r.returncode != 0 and "not ready after 1s" in r.stderr


# --- 2.3 expose -----------------------------------------------------------------------------------------------

def test_expose_local_removes_our_route(step):
    r = step("2.3", mode="local")
    assert r.returncode == 0, r.stderr
    assert any(c.startswith("oc delete route -n janusgraph -l app.kubernetes.io/managed-by=janusgraph-scripts") for c in r.calls)
    assert not any(c.startswith("oc apply") for c in r.calls)


@pytest.mark.parametrize("mode", ["public", "both"])
def test_expose_public_applies_route(step, mode):
    render_first(step, mode=mode)
    r = step("2.3", mode=mode, responses=[{"match": r"^get route janusgraph -n janusgraph -o jsonpath", "stdout": "jg.apps.example.com"}])
    assert r.returncode == 0, r.stderr
    assert any(c.startswith("oc apply -f") and c.endswith("route.yaml") for c in r.calls)
    assert "https://jg.apps.example.com" in r.stdout
    assert "haproxy.router.openshift.io/timeout: 2m" in (r.rendered / "route.yaml").read_text()


# --- 2.4 details ----------------------------------------------------------------------------------------------

def test_details_dry_run_hides_password(step):
    r = step("2.4", "--dry-run", responses=secrets())
    assert r.returncode == 0, r.stderr
    assert "JANUSGRAPH_GREMLIN_INTERNAL_URL=ws://janusgraph.janusgraph.svc:8182/gremlin" in r.stdout
    assert "JANUSGRAPH_TRAVERSALS=social_traversal" in r.stdout
    assert "gremPW456" not in r.stdout + r.stderr
    assert r.writes == []


def test_details_file_is_private_mc_backend(step, tmp_path):
    responses = [{"match": r"^get namespaces -l mission-control\.datastax\.com/is-project=true", "stdout": fix("namespaces_projects.json")},
                 *secrets()]
    r = step("2.4", backend="mc", responses=responses)
    assert r.returncode == 0, r.stderr
    f = step.tree / "configs/janusgraph_config/managed-service-instances/janusgraph/janusgraph-instance_details.sh"
    assert f.exists() and oct(f.stat().st_mode & 0o777) == "0o600"
    text = f.read_text()
    assert "export JANUSGRAPH_GREMLIN_PASSWORD='gremPW456'" in text and "social_traversal" in text
    assert "Connect (Python" in r.stdout and "gremPW456" not in r.stdout


# --- 3.0 graphs -----------------------------------------------------------------------------------------------

def graph_responses(n=1):
    return wxd([
        {"match": CQLSH, "stdout": fix("cqlsh_local_dc_dc606.txt"), "max": 1},
        {"match": PODS, "stdout": fix("pods_janusgraph.json")},
        {"match": r"^exec -i -n janusgraph janusgraph-7d9f-aaaaa ", "stdout": fix("gremlin_graph_names.json")},
        {"match": CQLSH, "stdout": fix("cqlsh_keyspaces.txt").replace("social", "social\n fraud"), "max": n},
        {"match": CQLSH, "stdout": fix("cqlsh_replication.txt")},
        *secrets(),
    ])


def test_graphs_dry_run(step):
    r = step("3.0", "--dry-run", responses=wxd())
    assert r.returncode == 0, r.stderr
    assert r.writes == []
    assert "create graph(s): social" in r.stdout and "NTS {dc606: 1}" in r.stdout


def test_graphs_creates_template_then_each_graph_one_request_each(step):
    r = step("3.0", graphs="social,fraud", responses=graph_responses(2))
    assert r.returncode == 0, r.stderr
    bodies = [json.loads(s) for s in r.stdins if s.startswith("{") and "gremlin" in s]
    scripts = [b["gremlin"] for b in bodies]
    assert any("createTemplateConfiguration" in s for s in scripts)
    creates = [b for b in bodies if "ConfiguredGraphFactory.create(name)" in b["gremlin"]]
    assert [c["bindings"]["name"] for c in creates] == ["social", "fraud"]       # one graph per request
    tpl = [b for b in bodies if "createTemplateConfiguration" in b["gremlin"]][0]
    assert json.loads(tpl["bindings"]["extraJson"]) == {"schema.default": "none"}
    assert "Graph social (1/2, 50%)" in r.stdout and "Graph fraud (2/2, 100%)" in r.stdout
    assert "cqlPW123" not in "\n".join(s for s in r.stdins if s.startswith("{"))   # no password in any request


def test_graphs_lucene_passes_index_dir_binding(step):
    r = step("3.0", index="lucene", responses=graph_responses())
    assert r.returncode == 0, r.stderr
    creates = [json.loads(s) for s in r.stdins if s.startswith("{") and "ConfiguredGraphFactory.create(name)" in s]
    assert creates[0]["bindings"]["indexDirRoot"] == "/var/lib/janusgraph/index"
    tpl = [json.loads(s) for s in r.stdins if s.startswith("{") and "createTemplateConfiguration" in s][0]
    assert json.loads(tpl["bindings"]["extraJson"])["index.search.backend"] == "lucene"


def test_graphs_reject_bad_graph_name(step):
    r = step("3.0", "--graphs", "Bad-Name", responses=wxd())
    assert r.returncode != 0 and "must match [a-z][a-z0-9_]" in r.stderr


# --- 3.1 smoke ------------------------------------------------------------------------------------------------

def smoke_responses(code="200"):
    return wxd([
        {"match": PODS, "stdout": fix("pods_janusgraph.json")},
        {"match": r"^exec -i -n janusgraph janusgraph-7d9f-aaaaa -- sh -c .*http_code", "stdout": code},
        {"match": r"^exec -i -n janusgraph janusgraph-7d9f-aaaaa ", "stdout": fix("gremlin_graph_names.json")},
    ])


def test_smoke_passes_on_every_graph_via_pod_and_service(step):
    r = step("3.1", responses=smoke_responses())
    assert r.returncode == 0, r.stderr
    assert len(re.findall(r"^PASS .* pod ", r.stdout, re.M)) == 2 and len(re.findall(r"^PASS .* service ", r.stdout, re.M)) == 2
    assert "http://janusgraph.janusgraph.svc:8182" in r.stdout
    assert r.writes == []


def test_smoke_fails_when_service_unreachable(step):
    r = step("3.1", responses=smoke_responses(code="503"))
    assert r.returncode != 0 and "FAIL" in r.stdout and "Smoke test failed" in r.stderr


# --- 3.2 toggle external access ----------------------------------------------------------------------------------

ROUTE_GET = r"^get route janusgraph -n janusgraph --ignore-not-found"
ROUTE_ON = {"match": ROUTE_GET, "stdout": "janusgraph-scripts|jg.apps.example.com"}
CURL = r"-X POST .*https://jg\.apps\.example\.com/"


def toggle_on_responses(code="401"):
    return [{"match": ROUTE_GET, "stdout": "", "max": 1},
            {"match": r"^get route janusgraph -n janusgraph -o jsonpath=\{\.spec\.host\}", "stdout": "jg.apps.example.com"},
            {"tool": "curl", "match": CURL, "stdout": code},
            {"match": r"^get route janusgraph -n janusgraph --ignore-not-found", "stdout": "janusgraph-scripts|jg.apps.example.com"},
            *secrets()]


def test_toggle_off_to_on_applies_route_and_checks_password(step):
    render_first(step)
    r = step("3.2", responses=toggle_on_responses())
    assert r.returncode == 0, r.stderr
    assert any(c.startswith("oc apply -f") and c.endswith("route.yaml") for c in r.calls)
    assert not any(c.startswith("oc delete") for c in r.calls)
    assert "Password check passed" in r.stderr + r.stdout and "wss://jg.apps.example.com/gremlin" in r.stdout + r.stderr
    assert 'Client("wss://jg.apps.example.com/gremlin"' in r.stdout and "gremPW456" not in r.stdout   # details refreshed (2.4)


def test_toggle_on_to_off_deletes_our_route_only(step):
    r = step("3.2", responses=[ROUTE_ON, *secrets()])
    assert r.returncode == 0, r.stderr
    assert any(c.startswith("oc delete route -n janusgraph -l app.kubernetes.io/managed-by=janusgraph-scripts,app.kubernetes.io/instance=janusgraph") for c in r.calls)
    assert not any(c.startswith("oc apply") for c in r.calls)


def test_toggle_on_removes_route_when_server_answers_without_password(step):
    render_first(step)
    r = step("3.2", responses=toggle_on_responses(code="200"))
    assert r.returncode != 0 and "WITHOUT credentials" in r.stderr
    assert any(c.startswith("oc delete route") for c in r.calls)


def test_toggle_renders_when_route_yaml_missing(step):
    r = step("3.2", "--dry-run", responses=[{"match": ROUTE_GET, "stdout": ""}])
    assert r.returncode == 0, r.stderr
    assert r.writes == []


def test_toggle_refuses_foreign_route(step):
    r = step("3.2", responses=[{"match": ROUTE_GET, "stdout": "|other.apps.example.com"}])
    assert r.returncode != 0 and "not created by these scripts" in r.stderr
    assert r.writes == []


def test_toggle_status_changes_nothing(step):
    r = step("3.2", "--status", responses=[ROUTE_ON])
    assert r.returncode == 0, r.stderr
    assert "External access: ON" in r.stderr + r.stdout and r.writes == []


# --- chain ----------------------------------------------------------------------------------------------------

def test_chain_list_steps(step):
    r = step("chain", "--list-steps")
    assert r.returncode == 0, r.stderr
    names = re.findall(r"\[run \] (\S+)", r.stdout)
    assert names == ["resolve", "role", "verify-cql", "namespace", "render", "deploy", "expose", "details", "init-graphs", "smoke"]
    assert r.writes == []


def test_chain_toggle_and_skip(step):
    r = step("chain", "--list-steps", "--skip", "smoke", env={"DO_ROLE": "false"})
    assert re.search(r"\[off \] role", r.stdout) and re.search(r"\[skip\] smoke", r.stdout)


def test_chain_exit_3_when_no_datacenter(step):
    r = step("chain", responses=[{"match": r"^get cassandradatacenters\.cassandra\.datastax\.com -n cpd-operands -o name", "stdout": ""}])
    assert r.returncode == 3
    assert "no HCD datacenter found" in r.stderr
    assert r.writes == []


def test_chain_dry_run_runs_every_step_without_writes(step):
    responses = wxd([{"match": r"^get secret janusgraph-cql -n janusgraph$", "rc": 1, "stderr": "NotFound"},
                     {"match": r"^get secret janusgraph-gremlin -n janusgraph$", "rc": 1, "stderr": "NotFound"},
                     {"match": r"^get namespace janusgraph$", "rc": 1, "stderr": "NotFound"},
                     {"match": r"^get networkpolicy -n cpd-operands", "stdout": json.dumps({"items": []})}])
    r = step("chain", "--dry-run", responses=responses)
    assert r.returncode == 0, r.stdout + r.stderr
    assert r.writes == []
    assert "Smoke" in r.stdout or "dry run" in r.stdout
