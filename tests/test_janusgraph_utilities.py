"""The x_ utilities in scripts/install_janusgraph/x_clean_or_debug_janusgraph/ (implementation-contract.md §10.3, §10.6).

Each script runs from a temp copy of the pieces it needs (env_bootstrap.sh, src/helpers, scripts/install_janusgraph) with a
janusgraph_vars.sh, the fake oc first on PATH behind a wrapper that records the stdin of every `oc exec` and can answer an
exec by its stdin or argv (the Gremlin and CQL calls differ only there), and a python3 shim that makes the generated passwords
fixed. Nothing reaches a cluster or the network.
"""

import base64
import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
FAKE_TOOL = REPO / "tests/fakes/confluent/fake_tool.py"
FIX = REPO / "tests/fixtures/janusgraph"
UD = "scripts/install_janusgraph/x_clean_or_debug_janusgraph"
SCRIPTS = ["x_janusgraph_admin.sh", "x_janusgraph_status.sh", "x_janusgraph_attach_index_backend.sh",
           "x_gremlin_console.sh", "x_uninstall_janusgraph.sh"]
WRITE_VERBS = {"apply", "create", "delete", "patch", "label", "annotate", "adm", "secrets", "exec", "rollout",
               "wait", "set", "scale", "replace", "run"}
PODS = r"^get pods -n janusgraph -l app\.kubernetes\.io/part-of=janusgraph,app\.kubernetes\.io/instance=janusgraph -o json"
NEWPW = "NewPassw0rdFixedForTests12345"

# oc wrapper: records exec stdin, answers exec by argv/stdin rules (EXEC_RULES json), else forwards to the fake.
OC_WRAPPER = f"""#!{sys.executable}
import json, os, shlex, subprocess, sys
argv = sys.argv[1:]
real = os.environ["REAL_OC"]
is_exec = "exec" in argv[:3]
data = b""
if is_exec:
    data = sys.stdin.buffer.read()
    d = os.environ["STDIN_DIR"]
    open(os.path.join(d, str(len(os.listdir(d))) + ".in"), "wb").write(data)
    rules = json.load(open(os.environ["EXEC_RULES"])) if os.path.exists(os.environ.get("EXEC_RULES", "")) else []
    text, joined = data.decode("utf-8", "replace"), " ".join(argv)
    import re
    for r in rules:
        if re.search(r.get("argv", ""), joined) and re.search(r.get("stdin", ""), text):
            with open(os.environ["FAKE_LOG"], "a") as fh:
                fh.write("oc " + " ".join(shlex.quote(a) for a in argv) + "\\n")
            sys.stdout.write(r.get("stdout", ""))
            sys.exit(int(r.get("rc", 0)))
sys.exit(subprocess.run([real] + argv, input=data if is_exec else None, stdin=None if is_exec else subprocess.DEVNULL).returncode)
"""

PY_SHIM = """#!/bin/bash
case "$*" in
  *"import secrets, string"*) printf '%s' "$NEWPW_FIXED" ;;
  *) exec /usr/bin/python3 "$@" ;;
esac
"""

VARS = """[[ "${ENV_TARGET:-}" == janusgraph || "${ENV_TARGET:-}" == *janusgraph_vars.sh ]] || return 0
export OCP_URL=https://api.x:6443 OC_LOGIN=true JANUSGRAPH_BACKEND=wxd JANUSGRAPH_HCD_NAMESPACE=cpd-operands
export JANUSGRAPH_NAME=janusgraph JANUSGRAPH_NAMESPACE=janusgraph JANUSGRAPH_GRAPHS=social,fraud
"""


def fix(name):
    return (FIX / name).read_text()


def gv(data):   # GraphSON list result, as the server answers
    return json.dumps({"status": {"code": 200}, "result": {"data": {"@type": "g:List", "@value": data}}})


def gmap(d):
    flat = []
    for k, v in d.items():
        flat += [k, v]
    return {"@type": "g:Map", "@value": flat}


