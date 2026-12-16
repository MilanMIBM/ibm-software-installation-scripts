#!/usr/bin/env python3
"""version_catalog.py - values no installed artifact carries (version_catalog.json).

    from src.helpers.version_catalog import catalog_value
    catalog_value("helm/pinned_version")          # "v3.18.4"

Paths are '/'-separated keys into version_catalog.json. The Confluent/Flink
defaults (confluent/... and flink/... paths listed in MASTER_PATHS) come from
confluent_versions_master.yaml instead, laid over the JSON tree. When a file,
or a key, cannot be read, the legacy literal (legacy_version_resolution.py) is
used with a warning on stderr, so callers keep working as they did before.

CLI (for the zsh side, vr_catalog in version_resolver.sh):
  version_catalog.py get <path>       value on stdout (objects as JSON); exit 1 when neither source has it
  version_catalog.py legacy <path>    only the legacy literal
"""

import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CATALOG = os.path.join(HERE, "version_catalog.json")
CONFLUENT_MASTER = os.path.join(HERE, "confluent_versions_master.yaml")

try:
    from . import legacy_version_resolution as legacy
except ImportError:
    sys.path.insert(0, HERE)
    import legacy_version_resolution as legacy

_MISSING = object()


# ---------------------------------------------------------------------------------------------------------------
# confluent_versions_master.yaml -> catalog paths
# ---------------------------------------------------------------------------------------------------------------
# (section, key) -> the catalog path it sets directly.
_MASTER_DIRECT = {
    ("platform", "confluent_version"): "confluent/version",
    ("platform", "control_center_version"): "confluent/c3_version",
    ("platform", "connect_image"): "confluent/connect_image",
    ("platform", "ldap_image"): "confluent/ldap_image",
    ("platform", "keycloak_image"): "confluent/keycloak_image",
    ("platform", "c3_gateway_image"): "confluent/c3_gateway_image",
    ("operator_mode", "cmf_chart_version"): "confluent/operator/cmf_chart",
    ("operator_mode", "flink_sql_image"): "confluent/operator/flink_sql_image",
    ("scripts_mode", "cmf_chart_version"): "flink/cmf_chart_version",
    ("scripts_mode", "flink_operator_chart_version"): "flink/operator_chart_version",
    ("scripts_mode", "cert_manager_version"): "flink/cert_manager_version",
    ("scripts_mode", "flink_sql_image"): "flink/sql_image",
    ("flink", "application_image"): "flink/application_image",
    ("flink", "application_version"): "flink/application_version",
    ("flink", "sql_version"): "flink/sql_version",
    ("private_cloud", "gateway_image"): "confluent/cpc/gateway_image",
    ("flink", "sql_image_2_3"): "flink/sql_image_2_3",
    ("flink", "sql_version_2_3"): "flink/sql_version_2_3",
    ("flink", "ai_models_image"): "flink/ai_models_image",
    ("flink", "ai_functions_jar"): "flink/ai_functions_jar",
    ("flink", "cli_image"): "confluent/cli_image",
    ("gateway", "gateway_image"): "confluent/gateway/gateway_image",
}
# Paths derived from operator_mode.cfk_version / fko_version.
_CFK_PATHS = ("confluent/operator/cfk_version", "confluent/operator/cfk_init_tag",
              "confluent/operator/cfk_csv", "confluent/operator/cfk_channel")
_FKO_PATHS = ("confluent/operator/fko_csv", "confluent/operator/fko_channel")
# Every path the master file owns (version_catalog.json does not carry them).
MASTER_PATHS = tuple(_MASTER_DIRECT.values()) + _CFK_PATHS + _FKO_PATHS


def _minor(version):
    """'3.4.1' -> '3.4'; '1.16.1-cp2' -> '1.16'."""
    return ".".join(str(version).split("-")[0].split(".")[:2])


def parse_master(text):
    """{section: {key: value}} from the master file's restricted format.

    Top-level 'section:' lines open a section; indented 'key: value' lines fill it.
    '#' starts a comment (a whole line, or after whitespace); values are kept as
    strings, surrounding quotes removed - so 2.5 stays "2.5", unlike a YAML loader.
    """
    out, section = {}, None
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.split(" #", 1)[0].split("\t#", 1)[0].rstrip()
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            if not line.endswith(":") or ":" in line[:-1]:
                raise ValueError(f"line {n}: expected '<section>:', got {raw.strip()!r}")
            section = line[:-1].strip()
            out.setdefault(section, {})
            continue
        key, sep, value = line.strip().partition(":")
        if section is None or not sep or not key:
            raise ValueError(f"line {n}: expected '  <key>: <value>' inside a section, got {raw.strip()!r}")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[section][key.strip()] = value
    return out


