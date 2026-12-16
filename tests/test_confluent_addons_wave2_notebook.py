"""Add-ons wave 2 in confluent_platform_vars_generation.py (contract §6): Tiered Storage,
Confluent Gateway on plain CP, Flink AI.

The notebook runs headless (marimo App.run with widget stand-ins, like the identity harness's
render_notebook.py) in a subprocess per case, so module caches never leak between cases.
Plan: .claude/plans/confluent-addons-wave2/README.md
"""

import ast
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
NOTEBOOK = REPO / "confluent_platform_vars_generation.py"
TEMPLATE = REPO / "src/helpers/config_file_jinja2_templates/confluent_variable_template.sh.j2"
OPTIONS = REPO / "src/helpers/confluent_id_options_templates.py"
OWN_FILES = [
    "confluent_platform_vars_generation.py",
    "src/helpers/confluent_id_options_templates.py",
    "src/helpers/config_file_jinja2_templates/confluent_variable_template.sh.j2",
]

TIER = "tiered storage (added by install_confluent_tiered_storage_addon)"
GATEWAY = "gateway (added by install_confluent_gateway_addon)"
FLINK_AI = "flink ai (added by flink_ai_addon)"


def begin(name):
    return f"# >>> confluent {name} >>>"


def end(name):
    return f"# <<< confluent {name} <<<"


# Contract §2.1 / §3.1 / §5.1 tables, in order (None = the version catalog)
TIER_DEFAULTS = [
    ("CONFLUENT_TIER_ENABLED", "true"),
    ("CONFLUENT_TIER_CHAIN", "true"),
    ("CONFLUENT_TIER_BUCKET_SOURCE", "obc"),
    ("CONFLUENT_TIER_OBC_NAME", "confluent-tiered-storage"),
    ("CONFLUENT_TIER_OBC_STORAGE_CLASS", "openshift-storage.noobaa.io"),
    ("CONFLUENT_TIER_S3_BUCKET", ""),
    ("CONFLUENT_TIER_S3_ENDPOINT", ""),
    ("CONFLUENT_TIER_S3_REGION", "us-east-1"),
    ("CONFLUENT_TIER_S3_PREFIX", ""),
    ("CONFLUENT_TIER_S3_FORCE_PATH_STYLE", "true"),
    ("CONFLUENT_TIER_S3_SSE_ALGORITHM", "none"),
    ("CONFLUENT_TIER_S3_ACCESS_KEY", ""),
    ("CONFLUENT_TIER_S3_SECRET_KEY", ""),
    ("CONFLUENT_TIER_CREDENTIALS_SECRET", "confluent-tier-s3-credentials"),
    ("CONFLUENT_TIER_ENABLE_DEFAULT", "false"),
    ("CONFLUENT_TIER_HOTSET_MS", "86400000"),
    ("CONFLUENT_TIER_METADATA_RF", ""),
]

GATEWAY_DEFAULTS = [
    ("CONFLUENT_GATEWAY_ENABLED", "true"),
    ("CONFLUENT_GATEWAY_CHAIN", "true"),
    ("CONFLUENT_GATEWAY_IMAGE", None),
    ("CONFLUENT_GATEWAY_LICENSE_KEY", ""),
    ("CONFLUENT_GATEWAY_NAME", "cp-gateway"),
    ("CONFLUENT_GATEWAY_REPLICAS", "3"),
    ("CONFLUENT_GATEWAY_CPU_REQUEST", "2"),
    ("CONFLUENT_GATEWAY_CPU_LIMIT", "4"),
    ("CONFLUENT_GATEWAY_MEM_REQUEST", "4Gi"),
    ("CONFLUENT_GATEWAY_MEM_LIMIT", "8Gi"),
    ("CONFLUENT_GATEWAY_PORT", "19092"),
    ("CONFLUENT_GATEWAY_ADMIN_PORT", "9190"),
    ("CONFLUENT_GATEWAY_EXPOSE", "internal"),
    ("CONFLUENT_GATEWAY_LICENSE_SECRET", "confluent-gateway-cp-licenses"),
    ("CONFLUENT_GATEWAY_INIT_IMAGE", ""),
]

