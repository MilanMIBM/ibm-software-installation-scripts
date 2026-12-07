"""0.0_generate_janusgraph_config.sh, the janusgraph env target and catalog entry (implementation contract §2, §5, §7).

The generator runs from a temp copy of the pieces it needs (env_bootstrap.sh, src/helpers, scripts/install_janusgraph),
so the default output lands in the temp tree's configs/, never in the real one. No cluster, no network.
"""

import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
GEN = "scripts/install_janusgraph/0_initial_setup/0.0_generate_janusgraph_config.sh"
FAKE_PW = "pa'ss\"$word!1"   # every quoting hazard a shell literal can meet
FAKE_TOKEN = "sha256~faketoken"


@pytest.fixture(scope="module")
def tree(tmp_path_factory):
    root = tmp_path_factory.mktemp("jg-repo")
    shutil.copy2(REPO / "env_bootstrap.sh", root / "env_bootstrap.sh")
    shutil.copytree(REPO / "src/helpers", root / "src/helpers", ignore=shutil.ignore_patterns("__pycache__"))
    shutil.copytree(REPO / "scripts/install_janusgraph", root / "scripts/install_janusgraph")
    (root / ".venv").symlink_to(REPO / ".venv")
    return root


@pytest.fixture
def gen(tree, tmp_path):
    configs = tree / "configs"

    def _run(*args):
        shutil.rmtree(configs, ignore_errors=True)
        env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
               "MCM_STATE_FILE": os.environ.get("MCM_STATE_FILE", str(tmp_path / "mcm.sh"))}
        r = subprocess.run(["zsh", str(tree / GEN), *args], cwd=tree, env=env, capture_output=True, text=True,
                           timeout=120, check=False)
        r.out_file = configs / "janusgraph_config/janusgraph_vars.sh"
        return r

    _run.tree = tree
    _run.configs = configs
    return _run


def read_vars(path, names, target="janusgraph"):
    reads = "; ".join(f'print -r -- "X${{{n}-UNSET}}"' for n in names)
    r = subprocess.run(["zsh", "-c", f"ENV_TARGET={target}; source {path}; {reads}"], capture_output=True, text=True,
                       check=True, env={"PATH": "/usr/bin:/bin"})
    return dict(zip(names, (line[1:] for line in r.stdout.splitlines())))


def write_cpd(gen, tmp_path):
    f = tmp_path / "cpd_vars.sh"
    quoted_pw = "'" + FAKE_PW.replace("'", "'\\''") + "'"
    f.write_text(
        "export OCP_URL=https://api.fake:6443\nexport OCP_USERNAME=kubeadmin\n"
        f"export OCP_PASSWORD={quoted_pw}\n"
        "export STG_CLASS_BLOCK=fake-rbd\nexport PROJECT_CPD_INST_OPERANDS=my-operands\n"
        "export SERVICE_INSTANCE_VAULT_STORE=true\n")
    return f


def write_mc(tmp_path):
    f = tmp_path / "datastax_mc_vars.sh"
    f.write_text(
        '[[ "${ENV_TARGET:-}" == datastax_mc || "${ENV_TARGET:-}" == *datastax_mc_vars.sh ]] || return 0\n'
        "export OCP_URL=https://api.mc:6443\nexport OCP_TOKEN=" + FAKE_TOKEN + "\n"
        "export MC_STORAGE_CLASS=mc-rbd\nexport MC_BASE_PROJECT=myproj\n")
    return f