def master_values(master):
    """{catalog path: value} the parsed master file sets (derived CFK / cp-fko names included)."""
    values = {}
    for (section, key), path in _MASTER_DIRECT.items():
        value = (master.get(section) or {}).get(key)
        if value:
            values[path] = value
    cfk = (master.get("operator_mode") or {}).get("cfk_version")
    if cfk:
        values.update({
            "confluent/operator/cfk_version": cfk,
            "confluent/operator/cfk_init_tag": cfk,
            "confluent/operator/cfk_csv": f"confluent-for-kubernetes.v{cfk}",
            "confluent/operator/cfk_channel": _minor(cfk),
        })
    fko = (master.get("operator_mode") or {}).get("fko_version")
    if fko:
        values.update({
            "confluent/operator/fko_csv": f"cp-fko.v{fko}",
            "confluent/operator/fko_channel": f"stable-v{_minor(fko)}",
        })
    return values


def _set(tree, path, value):
    *parents, leaf = path.split("/")
    node = tree
    for part in parents:
        node = node.setdefault(part, {})
    node[leaf] = value


def _overlay_master(tree):
    """Lay confluent_versions_master.yaml over the catalog tree; legacy literals fill what it lacks."""
    name = os.path.basename(CONFLUENT_MASTER)
    try:
        with open(CONFLUENT_MASTER) as fh:
            values = master_values(parse_master(fh.read()))
    except (OSError, ValueError) as exc:
        print(f"[WARN] {name} unreadable ({exc}); using the legacy Confluent/Flink values", file=sys.stderr)
        values = {}
    for path in MASTER_PATHS:
        if path not in values:
            try:
                values[path] = legacy.legacy_pin(path)
            except KeyError:
                continue
            if os.path.exists(CONFLUENT_MASTER):
                print(f"[WARN] {path}: not set in {name}; using the legacy value {values[path]}", file=sys.stderr)
    for path, value in values.items():
        _set(tree, path, value)
    # Keep the compat rows of the chosen CFK / CMF lines on the chosen builds.
    op = tree.get("confluent", {}).get("operator", {})
    cfk_row = op.get("compat", {}).get("cfk", {}).get(_minor(op.get("cfk_version", "")))
    if isinstance(cfk_row, dict):
        cfk_row["csv"], cfk_row["init_tag"] = op["cfk_csv"], op["cfk_init_tag"]
    cmf_row = op.get("compat", {}).get("cmf", {}).get(_minor(op.get("cmf_chart", "")))
    if isinstance(cmf_row, dict) and "fko_csv" in op and cmf_row.get("fko_channel") == op.get("fko_channel"):
        cmf_row["fko_csv"] = op["fko_csv"]
    return tree


def _lookup(path):
    with open(CATALOG) as fh:
        node = json.load(fh)
    if path.split("/", 1)[0] in ("confluent", "flink"):
        node = _overlay_master(node)
    for part in path.split("/"):
        if not isinstance(node, dict) or part not in node:
            raise KeyError(path)
        node = node[part]
    return node


def catalog_value(path, default=_MISSING):
    """Catalog value at <path>; else the legacy literal; else <default> (KeyError without one)."""
    try:
        return _lookup(path)
    except (OSError, ValueError, KeyError) as exc:
        reason = f"not in {os.path.basename(CATALOG)}" if isinstance(exc, KeyError) else f"{os.path.basename(CATALOG)} unreadable ({exc})"
    try:
        value = legacy.legacy_pin(path)
    except KeyError:
        if default is _MISSING:
            raise KeyError(f"{path}: {reason}, and no legacy value") from None
        return default
    print(f"[WARN] {path}: {reason}; using the legacy value {value}", file=sys.stderr)
    return value


def main(argv):
    if len(argv) != 2 or argv[0] not in ("get", "legacy"):
        print(__doc__.split("CLI")[1], file=sys.stderr)
        return 2
    cmd, path = argv
    try:
        value = catalog_value(path) if cmd == "get" else legacy.legacy_pin(path)
    except KeyError as exc:
        print(f"[ERROR] {exc.args[0] if cmd == 'get' else f'{path}: no legacy value'}", file=sys.stderr)
        return 1
    print(value if isinstance(value, str) else json.dumps(value))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