def b64(s):
    return base64.b64encode(s.encode()).decode()


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    root = tmp_path_factory.mktemp("jg-util")
    (root / "scripts").mkdir()
    shutil.copy2(REPO / "env_bootstrap.sh", root / "env_bootstrap.sh")
    shutil.copy2(REPO / "scripts/source_env_setup.sh", root / "scripts/source_env_setup.sh")
    shutil.copytree(REPO / "src/helpers", root / "src/helpers", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(REPO / UD.rsplit("/", 1)[0], root / UD.rsplit("/", 1)[0])
    (root / "configs/janusgraph_config").mkdir(parents=True)
    (root / "configs/janusgraph_config/janusgraph_vars.sh").write_text(VARS)
    if (REPO / ".venv").exists():
        (root / ".venv").symlink_to(REPO / ".venv")
    return root


@pytest.fixture
def run(tree, tmp_path):
    bin_dir, real_dir, stdin_dir = tmp_path / "bin", tmp_path / "real", tmp_path / "stdin"
    for d in (bin_dir, real_dir, stdin_dir):
        d.mkdir()
    (real_dir / "oc").symlink_to(FAKE_TOOL)
    (bin_dir / "oc").write_text(OC_WRAPPER)
    (bin_dir / "oc").chmod(0o755)
    (bin_dir / "python3").write_text(PY_SHIM)
    (bin_dir / "python3").chmod(0o755)
    for name in ("kubectl", "helm", "curl", "sleep"):
        (bin_dir / name).symlink_to(FAKE_TOOL)
    log = tmp_path / "calls.log"

    def _run(script, args=(), env=None, responses=None, rules=None, stdin=""):
        log.unlink(missing_ok=True)
        for f in stdin_dir.iterdir():
            f.unlink()
        full = {"PATH": f"{bin_dir}:/usr/bin:/bin:/opt/homebrew/bin", "HOME": str(tmp_path), "FAKE_LOG": str(log),
                "MCM_CLUSTER_ROOT": "", "TMPDIR": str(tmp_path), "_CP4D_PREP_DONE": "1", "REAL_OC": str(real_dir / "oc"),
                "STDIN_DIR": str(stdin_dir), "EXEC_RULES": str(tmp_path / "rules.json"), "NEWPW_FIXED": NEWPW}
        full.pop("MCM_CLUSTER_ROOT")
        if responses is not None:
            (tmp_path / "responses.json").write_text(json.dumps(responses))
            full["FAKE_RESPONSES"] = str(tmp_path / "responses.json")
        if rules is not None:
            (tmp_path / "rules.json").write_text(json.dumps(rules))
        full.update(env or {})
        r = subprocess.run(["zsh", str(tree / UD / script), *args], check=False, env=full, capture_output=True, text=True,
                           timeout=180, input=stdin, cwd=tree)
        r.calls = log.read_text().splitlines() if log.exists() else []
        r.writes = [c for c in r.calls if c.split()[0] in ("oc", "kubectl") and len(c.split()) > 1 and c.split()[1] in WRITE_VERBS]
        r.stdins = [(stdin_dir / f"{i}.in").read_text() for i in range(len(list(stdin_dir.iterdir())))]
        return r

    return _run


def base_responses(*extra, scale="2 2/2/2"):
    return [*extra,
            {"match": r"^get pvc janusgraph-index", "rc": 1, "stderr": "NotFound\n"},
            {"match": PODS, "stdout": fix("pods_janusgraph.json")},
            {"match": r"^get deployment janusgraph -n janusgraph -o jsonpath=\{\.spec\.replicas\}", "stdout": scale},
            {"match": r"^get cassandradatacenters\.cassandra\.datastax\.com -n cpd-operands -o json$", "stdout": fix("cassdc_list_cpd_operands.json")},
            {"match": r"^get cassandradatacenters\.cassandra\.datastax\.com -n cpd-operands -o jsonpath", "stdout": "dc606\n"},
            {"match": r"^get cassandradatacenters\.cassandra\.datastax\.com dc606 -n cpd-operands -o json$", "stdout": fix("cassdc_dc606.json")},
            {"match": r"^get secret datastax606-superuser -n cpd-operands -o jsonpath=\{\.data\.username\}", "stdout": b64("datastax606-superuser")},
            {"match": r"^get secret datastax606-superuser -n cpd-operands -o jsonpath=\{\.data\.password\}", "stdout": b64("s3cr3t-super")}]


GRAPHS_RULE = {"stdin": r"List the graphs ConfiguredGraphFactory", "stdout": fix("gremlin_graph_names.json")}
STALE_RULE = {"stdin": r"Force-close JanusGraph instances", "stdout": fix("gremlin_close_stale.json")}
LOCALDC_RULE = {"stdin": r"SELECT data_center", "stdout": fix("cqlsh_local_dc_dc606.txt")}
OK_RULE = {"stdin": r"(Drop one graph|Remove a \(dropped\) graph|Create one graph)", "stdout": gv(["done"])}


# --- every script: syntax, help ---------------------------------------------------------------------------------

@pytest.mark.parametrize("script", SCRIPTS)
def test_syntax(script):
    assert subprocess.run(["zsh", "-n", str(REPO / UD / script)]).returncode == 0
    assert (REPO / UD / script).stat().st_mode & 0o100


@pytest.mark.parametrize("script", SCRIPTS)
def test_help_and_unknown_option(run, script):
    r = run(script, ["--help"])
    assert r.returncode == 0 and "Usage" not in r.stderr and r.writes == [], r.stderr
    assert script.removesuffix(".sh") in r.stdout or "JanusGraph" in r.stdout
    r = run(script, ["--bogus"])
    assert r.returncode != 0 and "Unknown option" in r.stderr and r.writes == []


# --- admin ------------------------------------------------------------------------------------------------------

def test_admin_needs_exactly_an_action(run):
    r = run("x_janusgraph_admin.sh")
    assert r.returncode != 0 and "Give one action" in r.stderr


def test_admin_list_graphs(run):
    r = run("x_janusgraph_admin.sh", ["--list-graphs"], responses=base_responses(), rules=[GRAPHS_RULE])
    assert r.returncode == 0, r.stderr
    assert r.stdout.split()[-2:] == ["fraud", "social"] or "fraud" in r.stdout and "social" in r.stdout
    assert [c for c in r.writes if not c.startswith("oc exec")] == []


def test_admin_create_graph_dry_run_and_name_check(run):
    r = run("x_janusgraph_admin.sh", ["--create-graph", "newone", "--dry-run"], responses=base_responses())
    assert r.returncode == 0 and "[dry-run]" in r.stdout and r.writes == []
    r = run("x_janusgraph_admin.sh", ["--create-graph", "Bad-Name"], responses=base_responses(), rules=[LOCALDC_RULE])
    assert r.returncode != 0 and "must match" in r.stderr and r.writes == []
    r = run("x_janusgraph_admin.sh", ["--create-graph", "system_x"], responses=base_responses(), rules=[LOCALDC_RULE])
    assert r.returncode != 0 and "reserved" in r.stderr


def test_admin_drop_requires_typed_name(run):
    r = run("x_janusgraph_admin.sh", ["--drop-graph", "social"], responses=base_responses(), rules=[OK_RULE], stdin="nope\n")
    assert r.returncode != 0 and "Not confirmed" in r.stderr and r.writes == []
    r = run("x_janusgraph_admin.sh", ["--drop-graph", "social"], responses=base_responses(), rules=[OK_RULE], stdin="social\n")
    assert r.returncode == 0, r.stderr
    assert len(r.stdins) == 2                      # drop on one pod, evict on the other
    assert "Drop one graph" in json.loads(r.stdins[0])["gremlin"] or "drop" in json.loads(r.stdins[0])["gremlin"]
    assert "evict" in json.loads(r.stdins[1])["gremlin"]


def test_admin_drop_lucene_removes_index_directory(run):
    r = run("x_janusgraph_admin.sh", ["--drop-graph", "social", "--yes"], env={"JANUSGRAPH_INDEX_BACKEND": "lucene"},
            responses=base_responses(), rules=[OK_RULE])
    assert r.returncode == 0, r.stderr
    assert any(" rm -rf /var/lib/janusgraph/index/social" in c for c in r.calls)


def test_admin_drop_restart(run):
    r = run("x_janusgraph_admin.sh", ["--drop-graph", "social", "--yes", "--restart"], responses=base_responses(), rules=[OK_RULE])
    assert r.returncode == 0 and "oc rollout restart deployment/janusgraph -n janusgraph" in r.calls


def test_admin_close_stale(run):
    r = run("x_janusgraph_admin.sh", ["--close-stale"], responses=base_responses(), rules=[STALE_RULE])
    assert r.returncode == 0, r.stderr
    assert "old8" in r.stdout
    assert json.loads(r.stdins[0])["bindings"] == {"live": ["janusgraph-7d9f-aaaaa", "janusgraph-7d9f-bbbbb"]}


def test_admin_scale_refused_for_lucene_and_applied_otherwise(run):
    r = run("x_janusgraph_admin.sh", ["--scale", "2"], env={"JANUSGRAPH_INDEX_BACKEND": "lucene"}, responses=base_responses())
    assert r.returncode != 0 and "ReadWriteOnce" in r.stderr and not any(" scale " in c for c in r.calls)
    r = run("x_janusgraph_admin.sh", ["--scale", "2"], responses=base_responses(), rules=[STALE_RULE])
    assert r.returncode == 0, r.stderr
    assert "oc scale deployment/janusgraph -n janusgraph --replicas=2" in r.calls
    assert "Rollout done: 2/2 ready (100%)" in r.stdout
    r = run("x_janusgraph_admin.sh", ["--scale", "3", "--dry-run"], responses=base_responses())
    assert r.returncode == 0 and r.writes == []


def _status(statuses):
    return gv([gmap({"status": gmap(statuses)})])


def test_admin_reindex_follows_the_live_proven_order(run):
    rules = [STALE_RULE,
             {"stdin": r'"action": ?"status"', "stdout": _status({"name": "INSTALLED"})},
             {"stdin": r'"action": ?"register"', "stdout": gv([gmap({"registered": True, "status": gmap({"name": "REGISTERED"})})])},
             {"stdin": r'"action": ?"reindex"', "stdout": _status({"name": "ENABLED"})}]
    r = run("x_janusgraph_admin.sh", ["--reindex", "social", "byName"], responses=base_responses(), rules=rules)
    assert r.returncode == 0, r.stderr
    bodies = [json.loads(s) for s in r.stdins]
    assert "live" in bodies[0]["bindings"]                                           # close stale first
    assert [b["bindings"].get("action") for b in bodies[1:]] == ["status", "register", "reindex"]
    assert all(b["bindings"].get("graphName") == "social" and b["bindings"].get("indexName") == "byName" for b in bodies[1:])
    assert "ENABLED" in r.stdout


def test_admin_reindex_stops_when_not_registered(run):
    rules = [STALE_RULE,
             {"stdin": r'"action": ?"status"', "stdout": _status({"name": "INSTALLED"})},
             {"stdin": r'"action": ?"register"', "stdout": gv([gmap({"registered": False, "status": gmap({"name": "INSTALLED"})})])}]
    r = run("x_janusgraph_admin.sh", ["--reindex", "social", "byName"], responses=base_responses(), rules=rules)
    assert r.returncode != 0 and "did not reach REGISTERED" in r.stderr
    assert not any('"reindex"' in s for s in r.stdins)


def test_admin_rotate_cql_order_and_no_password_in_argv(run):
    cfg = {"configmgmt.properties": "storage.password=oldpw\nstorage.username=u\n",
           "credentials.properties": "storage.password=oldpw\n", "janusgraph-server.yaml": "port: 8182\n"}
    secret = json.dumps({"data": {k: b64(v) for k, v in cfg.items()}})
    want = hashlib.sha256(f"storage.password={NEWPW}\n".encode()).hexdigest()
    rules = [{"argv": "sha256sum", "stdout": f"{want}  -\n"},
             LOCALDC_RULE, STALE_RULE,
             {"stdin": r"storage\.password from the mounted|Replace|copy storage\.password", "stdout": gv([3])},
             {"stdin": r"ALTER ROLE", "stdout": ""}]
    responses = base_responses({"match": r"^get secret janusgraph-config -n janusgraph -o json", "stdout": secret})
    r = run("x_janusgraph_admin.sh", ["--rotate-password", "cql"], responses=responses, rules=rules)
    assert r.returncode == 0, r.stderr
    calls = "\n".join(r.calls)
    assert NEWPW not in calls and "oldpw" not in calls                                # passwords only on stdin
    alter = next(i for i, s in enumerate(r.stdins) if "ALTER ROLE" in s)
    stored = next(i for i, s in enumerate(r.stdins) if "gremlin" in s and "storage.password" in s)
    assert NEWPW in r.stdins[alter] and alter < stored                                # ALTER ROLE before stored configs
    secrets = [i for i, c in enumerate(r.calls) if c.startswith("oc create secret generic janusgraph-c")]
    restart = r.calls.index("oc rollout restart deployment/janusgraph -n janusgraph")
    assert secrets and secrets[0] < restart
    assert [i for i, c in enumerate(r.calls) if " sha256sum" in c or "sha256sum" in c][0] < restart
    assert "rotated" in r.stdout and "[5/5]" in r.stdout


def test_admin_rotate_dry_run_and_bad_target(run):
    r = run("x_janusgraph_admin.sh", ["--rotate-password", "cql", "--dry-run"], responses=base_responses(), rules=[LOCALDC_RULE])
    assert r.returncode == 0 and "[dry-run]" in r.stdout and [c for c in r.writes if not c.startswith("oc exec")] == []
    r = run("x_janusgraph_admin.sh", ["--rotate-password", "token"], responses=base_responses())
    assert r.returncode != 0 and "cql or gremlin" in r.stderr


# --- status -----------------------------------------------------------------------------------------------------

def test_status_is_read_only_and_flags_stale_instances(run):
    open_inst = gv([gmap({"social": gmap({"open": ["a(current)", "old"], "stale": ["old"]}),
                          "ConfigurationManagementGraph": gmap({"open": ["a(current)"], "stale": []})})])
    rules = [{"stdin": r"Read-only: open JanusGraph instances", "stdout": open_inst}, GRAPHS_RULE, LOCALDC_RULE,
             {"stdin": r"SELECT keyspace_name, replication", "stdout": fix("cqlsh_replication.txt")}]
    r = run("x_janusgraph_status.sh", ["--once"], responses=base_responses(), rules=rules)
    assert r.returncode == 0, r.stderr
    assert "janusgraph-7d9f-aaaaa" in r.stdout and "social  (binding: social_traversal)" in r.stdout
    assert "social: 2 open, 1 stale" in r.stdout and "--close-stale" in r.stdout
    assert "Replication drift" in r.stderr and "social" in r.stderr                    # SimpleStrategy in the fixture
    assert all(c.startswith("oc exec") for c in r.writes)                             # only the read-only execs
    assert not any(" scale " in c or " delete " in c or " apply " in c or " patch " in c for c in r.calls)


# --- attach / detach --------------------------------------------------------------------------------------------

def test_attach_dry_run_and_validation(run):
    r = run("x_janusgraph_attach_index_backend.sh", ["--type", "opensearch", "--url", "https://os.example:9200", "--major-version", "2",
                                                       "--user-secret", "os-creds", "--dry-run"], responses=base_responses())
    assert r.returncode == 0 and "os.example:9200" in r.stdout and r.writes == []
    for args, msg in ((["--url", "ftp://x"], "--url must look like"), (["--url", "https://x", "--type", "solr"], "--type must be"),
                      (["--url", "https://x", "--major-version", "x"], "--major-version"),
                      (["--url", "https://x", "--ca-file", "/nope/ca.pem"], "not readable")):
        r = run("x_janusgraph_attach_index_backend.sh", args, responses=base_responses())
        assert r.returncode != 0 and msg in r.stderr and r.writes == [], (args, r.stderr)


def test_attach_sequence_secret_mount_check_update_restart(run):
    creds = [{"match": r"^get secret os-creds -n janusgraph -o jsonpath=\{\.data\.username\}", "stdout": b64("osuser")},
             {"match": r"^get secret os-creds -n janusgraph -o jsonpath=\{\.data\.password\}", "stdout": b64("ospass-xyz")},
             {"match": r"^get deployment janusgraph -n janusgraph -o json$", "stdout": json.dumps({"spec": {"template": {"spec": {"volumes": []}}}})}]
    rules = [{"argv": r"curl", "stdin": "", "stdout": "200"},
             {"stdin": r"Attach or detach", "stdout": gv([3])}, STALE_RULE]
    r = run("x_janusgraph_attach_index_backend.sh", ["--url", "http://os.example:9200", "--user-secret", "os-creds", "--major-version", "2"],
            responses=base_responses(*creds), rules=rules)
    assert r.returncode == 0, r.stderr
    idx = lambda pat: next(i for i, c in enumerate(r.calls) if pat in c)
    assert idx("create secret generic janusgraph-index") < idx("oc patch deployment janusgraph") < idx("rollout restart")
    patch = next(c for c in r.calls if c.startswith("oc patch deployment"))
    assert "/etc/opt/jg-index" in patch and "ospass-xyz" not in "\n".join(r.calls)      # no password in argv
    body = json.loads(next(s for s in r.stdins if '"attach"' in s))
    assert body["bindings"]["action"] == "attach" and body["bindings"]["withAuth"] is True
    assert body["bindings"]["settings"]["index.search.hostname"] == "os.example"
    assert body["bindings"]["settings"]["index.search.elasticsearch.major-version"] == 2
    assert "ospass-xyz" not in "\n".join(r.stdins)                                     # credentials never in a Gremlin body


def test_attach_stops_when_the_backend_does_not_answer(run):
    creds = [{"match": r"^get deployment janusgraph -n janusgraph -o json$", "stdout": json.dumps({"spec": {"template": {"spec": {"volumes": [{"name": "index-credentials"}]}}}})}]
    r = run("x_janusgraph_attach_index_backend.sh", ["--url", "http://os.example:9200"], responses=base_responses(*creds),
            rules=[{"argv": "curl", "stdout": "503"}])
    assert r.returncode != 0 and "answered HTTP 503" in r.stderr
    assert not any(b for b in r.stdins if '"attach"' in b)


def test_detach(run):
    rules = [{"stdin": r"Attach or detach", "stdout": gv([4])}, STALE_RULE]
    r = run("x_janusgraph_attach_index_backend.sh", ["--detach"], responses=base_responses(), rules=rules)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdins[0])["bindings"]["action"] == "detach"
    assert "oc rollout restart deployment/janusgraph -n janusgraph" in r.calls
    r = run("x_janusgraph_attach_index_backend.sh", ["--detach", "--dry-run"], responses=base_responses())
    assert r.returncode == 0 and r.writes == []