def test_empty_writes_0600_file_with_guard_and_defaults(gen):
    r = gen("--empty")
    assert r.returncode == 0, r.stderr
    assert stat.S_IMODE(r.out_file.stat().st_mode) == 0o600
    text = r.out_file.read_text()
    assert '[[ "${ENV_TARGET:-}" == janusgraph || "${ENV_TARGET:-}" == *janusgraph_vars.sh ]] || return 0' in text
    got = read_vars(r.out_file, ["JANUSGRAPH_BACKEND", "JANUSGRAPH_HCD_NAMESPACE", "JANUSGRAPH_NAME",
                                 "JANUSGRAPH_NAMESPACE", "JANUSGRAPH_GRAPHS", "JANUSGRAPH_KEYSPACE_PREFIX",
                                 "JANUSGRAPH_CQL_USER", "JANUSGRAPH_VERSION", "JANUSGRAPH_INDEX_BACKEND",
                                 "JANUSGRAPH_CQL_ROUTE", "JANUSGRAPH_ENDPOINT_MODE", "JANUSGRAPH_INIT_WAIT_MS",
                                 "JANUSGRAPH_EVALUATION_TIMEOUT_MS", "JANUSGRAPH_ROUTE_TIMEOUT", "JANUSGRAPH_RF",
                                 "STORE_CREDENTIALS_IN_VAULT"])
    assert got == {"JANUSGRAPH_BACKEND": "wxd", "JANUSGRAPH_HCD_NAMESPACE": "cpd-operands",
                   "JANUSGRAPH_NAME": "janusgraph", "JANUSGRAPH_NAMESPACE": "janusgraph", "JANUSGRAPH_GRAPHS": "graph",
                   "JANUSGRAPH_KEYSPACE_PREFIX": "janusgraph", "JANUSGRAPH_CQL_USER": "janusgraph",
                   "JANUSGRAPH_VERSION": "1.2.0", "JANUSGRAPH_INDEX_BACKEND": "none", "JANUSGRAPH_CQL_ROUTE": "service",
                   "JANUSGRAPH_ENDPOINT_MODE": "local", "JANUSGRAPH_INIT_WAIT_MS": "2000",
                   "JANUSGRAPH_EVALUATION_TIMEOUT_MS": "120000", "JANUSGRAPH_ROUTE_TIMEOUT": "2m",
                   "JANUSGRAPH_RF": "3", "STORE_CREDENTIALS_IN_VAULT": "false"}


def test_guard_skips_everything_for_other_targets(gen):
    r = gen("--empty")
    got = read_vars(r.out_file, ["JANUSGRAPH_BACKEND", "OCP_URL"], target="cpd")
    assert got == {"JANUSGRAPH_BACKEND": "UNSET", "OCP_URL": "UNSET"}


def test_from_cpd_takes_login_storage_operands_and_vault(gen, tmp_path):
    cpd = write_cpd(gen, tmp_path)
    r = gen("--from-cpd", str(cpd), "--name", "jg-a", "--graphs", "social,fraud", "--dc", "dc606",
            "--index-backend", "lucene")
    assert r.returncode == 0, r.stderr
    assert "pa'ss" not in r.stdout + r.stderr and "$word" not in r.stdout + r.stderr
    got = read_vars(r.out_file, ["OCP_URL", "OCP_PASSWORD", "OC_LOGIN", "JANUSGRAPH_BACKEND",
                                 "JANUSGRAPH_HCD_NAMESPACE", "JANUSGRAPH_INDEX_STORAGE_CLASS", "JANUSGRAPH_NAMESPACE",
                                 "JANUSGRAPH_KEYSPACE_PREFIX", "JANUSGRAPH_GRAPHS", "JANUSGRAPH_CQL_GATEWAY_NAME",
                                 "JANUSGRAPH_INDEX_BACKEND", "STORE_CREDENTIALS_IN_VAULT", "JANUSGRAPH_MC_PROJECT"])
    assert got["OCP_URL"] == "https://api.fake:6443"
    assert got["OCP_PASSWORD"] == FAKE_PW
    assert got["OC_LOGIN"] == 'oc login --server=https://api.fake:6443 --username="${OCP_USERNAME}" --password="${OCP_PASSWORD}"'
    assert got["JANUSGRAPH_BACKEND"] == "wxd"
    assert got["JANUSGRAPH_HCD_NAMESPACE"] == "my-operands"
    assert got["JANUSGRAPH_INDEX_STORAGE_CLASS"] == "fake-rbd"
    assert got["JANUSGRAPH_NAMESPACE"] == "jg-a"
    assert got["JANUSGRAPH_KEYSPACE_PREFIX"] == "jg_a"
    assert got["JANUSGRAPH_GRAPHS"] == "social,fraud"
    assert got["JANUSGRAPH_CQL_GATEWAY_NAME"] == "dc606-cql"
    assert got["JANUSGRAPH_INDEX_BACKEND"] == "lucene"
    assert got["STORE_CREDENTIALS_IN_VAULT"] == "true"
    assert got["JANUSGRAPH_MC_PROJECT"] == ""