FLINK_AI_DEFAULTS = [
    ("FLINK_AI_ENABLED", "true"),
    ("FLINK_AI_CHAIN", "true"),
    ("FLINK_AI_COMPUTE_POOL", "cp-pool-ai"),
    ("FLINK_AI_MODELS", "ttm"),
    ("FLINK_AI_MODELS_IMAGE", ""),
    ("FLINK_AI_MODEL_REPLICAS", "1"),
    ("FLINK_AI_MODEL_CPU_REQUEST", "1"),
    ("FLINK_AI_MODEL_CPU_LIMIT", "4"),
    ("FLINK_AI_MODEL_MEM_REQUEST", "1Gi"),
    ("FLINK_AI_MODEL_MEM_LIMIT", "3Gi"),
    ("FLINK_AI_MODEL_CACHE_SIZE", "5Gi"),
    ("FLINK_AI_MODEL_CACHE_STORAGE_CLASS", ""),
    ("FLINK_AI_FUNCTIONS", "true"),
    ("FLINK_AI_FUNCTIONS_JAR", ""),
    ("FLINK_AI_FUNCTIONS_JAR_FILE", ""),
    ("FLINK_AI_ARTIFACT_NAME", "ai-functions.jar"),
    ("FLINK_AI_ARTIFACTS_BUCKET_SOURCE", "obc"),
    ("FLINK_AI_ARTIFACTS_OBC_NAME", "cmf-artifacts"),
    ("FLINK_AI_ARTIFACTS_S3_BUCKET", ""),
    ("FLINK_AI_ARTIFACTS_S3_ENDPOINT", ""),
    ("FLINK_AI_ARTIFACTS_S3_ACCESS_KEY", ""),
    ("FLINK_AI_ARTIFACTS_S3_SECRET_KEY", ""),
    ("FLINK_AI_ARTIFACTS_SECRET", ""),
    ("FLINK_AI_COMPILE_WORKERS", "1"),
    ("FLINK_AI_NETWORK_POLICY", "true"),
    ("FLINK_AI_LLM_ENABLED", "false"),
    ("FLINK_AI_LLM_ALLOWED_ENDPOINTS", ""),
    ("FLINK_AI_LLM_MODEL_NAME", ""),
    ("FLINK_AI_LLM_ENDPOINT", ""),
    ("FLINK_AI_LLM_MODEL", ""),
    ("FLINK_AI_LLM_API_KEY", ""),
    ("FLINK_AI_LLM_SYSTEM_PROMPT", ""),
]

ADDONS = {
    "tier": (TIER, "include_tier_checkbox", TIER_DEFAULTS),
    "gateway": (GATEWAY, "include_gateway_cp_checkbox", GATEWAY_DEFAULTS),
    "flink_ai": (FLINK_AI, "include_flink_ai_checkbox", FLINK_AI_DEFAULTS),
}

# name=value (true/false become booleans), name:=<json> (lists for multiselects)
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
    if ":=" in arg:
        key, _, raw = arg.partition(":=")
        overrides[key] = Widget(value=json.loads(raw))
        continue
    key, _, value = arg.partition("=")
    overrides[key] = Widget(value={"true": True, "false": False}.get(value, value))
_, defs = nb.app.run(defs=overrides)
warnings = defs.get("security_warnings")
json.dump({"rendered": defs["rendered_variables_file_confluent"],
           "warnings": getattr(warnings, "text", "") if warnings is not None else ""}, sys.stdout)