# --- console / uninstall ----------------------------------------------------------------------------------------

def test_console_port_forward_and_pod(run):
    r = run("x_gremlin_console.sh", ["--port-forward"], responses=base_responses())
    assert r.returncode == 0 and "oc port-forward -n janusgraph svc/janusgraph 8182:8182" in r.stdout and r.writes == []
    img = {"match": r"^get deployment janusgraph -n janusgraph -o jsonpath=\{\.spec\.template", "stdout": "docker.io/janusgraph/janusgraph@sha256:abc"}
    r = run("x_gremlin_console.sh", [], responses=[img, *base_responses()])
    assert r.returncode == 0, r.stderr
    call = next(c for c in r.calls if c.startswith("oc run "))
    assert "--annotations=openshift.io/required-scc=restricted-v2" in call and "janusgraph-gremlin" in call and "--rm" in call


def test_uninstall_removes_labelled_objects_only(run):
    r = run("x_uninstall_janusgraph.sh", [], responses=base_responses())
    assert r.returncode == 0, r.stderr
    dels = [c for c in r.calls if c.startswith("oc delete")]
    assert any("-l app.kubernetes.io/managed-by=janusgraph-scripts,app.kubernetes.io/instance=janusgraph" in c for c in dels)
    assert not any("cassandradatacenter" in c or "missioncontrolcluster" in c or "namespace" in c for c in dels)
    assert "kept" in r.stdout and not any("DROP" in s for s in r.stdins)