def test_from_mc_takes_token_storage_and_base_project(gen, tmp_path):
    mc = write_mc(tmp_path)
    r = gen("--from-mc", str(mc), "--cql-route", "gateway")
    assert r.returncode == 0, r.stderr
    assert FAKE_TOKEN not in r.stdout + r.stderr
    got = read_vars(r.out_file, ["OCP_URL", "OCP_TOKEN", "OC_LOGIN", "JANUSGRAPH_BACKEND", "JANUSGRAPH_MC_PROJECT",
                                 "JANUSGRAPH_HCD_NAMESPACE", "JANUSGRAPH_INDEX_STORAGE_CLASS", "JANUSGRAPH_CQL_ROUTE"])
    assert got == {"OCP_URL": "https://api.mc:6443", "OCP_TOKEN": FAKE_TOKEN,
                   "OC_LOGIN": 'oc login --server=https://api.mc:6443 --token="${OCP_TOKEN}"',
                   "JANUSGRAPH_BACKEND": "mc", "JANUSGRAPH_MC_PROJECT": "myproj", "JANUSGRAPH_HCD_NAMESPACE": "",
                   "JANUSGRAPH_INDEX_STORAGE_CLASS": "mc-rbd", "JANUSGRAPH_CQL_ROUTE": "gateway"}


def test_from_mc_project_flag_wins(gen, tmp_path):
    r = gen("--from-mc", str(write_mc(tmp_path)), "--project", "other")
    assert r.returncode == 0, r.stderr
    assert read_vars(r.out_file, ["JANUSGRAPH_MC_PROJECT"]) == {"JANUSGRAPH_MC_PROJECT": "other"}


def test_missing_source_file_fails(gen, tmp_path):
    r = gen("--from-cpd", str(tmp_path / "nope.sh"))
    assert r.returncode != 0 and "not found" in r.stderr
    assert not r.out_file.exists()


@pytest.mark.parametrize("args, message", [
    (("--name", "Bad"), "--name"),
    (("--name", "a-"), "must not end"),
    (("--name", "x" * 32), "--name"),
    (("--namespace", "openshift-foo"), "system namespace"),
    (("--graphs", "1graph"), "Graph '1graph'"),
    (("--graphs", "a,b-c"), "Graph 'b-c'"),
    (("--graphs", "system_auth"), "collides"),
    (("--graphs", "janusgraph_configmgmt"), "collides"),
    (("--graphs", "g1,g1"), "listed twice"),
    (("--graphs", "x" * 49), "at most 48"),
    (("--backend", "foo"), "--backend"),
    (("--index-backend", "opensearch"), "--index-backend"),
    (("--cql-route", "lb"), "--cql-route"),
    (("--project", "p"), "--project is for --backend mc"),
    (("--backend", "external", "--cql-route", "gateway"), "gateway needs"),
    (("--bogus",), "Unknown option"),
])
def test_bad_values_are_refused_and_nothing_is_written(gen, args, message):
    r = gen("--empty", *args)
    assert r.returncode != 0
    assert message in r.stderr, r.stderr
    assert not r.out_file.exists()


def test_no_mode_is_refused(gen):
    r = gen("--name", "x")
    assert r.returncode != 0 and "Pick --from-cpd" in r.stderr