"""


def plain(text):
    """The part of a finding before any quote (the warnings callout HTML-escapes quotes)."""
    return text.removeprefix("Error: ").split("'")[0].split('"')[0][:40]


def run_notebook(*args, cwd=REPO):
    proc = subprocess.run(
        [sys.executable, "-c", RUNNER, *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, proc.stderr[-4000:]
    # the notebook prints debug lines before the JSON; the JSON is the last line
    return json.loads(proc.stdout.splitlines()[-1])


def exports(text, name):
    """[(name, value)] of the export lines between an add-on's markers."""
    block = text[text.index(begin(name)) : text.index(end(name))]
    out = []
    for line in block.splitlines():
        if line.startswith("export "):
            key, _, value = line[len("export ") :].partition("=")
            assert value.startswith('"') and value.endswith('"'), line
            out.append((key, value[1:-1]))
    return out


def expected(defaults):
    sys.path.insert(0, str(REPO))
    from src.helpers.version_catalog import catalog_value

    return [
        (k, catalog_value("confluent/gateway/gateway_image") if v is None else v)
        for k, v in defaults
    ]


@pytest.fixture(scope="module")
def off():
    return run_notebook()


@pytest.fixture(scope="module")
def all_on():
    return run_notebook(*(f"{cb}=true" for _, cb, _ in ADDONS.values()))


def test_notebook_parses():
    ast.parse(NOTEBOOK.read_text())


def test_options_match_contract():
    sys.path.insert(0, str(REPO))
    from src.helpers import confluent_id_options_templates as t

    pairs = lambda records: [(r["key"], r["value"]) for r in records]  # noqa: E731
    assert pairs(t.default_confluent_tiered_storage) == expected(TIER_DEFAULTS)
    assert pairs(t.default_confluent_gateway_cp) == expected(GATEWAY_DEFAULTS)
    assert pairs(t.default_flink_ai) == expected(FLINK_AI_DEFAULTS)
    assert t.confluent_tier_var_order == [k for k, _ in TIER_DEFAULTS]
    assert t.confluent_gateway_var_order == [k for k, _ in GATEWAY_DEFAULTS]
    assert t.flink_ai_var_order == [k for k, _ in FLINK_AI_DEFAULTS]
    assert t.confluent_addon_bucket_source_options == ["obc", "existing"]
    assert t.confluent_gateway_expose_options == ["internal", "loadbalancer", "nodeport"]
    assert t.flink_ai_model_options == ["ttm", "flowstate", "patchtst"]
    markers = {
        TIER: (t.confluent_tier_block_begin, t.confluent_tier_block_end),
        GATEWAY: (t.confluent_gateway_block_begin, t.confluent_gateway_block_end),
        FLINK_AI: (t.flink_ai_block_begin, t.flink_ai_block_end),
    }
    template = TEMPLATE.read_text()
    for name, pair in markers.items():
        assert pair == (begin(name), end(name))
        assert begin(name) in template and end(name) in template


def test_off_has_no_addon_blocks(off):
    text = off["rendered"]
    for name, _, defaults in ADDONS.values():
        assert begin(name) not in text and end(name) not in text
    for prefix in ("CONFLUENT_TIER_", "CONFLUENT_GATEWAY_", "FLINK_AI_"):
        assert prefix not in text


def _overlay_head_tree(dest):
    """The working tree (symlinks) with this agent's three files taken from HEAD.

    Directories on the way to those files are real directories in ``dest`` (so nothing is
    ever written through a symlink into the checkout); everything else is a symlink.
    """
    real_dirs = {Path(".")}
    for path in OWN_FILES:
        for parent in Path(path).parents:
            real_dirs.add(parent)
    own = {Path(p) for p in OWN_FILES}
    for rel_dir in sorted(real_dirs, key=lambda d: len(d.parts)):
        (dest / rel_dir).mkdir(parents=True, exist_ok=True)
        for entry in os.listdir(REPO / rel_dir):
            rel = rel_dir / entry
            if rel in real_dirs or rel in own:
                continue
            (dest / rel).symlink_to(REPO / rel)
    for path in OWN_FILES:
        head = subprocess.run(
            ["git", "show", f"HEAD:{path}"], cwd=REPO, capture_output=True, text=True, check=True
        ).stdout
        target = dest / path
        assert not target.is_symlink()
        target.write_text(head)