def test_uninstall_dry_run(run):
    r = run("x_uninstall_janusgraph.sh", ["--dry-run", "--purge-data"], responses=base_responses(),
            rules=[{"stdin": r"LIST ALL PERMISSIONS", "stdout": " r | u | <keyspace social> | CREATE\n r | u | <keyspace janusgraph_configmgmt> | ALTER\n r | u | <all keyspaces> | CREATE\n"}])
    assert r.returncode == 0 and "social" in r.stdout and "janusgraph_configmgmt" in r.stdout
    assert [c for c in r.writes if not c.startswith("oc exec")] == []


def test_uninstall_purge_needs_typed_name_then_drops_keyspaces_and_role(run):
    perms = " r | u | <keyspace social> | CREATE\n r | u | <keyspace system_auth> | SELECT\n r | u | <keyspace janusgraph_configmgmt> | ALTER\n"
    rules = [{"stdin": r"LIST ALL PERMISSIONS", "stdout": perms}]
    r = run("x_uninstall_janusgraph.sh", ["--purge-data"], responses=base_responses(), rules=rules, stdin="wrong\n")
    assert r.returncode != 0 and "Not confirmed" in r.stderr and not any(c.startswith("oc delete") for c in r.calls)
    r = run("x_uninstall_janusgraph.sh", ["--purge-data"], responses=base_responses(), rules=rules, stdin="janusgraph\n")
    assert r.returncode == 0, r.stderr
    cql = "\n".join(r.stdins)
    assert 'DROP KEYSPACE IF EXISTS "social"' in cql and 'DROP KEYSPACE IF EXISTS "janusgraph_configmgmt"' in cql
    assert "system_auth" not in cql.replace("LIST ALL PERMISSIONS", "") and 'DROP ROLE IF EXISTS "janusgraph"' in cql