def test_existing_file_needs_force_and_force_keeps_backup(tree, tmp_path):
    out = tmp_path / "out" / "janusgraph_vars.sh"
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), "TMPDIR": str(tmp_path),
           "MCM_STATE_FILE": os.environ.get("MCM_STATE_FILE", str(tmp_path / "mcm.sh"))}

    def run(*args):
        return subprocess.run(["zsh", str(tree / GEN), "--empty", "--out", str(out), *args], cwd=tree, env=env,
                              capture_output=True, text=True, timeout=120, check=False)

    assert run().returncode == 0
    again = run("--graphs", "second")
    assert again.returncode != 0 and "--force" in again.stderr
    forced = run("--graphs", "second", "--force")
    assert forced.returncode == 0, forced.stderr
    baks = list(out.parent.glob("janusgraph_vars.sh.*.bak"))
    assert len(baks) == 1
    assert stat.S_IMODE(baks[0].stat().st_mode) == 0o600
    assert "JANUSGRAPH_GRAPHS='graph'" in baks[0].read_text()
    assert "JANUSGRAPH_GRAPHS='second'" in out.read_text()


def test_external_backend_has_empty_hcd_namespace(gen):
    r = gen("--empty", "--backend", "external")
    assert r.returncode == 0, r.stderr
    assert read_vars(r.out_file, ["JANUSGRAPH_BACKEND", "JANUSGRAPH_HCD_NAMESPACE"]) == {
        "JANUSGRAPH_BACKEND": "external", "JANUSGRAPH_HCD_NAMESPACE": ""}
    assert "JANUSGRAPH_EXTERNAL_CQL_HOST" in r.stdout


def test_env_bootstrap_maps_the_folder_to_janusgraph():
    body = subprocess.run(["awk", "/^_cp4d_env_target_for\\(\\)/{f=1} f{print} f&&/^}/{exit}", str(REPO / "env_bootstrap.sh")],
                          capture_output=True, text=True, check=True).stdout
    script = (f'_CP4D_REPO_ROOT={REPO}\n{body}\n'
              f'_cp4d_env_target_for "$_CP4D_REPO_ROOT/scripts/install_janusgraph/0_initial_setup/x.sh"\n'
              'print -r -- "$REPLY|$_CP4D_ENV_TARGET_WHY"\n'
              f'_cp4d_env_target_for "$_CP4D_REPO_ROOT/scripts/install_datastax_mc_standalone/x.sh"\nprint -r -- "$REPLY"\n')
    out = subprocess.run(["zsh", "-c", script], capture_output=True, text=True, check=True).stdout.splitlines()
    assert out == ["janusgraph|script folder scripts/install_janusgraph/", "datastax_mc"]


def test_source_env_setup_exports_the_config_dir():
    text = (REPO / "scripts/source_env_setup.sh").read_text()
    assert 'export JANUSGRAPH_CONFIG_DIR="${CONFIGS_ROOT}/janusgraph_config"' in text
    assert "0.0_generate_janusgraph_config.sh" in text


def test_generator_is_single_cluster_only():
    assert "|0.0_generate_janusgraph_config.sh|" in (REPO / "src/helpers/multi_cluster_helpers.sh").read_text()


def test_catalog_entry():
    def get(key):
        return subprocess.run([str(REPO / ".venv/bin/python"), "-I", str(REPO / "src/helpers/version_catalog.py"), "get",
                               key], capture_output=True, text=True, check=True).stdout.strip()
    assert get("janusgraph/default") == "1.2.0"
    assert get("janusgraph/images/1.2.0") == "sha256:de20eecf766f639ed31c5c3d6c18e0f82669b83d9ec91f477935643eb7ea2b65"
    assert get("janusgraph/hcd_min") == "2.0"
    assert get("janusgraph/hcd_compat/2.0") == '["1.2.0"]'