def _identity_cases():
    return [
        (),
        ("include_cpc_checkbox=true",),
        ("deploy_mode_select=scripts", "include_flink_checkbox=false"),
    ]


@pytest.mark.parametrize("args", _identity_cases(), ids=["default", "cpc", "scripts-no-flink"])
def test_off_identical_to_head(args, tmp_path):
    # Same render as the HEAD notebook/options/template on the same tree (other changes excluded)
    _overlay_head_tree(tmp_path)
    head = run_notebook(*args, cwd=tmp_path)
    now = run_notebook(*args)
    assert now["rendered"] == head["rendered"]
    assert now["warnings"] == head["warnings"]


@pytest.mark.parametrize("addon", list(ADDONS))
def test_on_renders_every_var_once_with_defaults(addon, off):
    name, checkbox, defaults = ADDONS[addon]
    result = run_notebook(f"{checkbox}=true")
    text = result["rendered"]
    assert text.count(begin(name)) == 1 and text.count(end(name)) == 1
    assert text.endswith(end(name) + "\n")
    found = exports(text, name)
    assert found == expected(defaults)
    for key, _ in defaults:
        assert text.count(f"export {key}=") == 1, key
    # only the block is appended to the checkbox-off render
    assert text.startswith(off["rendered"])
    assert text[len(off["rendered"]) :].startswith(begin(name))


def test_all_on_blocks_follow_cpc_in_order():
    text = run_notebook(
        "include_cpc_checkbox=true", *(f"{cb}=true" for _, cb, _ in ADDONS.values())
    )["rendered"]
    cpc_end = "# <<< confluent private cloud (added by promote_instance_to_confluent_private_cloud) <<<"
    positions = [text.index(cpc_end)] + [text.index(begin(n)) for n, _, _ in ADDONS.values()]
    assert positions == sorted(positions)
    assert text.endswith(end(FLINK_AI) + "\n")


def test_flink_ai_needs_the_flink_addon():
    result = run_notebook("include_flink_checkbox=false", "include_flink_ai_checkbox=true")
    assert begin(FLINK_AI) not in result["rendered"]
    assert "FLINK_AI_" not in result["rendered"]
    assert "Flink AI needs the Confluent Platform for Apache Flink addon" in result["warnings"]


def test_tier_widget_values_flow_existing_bucket():
    result = run_notebook(
        "include_tier_checkbox=true",
        "tier_chain_switch=false",
        "tier_bucket_source_select=existing",
        "tier_s3_bucket_input=my-bucket",
        "tier_s3_endpoint_input=https://s3.example.com",
        "tier_s3_region_input=eu-de",
        "tier_s3_access_key_input=AKIA-TEST-ACCESS",
        "tier_s3_secret_key_input=TEST-SECRET-VALUE",
        "tier_enable_default_switch=false",
        "tier_hotset_ms_input=3600000",
    )
    values = dict(exports(result["rendered"], TIER))
    assert values["CONFLUENT_TIER_CHAIN"] == "false"
    assert values["CONFLUENT_TIER_BUCKET_SOURCE"] == "existing"
    assert values["CONFLUENT_TIER_S3_BUCKET"] == "my-bucket"
    assert values["CONFLUENT_TIER_S3_ENDPOINT"] == "https://s3.example.com"
    assert values["CONFLUENT_TIER_S3_REGION"] == "eu-de"
    assert values["CONFLUENT_TIER_S3_ACCESS_KEY"] == "AKIA-TEST-ACCESS"
    assert values["CONFLUENT_TIER_S3_SECRET_KEY"] == "TEST-SECRET-VALUE"
    assert values["CONFLUENT_TIER_ENABLE_DEFAULT"] == "false"
    assert values["CONFLUENT_TIER_HOTSET_MS"] == "3600000"
    # secrets never reach the warnings
    assert "AKIA-TEST-ACCESS" not in result["warnings"]
    assert "TEST-SECRET-VALUE" not in result["warnings"]