def test_uninstall_delete_namespace_only_when_labelled(run):
    ns = {"match": r"^get namespace janusgraph -o jsonpath", "stdout": ""}
    r = run("x_uninstall_janusgraph.sh", ["--delete-namespace"], responses=[ns, *base_responses()])
    assert r.returncode == 0 and "left in place" in r.stderr and not any(c.startswith("oc delete namespace") for c in r.calls)
    ns["stdout"] = "janusgraph-scripts"
    r = run("x_uninstall_janusgraph.sh", ["--delete-namespace"], responses=[ns, *base_responses()])
    assert any(c.startswith("oc delete namespace janusgraph") for c in r.calls)


def test_admin_rotate_gremlin(run):
    secret = json.dumps({"data": {"username": b64("admin"), "password": b64("old"), "hmacSecret": b64("hmac")}})
    rules = [{"argv": r"sh -c cat /etc/opt/jg-gremlin/password$", "stdout": NEWPW},
             {"argv": r"/tmp/rot\.groovy", "stdout": ""}]
    r = run("x_janusgraph_admin.sh", ["--rotate-password", "gremlin"],
            responses=base_responses({"match": r"^get secret janusgraph-gremlin -n janusgraph -o json", "stdout": secret}), rules=rules)
    assert r.returncode == 0, r.stderr
    assert NEWPW not in "\n".join(r.calls) and "rotated" in r.stdout
    assert any(c.startswith("oc create secret generic janusgraph-gremlin") for c in r.calls)
    # the credentials-graph update runs in a console JVM in the pod (no server login), the script comes in on stdin
    assert "CredentialTraversalSource" in r.stdins[-1]
    assert any("gremlin.sh -e /tmp/rot.groovy" in c for c in r.calls)
