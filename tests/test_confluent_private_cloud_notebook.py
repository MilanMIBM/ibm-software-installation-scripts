"""Confluent Private Cloud (CPC) in confluent_platform_vars_generation.py (contract §3, §7).

The notebook runs headless (marimo App.run with widget stand-ins, like the identity harness's
render_notebook.py) in a subprocess per case, so module caches never leak between cases.
Plan: .claude/plans/confluent-private-cloud-promotion/README.md
"""

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
NOTEBOOK = REPO / "confluent_platform_vars_generation.py"
TEMPLATE = REPO / "src/helpers/config_file_jinja2_templates/confluent_variable_template.sh.j2"
BEGIN = "# >>> confluent private cloud (added by promote_instance_to_confluent_private_cloud) >>>"
END = "# <<< confluent private cloud (added by promote_instance_to_confluent_private_cloud) <<<"

# Contract §3 table, in order (the gateway image comes from the version catalog)
CONTRACT_DEFAULTS = [
    ("CONFLUENT_PRIVATE_CLOUD_ENABLED", "true"),
    ("CONFLUENT_CPC_CHAIN", "true"),
    ("CONFLUENT_CPC_LICENSE_KEY", ""),
    ("CONFLUENT_CPC_INTELLIGENT_REPLICATION", "true"),
    ("CONFLUENT_CPC_IR_PUSH_MAX_THREADS", "4"),
    ("CONFLUENT_CPC_IR_PUSH_THREADS_PER_REMOTE_BROKER", "1"),
    ("CONFLUENT_CPC_IR_PUSH_MAX_MEMORY_BUFFER_BYTES", "209715200"),
    ("CONFLUENT_CPC_MULTI_TENANCY", "false"),
    ("CONFLUENT_CPC_MT_CREATE_TENANT_NAME_SERVICES", "false"),
    ("CONFLUENT_CPC_TENANTS", ""),
    ("CONFLUENT_CPC_GATEWAY_ENABLED", "false"),
    ("CONFLUENT_CPC_GATEWAY_IMAGE", None),
    ("CONFLUENT_CPC_GATEWAY_NAME", "confluent-gateway"),
    ("CONFLUENT_CPC_GATEWAY_REPLICAS", "3"),
    ("CONFLUENT_CPC_GATEWAY_CPU_REQUEST", "2"),
    ("CONFLUENT_CPC_GATEWAY_CPU_LIMIT", "4"),
    ("CONFLUENT_CPC_GATEWAY_MEM_REQUEST", "4Gi"),
    ("CONFLUENT_CPC_GATEWAY_MEM_LIMIT", "8Gi"),
    ("CONFLUENT_CPC_GATEWAY_PORT", "19092"),
    ("CONFLUENT_CPC_GATEWAY_ADMIN_PORT", "9190"),
    ("CONFLUENT_CPC_GATEWAY_EXPOSE", "internal"),
    ("CONFLUENT_CPC_GATEWAY_LICENSE_SECRET", "confluent-gateway-licenses"),
    ("CONFLUENT_CPC_GATEWAY_INIT_IMAGE", ""),
]

RUNNER = r"""
import json, os, sys
from types import SimpleNamespace
sys.dont_write_bytecode = True
sys.path.insert(0, os.getcwd())
import src.helpers.vars_handling_helpers as _vh
_vh.generate_cluster_id = lambda *a, **k: "IdentityHarnessCID0001"
import confluent_platform_vars_generation as nb

class Widget(SimpleNamespace):
    def style(self, *args, **kwargs):
        return self

overrides = {"run_button": Widget(value=True)}
for arg in sys.argv[1:]:
    key, _, value = arg.partition("=")
    overrides[key] = Widget(value={"true": True, "false": False}.get(value, value))
_, defs = nb.app.run(defs=overrides)
warnings = defs.get("security_warnings")
json.dump({"rendered": defs["rendered_variables_file_confluent"],
           "warnings": getattr(warnings, "text", "") if warnings is not None else ""}, sys.stdout)
"""