def test_tier_obc_blanks_the_existing_bucket_fields():
    result = run_notebook(
        "include_tier_checkbox=true",
        "tier_s3_bucket_input=typed-bucket",
        "tier_s3_endpoint_input=https://typed",
        "tier_s3_region_input=typed-region",
        "tier_s3_access_key_input=TYPED-ACCESS",
        "tier_s3_secret_key_input=TYPED-SECRET",
        "tier_obc_name_input=my-obc",
    )
    values = dict(exports(result["rendered"], TIER))
    assert values["CONFLUENT_TIER_BUCKET_SOURCE"] == "obc"
    assert values["CONFLUENT_TIER_OBC_NAME"] == "my-obc"
    assert values["CONFLUENT_TIER_S3_BUCKET"] == ""
    assert values["CONFLUENT_TIER_S3_ENDPOINT"] == ""
    assert values["CONFLUENT_TIER_S3_REGION"] == "us-east-1"
    assert values["CONFLUENT_TIER_S3_ACCESS_KEY"] == ""
    assert values["CONFLUENT_TIER_S3_SECRET_KEY"] == ""


def test_gateway_widget_values_flow():
    result = run_notebook(
        "include_gateway_cp_checkbox=true",
        "gateway_cp_chain_checkbox=false",
        "gateway_cp_license_key_input=GW-KEY-123",
        "gateway_cp_expose_select=loadbalancer",
    )
    values = dict(exports(result["rendered"], GATEWAY))
    assert values["CONFLUENT_GATEWAY_ENABLED"] == "true"
    assert values["CONFLUENT_GATEWAY_CHAIN"] == "false"
    assert values["CONFLUENT_GATEWAY_LICENSE_KEY"] == "GW-KEY-123"
    assert values["CONFLUENT_GATEWAY_EXPOSE"] == "loadbalancer"
    assert "GW-KEY-123" not in result["warnings"]


def test_flink_ai_widget_values_flow():
    result = run_notebook(
        "include_flink_ai_checkbox=true",
        "flink_ai_chain_checkbox=false",
        'flink_ai_models_multiselect:=["patchtst", "ttm"]',
        "flink_ai_compute_pool_input=ai-pool",
        "flink_ai_compile_workers_input=2",
        "flink_ai_cache_size_input=",
        "flink_ai_bucket_source_select=existing",
        "flink_ai_s3_bucket_input=art-bucket",
        "flink_ai_s3_endpoint_input=http://minio:9000",
        "flink_ai_s3_access_key_input=AI-ACCESS",
        "flink_ai_s3_secret_key_input=AI-SECRET",
        "flink_ai_network_policy_switch=false",
        "flink_ai_llm_switch=true",
        "flink_ai_llm_endpoint_input=http://llm.eval.svc:8080/v1/chat/completions",
        "flink_ai_llm_model_input=qwen",
        "flink_ai_llm_model_name_input=llm",
        "flink_ai_llm_allowed_endpoints_input=http://llm.eval.svc:8080",
        "flink_ai_llm_api_key_input=LLM-KEY-XYZ",
        'flink_ai_llm_system_prompt_input=Say "hi"',
    )
    text = result["rendered"]
    values = dict(exports(text, FLINK_AI))
    assert values["FLINK_AI_CHAIN"] == "false"
    assert values["FLINK_AI_MODELS"] == "ttm,patchtst"  # option order
    assert values["FLINK_AI_COMPUTE_POOL"] == "ai-pool"
    assert values["FLINK_AI_COMPILE_WORKERS"] == "2"
    assert values["FLINK_AI_MODEL_CACHE_SIZE"] == ""
    assert values["FLINK_AI_ARTIFACTS_BUCKET_SOURCE"] == "existing"
    assert values["FLINK_AI_ARTIFACTS_S3_BUCKET"] == "art-bucket"
    assert values["FLINK_AI_ARTIFACTS_S3_ENDPOINT"] == "http://minio:9000"
    assert values["FLINK_AI_ARTIFACTS_S3_ACCESS_KEY"] == "AI-ACCESS"
    assert values["FLINK_AI_ARTIFACTS_S3_SECRET_KEY"] == "AI-SECRET"
    assert values["FLINK_AI_NETWORK_POLICY"] == "false"
    assert values["FLINK_AI_LLM_ENABLED"] == "true"
    assert values["FLINK_AI_LLM_ENDPOINT"] == "http://llm.eval.svc:8080/v1/chat/completions"
    assert values["FLINK_AI_LLM_MODEL"] == "qwen"
    assert values["FLINK_AI_LLM_MODEL_NAME"] == "llm"
    assert values["FLINK_AI_LLM_ALLOWED_ENDPOINTS"] == "http://llm.eval.svc:8080"
    assert values["FLINK_AI_LLM_API_KEY"] == "LLM-KEY-XYZ"
    # double quotes are escaped so the file stays valid shell
    assert 'export FLINK_AI_LLM_SYSTEM_PROMPT="Say \\"hi\\""' in text
    for secret in ("AI-ACCESS", "AI-SECRET", "LLM-KEY-XYZ"):
        assert secret not in result["warnings"]


