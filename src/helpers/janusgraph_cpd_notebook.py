"""Helpers for the JanusGraph section of softwarehub_cp4d_vars_generation.py.

Kept in a .py file (not @app.function cells). The notebook calls:

    janusgraph_available(components_to_install_str)  -> bool, True when HCD is selected
    default_janusgraph_settings()                     -> dict of the widget defaults
    render_janusgraph_vars(settings)                  -> janusgraph_vars.sh text

render_janusgraph_vars uses the same template as 0.0_generate_janusgraph_config.sh
(janusgraph_variable_template.sh.j2), so the notebook and the script write the same file.
"""

import re
from datetime import datetime, timezone
from pathlib import Path

import jinja2

TEMPLATE_DIR = Path(__file__).resolve().parent / "config_file_jinja2_templates"
TEMPLATE_NAME = "janusgraph_variable_template.sh.j2"

NAME_RE = re.compile(r"^[a-z][a-z0-9-]{0,30}$")
NS_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
GRAPH_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")

# Components whose selection means an HCD (DataStax) datacenter is there to link to.
HCD_COMPONENT_IDS = ("watsonx_data_premium", "datastax_mc")

JANUSGRAPH_DEFAULTS = {
    "name": "janusgraph",
    "namespace": "janusgraph",
    "graphs": "graph",
    "index_backend": "none",
    "endpoint_mode": "local",
    "backend": "wxd",
    "hcd_namespace": "",
    "storage_class": "",
    "version": "",
    "ocp_url": "",
    "ocp_username": "",
    "ocp_password": "",
    "ocp_token": "",
    "store_vault": "false",
}


def janusgraph_available(components_to_install_str):
    """True when the selected components include an HCD (watsonx.data Premium or Mission Control)."""
    selected = (components_to_install_str or "").split(",")
    return any(c in selected for c in HCD_COMPONENT_IDS)


def default_janusgraph_settings():
    return dict(JANUSGRAPH_DEFAULTS)


def _shq(value):
    return "'" + str(value).replace("'", "'\\''") + "'"


def _catalog_version():
    try:
        import json

        catalog = json.loads((Path(__file__).resolve().parent / "version_catalog.json").read_text())
        return catalog["janusgraph"]["default"]
    except (OSError, KeyError, ValueError):
        return "1.2.0"


def render_janusgraph_vars(settings=None):
    """Return janusgraph_vars.sh text; settings override JANUSGRAPH_DEFAULTS. Raises ValueError on bad values."""
    ctx = {**JANUSGRAPH_DEFAULTS, **{k: v for k, v in (settings or {}).items() if v is not None}}
    name, namespace = str(ctx["name"]).strip(), str(ctx["namespace"]).strip() or str(ctx["name"]).strip()
    if not NAME_RE.match(name) or name.endswith("-"):
        raise ValueError(f"JanusGraph name '{name}': use [a-z][a-z0-9-], at most 31 characters")
    if not NS_RE.match(namespace) or namespace in ("default",) or namespace.startswith(("openshift", "kube-")):
        raise ValueError(f"JanusGraph namespace '{namespace}' is not usable")
    graphs = [g.strip() for g in str(ctx["graphs"]).split(",") if g.strip()]
    if not graphs:
        raise ValueError("JanusGraph graphs is empty")
    for g in graphs:
        if not GRAPH_RE.match(g):
            raise ValueError(f"graph name '{g}': use [a-z][a-z0-9_], at most 48 characters")
    if ctx["index_backend"] not in ("none", "lucene"):
        raise ValueError("index backend must be none or lucene")
    if ctx["endpoint_mode"] not in ("local", "public", "both"):
        raise ValueError("endpoint mode must be local, public or both")
    if ctx["backend"] not in ("wxd", "mc", "external"):
        raise ValueError("backend must be wxd, mc or external")

    values = {
        "mode_flag": "--from-cpd",
        "source_file": "cpd_vars.sh (notebook)",
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ocp_url": ctx["ocp_url"],
        "ocp_username": ctx["ocp_username"],
        "ocp_password": ctx["ocp_password"],
        "ocp_token": ctx["ocp_token"],
        "backend": ctx["backend"],
        "hcd_namespace": ctx["hcd_namespace"],
        "mc_project": "hcd" if ctx["backend"] == "mc" else "",
        "hcd_dc": "",
        "cql_route": "service",
        "gateway_name": "",
        "name": name,
        "namespace": namespace,
        "version": ctx["version"] or _catalog_version(),
        "prefix": name.replace("-", "_"),
        "graphs": ",".join(graphs),
        "index_backend": ctx["index_backend"],
        "storage_class": ctx["storage_class"],
        "store_vault": "true" if str(ctx["store_vault"]).lower() in ("true", "yes", "1") else "false",
    }
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(TEMPLATE_DIR)),
        undefined=jinja2.StrictUndefined,
        keep_trailing_newline=True,
    )
    env.filters["shq"] = _shq
    text = env.get_template(TEMPLATE_NAME).render(**values)
    # The generator script has no endpoint option; the notebook sets it after rendering.
    if ctx["endpoint_mode"] != "local":
        text, n = re.subn(
            r'^export JANUSGRAPH_ENDPOINT_MODE="local"$',
            f'export JANUSGRAPH_ENDPOINT_MODE="{ctx["endpoint_mode"]}"',
            text,
            flags=re.M,
        )
        if n != 1:
            raise ValueError("JANUSGRAPH_ENDPOINT_MODE line not found in the template")
    return text