def run_notebook(*args):
    proc = subprocess.run(
        [sys.executable, "-c", RUNNER, *args],
        cwd=REPO,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, proc.stderr[-4000:]
    # the notebook prints debug lines before the JSON; the JSON is the last line
    return json.loads(proc.stdout.splitlines()[-1])


def exports(text):
    """[(name, value)] of the export lines between the CPC markers."""
    block = text[text.index(BEGIN) : text.index(END)]
    out = []
    for line in block.splitlines():
        if line.startswith("export "):
            name, _, value = line[len("export ") :].partition("=")
            assert value.startswith('"') and value.endswith('"'), line
            out.append((name, value[1:-1]))
    return out


@pytest.fixture(scope="module")
def off():
    return run_notebook()


@pytest.fixture(scope="module")
def on():
    return run_notebook("include_cpc_checkbox=true")


def test_notebook_parses():
    ast.parse(NOTEBOOK.read_text())


def test_options_match_contract():
    sys.path.insert(0, str(REPO))
    from src.helpers import confluent_id_options_templates as t
    from src.helpers.version_catalog import catalog_value

    defaults = [(r["key"], r["value"]) for r in t.default_confluent_private_cloud]
    expected = [
        (k, catalog_value("confluent/cpc/gateway_image") if v is None else v)
        for k, v in CONTRACT_DEFAULTS
    ]
    assert defaults == expected
    assert t.confluent_cpc_var_order == [k for k, _ in CONTRACT_DEFAULTS]
    assert t.confluent_cpc_gateway_expose_options == ["internal", "loadbalancer", "nodeport"]
    assert (t.confluent_cpc_block_begin, t.confluent_cpc_block_end) == (BEGIN, END)
    assert BEGIN in TEMPLATE.read_text() and END in TEMPLATE.read_text()


def test_off_has_no_cpc_block(off):
    assert BEGIN not in off["rendered"] and END not in off["rendered"]
    assert "CONFLUENT_CPC_" not in off["rendered"]
    assert "CONFLUENT_PRIVATE_CLOUD" not in off["rendered"]


def test_on_renders_every_var_once_with_defaults(on):
    text = on["rendered"]
    assert text.count(BEGIN) == 1 and text.count(END) == 1
    assert text.index(BEGIN) < text.index(END)
    assert text.endswith(END + "\n")
    found = exports(text)
    assert [k for k, _ in found] == [k for k, _ in CONTRACT_DEFAULTS]
    for (key, value), (_, expected) in zip(found, CONTRACT_DEFAULTS):
        if expected is not None:
            assert value == expected, key
        assert text.count(f"export {key}=") == 1, key
    # plain lines, no ${NAME:-...} form (matches the CPC generator)
    assert 'export CONFLUENT_PRIVATE_CLOUD_ENABLED="true"' in text
    assert 'export CONFLUENT_CPC_GATEWAY_ENABLED="false"' in text


def test_on_only_appends_the_block(off, on):
    # everything before the block is the checkbox-off render, unchanged
    assert on["rendered"].startswith(off["rendered"])
    assert on["rendered"][len(off["rendered"]) :].startswith(BEGIN)


def test_widget_values_flow_into_block():
    result = run_notebook(
        "include_cpc_checkbox=true",
        "cpc_chain_checkbox=false",
        "cpc_license_key_input=CPC-KEY-123",
        "cpc_ir_checkbox=false",
        "cpc_mt_checkbox=true",
        "cpc_mt_tenant_services_checkbox=true",
        "cpc_tenants_input=team-a:1048576:2097152:500:alice",
        "cpc_gateway_checkbox=true",
        "cpc_gateway_expose_select=loadbalancer",
    )
    values = dict(exports(result["rendered"]))
    assert values["CONFLUENT_CPC_CHAIN"] == "false"
    assert values["CONFLUENT_CPC_LICENSE_KEY"] == "CPC-KEY-123"
    assert values["CONFLUENT_CPC_INTELLIGENT_REPLICATION"] == "false"
    assert values["CONFLUENT_CPC_MULTI_TENANCY"] == "true"  # operator mode is the default
    assert values["CONFLUENT_CPC_MT_CREATE_TENANT_NAME_SERVICES"] == "true"
    assert values["CONFLUENT_CPC_TENANTS"] == "team-a:1048576:2097152:500:alice"
    assert values["CONFLUENT_CPC_GATEWAY_ENABLED"] == "true"
    assert values["CONFLUENT_CPC_GATEWAY_EXPOSE"] == "loadbalancer"
    # the license key never reaches the warnings
    assert "CPC-KEY-123" not in result["warnings"]


def test_multi_tenancy_ignored_in_scripts_mode():
    result = run_notebook(
        "include_cpc_checkbox=true",
        "deploy_mode_select=scripts",
        "cpc_mt_checkbox=true",
        "cpc_tenants_input=team-a:::",
    )
    values = dict(exports(result["rendered"]))
    assert values["CONFLUENT_CPC_MULTI_TENANCY"] == "false"
    assert values["CONFLUENT_CPC_TENANTS"] == ""
    assert "ignored in scripts mode" in result["warnings"]


@pytest.mark.skipif(
    not (REPO / "src/helpers/confluent_cpc.py").exists(), reason="confluent_cpc.py not built yet"
)
def test_cpc_check_findings_reach_the_warnings():
    # defaults: SASL_PLAINTEXT, no license keys -> MT prerequisite error, trial warnings
    result = run_notebook(
        "include_cpc_checkbox=true", "cpc_mt_checkbox=true", "cpc_gateway_checkbox=true"
    )
    assert "Error: Multi-Tenancy" in result["warnings"]
    assert "SASL_SSL" in result["warnings"]
    assert "4 routes" in result["warnings"]
    # the same values without the CPC checkbox: no CPC findings at all
    off = run_notebook("cpc_mt_checkbox=true", "cpc_gateway_checkbox=true")
    assert "Multi-Tenancy" not in off["warnings"] and "4 routes" not in off["warnings"]


@pytest.mark.skipif(not (REPO / ".venv/bin/marimo").exists(), reason="no marimo in .venv")
def test_marimo_check():
    marimo = REPO / ".venv/bin/marimo"
    help_out = subprocess.run([marimo, "--help"], capture_output=True, text=True).stdout
    if " check " not in help_out and "\n  check" not in help_out:
        pytest.skip("marimo has no check subcommand")
    proc = subprocess.run(
        [marimo, "check", str(NOTEBOOK)], cwd=REPO, capture_output=True, text=True, timeout=120
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