def test_flink_ai_llm_off_blanks_llm_fields():
    result = run_notebook(
        "include_flink_ai_checkbox=true",
        "flink_ai_llm_endpoint_input=http://typed/v1/chat/completions",
        "flink_ai_llm_api_key_input=TYPED-KEY",
    )
    values = dict(exports(result["rendered"], FLINK_AI))
    assert values["FLINK_AI_LLM_ENABLED"] == "false"
    assert values["FLINK_AI_LLM_ENDPOINT"] == ""
    assert values["FLINK_AI_LLM_API_KEY"] == ""


def test_secret_and_prompt_dollars_are_literal_when_sourced(tmp_path):
    # $ in keys / license / prompt must not expand or run when confluent_vars.sh is sourced
    marker = tmp_path / "ran"
    result = run_notebook(
        "include_flink_ai_checkbox=true",
        "include_tier_checkbox=true",
        "include_gateway_cp_checkbox=true",
        "tier_bucket_source_select=existing",
        "tier_s3_secret_key_input=ab$HOME${UNSET_Q}",
        "gateway_cp_license_key_input=lic`id`$1",
        "flink_ai_llm_switch=true",
        f"flink_ai_llm_api_key_input=k$(touch {marker})",
        'flink_ai_llm_system_prompt_input=Say "$USER" \\n ${UNSET_Q}',
    )
    text = result["rendered"]
    blocks = "\n".join(
        text[text.index(begin(n)) : text.index(end(n))] for n in (TIER, GATEWAY, FLINK_AI)
    )
    script = tmp_path / "blocks.sh"
    script.write_text("set -u\n" + blocks + "\n")
    names = (
        "CONFLUENT_TIER_S3_SECRET_KEY",
        "CONFLUENT_GATEWAY_LICENSE_KEY",
        "FLINK_AI_LLM_API_KEY",
        "FLINK_AI_LLM_SYSTEM_PROMPT",
    )
    probe = "; ".join(f'print -r -- "${{{n}}}"' for n in names)
    proc = subprocess.run(
        ["zsh", "-fc", f"source {script} && {probe}"], capture_output=True, text=True
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == [
        "ab$HOME${UNSET_Q}",
        "lic`id`$1",
        f"k$(touch {marker})",
        'Say "$USER" \\n ${UNSET_Q}',
    ]
    assert not marker.exists()


def test_rendered_blocks_are_valid_zsh(all_on, tmp_path):
    script = tmp_path / "vars.sh"
    script.write_text(all_on["rendered"])
    proc = subprocess.run(["zsh", "-n", str(script)], capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


# ---- findings plumbing (pure, no notebook run) --------------------------------


def _templates():
    sys.path.insert(0, str(REPO))
    from src.helpers import confluent_id_options_templates as t

    return t


def test_check_inputs_turn_secrets_into_presence_flags():
    t = _templates()
    out = t.addon_check_inputs(
        {
            "CONFLUENT_TIER_S3_ACCESS_KEY": "abc",
            "CONFLUENT_TIER_S3_SECRET_KEY": "",
            "FLINK_AI_LLM_API_KEY": "k",
            "CONFLUENT_GATEWAY_LICENSE_KEY": "",
            "CONFLUENT_REGISTRY_PASSWORD": "pw",
            "CONFLUENT_TIER_CREDENTIALS_SECRET": "name-only",
        }
    )
    assert "abc" not in out.values() and "k" not in out.values() and "pw" not in out.values()
    assert out["CONFLUENT_TIER_S3_ACCESS_KEY_present"] == "true"
    assert bool(out["CONFLUENT_TIER_S3_ACCESS_KEY_present"]) is True
    assert out["CONFLUENT_TIER_S3_SECRET_KEY_present"] == "false"
    assert bool(out["CONFLUENT_TIER_S3_SECRET_KEY_present"]) is False
    assert out["FLINK_AI_LLM_API_KEY_present"] == "true"
    assert out["CONFLUENT_GATEWAY_LICENSE_KEY_present"] == "false"
    assert out["CONFLUENT_REGISTRY_PASSWORD_present"] == "true"
    assert out["CONFLUENT_TIER_CREDENTIALS_SECRET"] == "name-only"


def test_findings_shapes_and_missing_module():
    t = _templates()
    seen = {}

    def check_tuples(values):
        seen.update(values)
        return [("error", "bad thing"), ("warn", "careful")]

    assert t._addon_findings(lambda: check_tuples, {"X_API_KEY": "s3cr3t"}) == [
        "Error: bad thing",
        "careful",
    ]
    assert seen == {"X_API_KEY_present": "true"}
    as_dict = lambda values: {"errors": ["e1"], "warnings": ["w1"]}  # noqa: E731
    assert t._addon_findings(lambda: as_dict, {}) == ["Error: e1", "w1"]

    def missing():
        raise ImportError("not built yet")

    assert t._addon_findings(missing, {}) == []
    assert t._addon_findings(lambda: t._module_attr("no_such_wave2_module", "check"), {}) == []


@pytest.mark.skipif(
    not (REPO / "src/helpers/confluent_tiered_storage.py").exists(),
    reason="confluent_tiered_storage.py not built yet",
)
def test_tier_findings_reach_the_warnings(off):
    result = run_notebook("include_tier_checkbox=true")
    assert "tiered storage" in result["warnings"]
    assert "tiered storage" not in off["warnings"]


@pytest.mark.skipif(
    not (REPO / "src/helpers/confluent_flink_ai.py").exists(),
    reason="confluent_flink_ai.py not built yet",
)
def test_flink_ai_findings_reach_the_warnings():
    t = _templates()
    values = dict(expected(FLINK_AI_DEFAULTS))
    values["FLINK_AI_LLM_ENABLED"] = "true"
    values["FLINK_AI_LLM_ALLOWED_ENDPOINTS"] = "not-a-url"
    findings = t.flink_ai_check_findings(values)
    assert findings, "confluent_flink_ai.check found nothing for a malformed allowed endpoint"
    result = run_notebook(
        "include_flink_ai_checkbox=true",
        "flink_ai_llm_switch=true",
        "flink_ai_llm_allowed_endpoints_input=not-a-url",
    )
    assert any(plain(f) in result["warnings"] for f in findings)


def test_gateway_findings_reach_the_warnings():
    t = _templates()
    findings = t.gateway_cp_check_findings(dict(expected(GATEWAY_DEFAULTS)))
    if not findings:
        pytest.skip("no plain-CP gateway check module yet (confluent_gateway / confluent_cpc.check_gateway_cp)")
    result = run_notebook("include_gateway_cp_checkbox=true")
    off = run_notebook()
    first = plain(findings[0])
    assert first in result["warnings"]
    assert first not in off["warnings"]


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
