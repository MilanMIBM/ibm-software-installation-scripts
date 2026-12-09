"""confluent_versions_master.yaml: parsing, derived names, the catalog overlay and its fallbacks."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from src.helpers import legacy_version_resolution as legacy  # noqa: E402
from src.helpers import version_catalog as vc  # noqa: E402

MASTER = REPO / "src/helpers/confluent_versions_master.yaml"


def _master():
    return vc.parse_master(MASTER.read_text())


def test_every_key_maps_and_every_path_is_set():
    master = _master()
    known = {(s, k) for s, k in vc._MASTER_DIRECT} | {("operator_mode", "cfk_version"), ("operator_mode", "fko_version")}
    present = {(s, k) for s, keys in master.items() for k in keys}
    assert present == known, f"unknown {present - known}, missing {known - present}"
    assert set(vc.master_values(master)) == set(vc.MASTER_PATHS)


def test_every_master_path_has_a_legacy_pin():
    for path in vc.MASTER_PATHS:
        assert legacy.legacy_pin(path)


def test_json_does_not_duplicate_master_values():
    tree = json.loads((REPO / "src/helpers/version_catalog.json").read_text())
    for path in vc.MASTER_PATHS:
        node = tree
        for part in path.split("/"):
            node = node.get(part) if isinstance(node, dict) else None
        assert node is None, f"{path} is still in version_catalog.json"


def test_values_stay_strings_and_names_derive():
    m = vc.parse_master("operator_mode:\n  cfk_version: 3.5.0   # note\n  fko_version: '1.17.0-cp1'\n"
                        "scripts_mode:\n  cmf_chart_version: 2.5\n")
    v = vc.master_values(m)
    assert v["flink/cmf_chart_version"] == "2.5"
    assert v["confluent/operator/cfk_channel"] == "3.5"
    assert v["confluent/operator/cfk_csv"] == "confluent-for-kubernetes.v3.5.0"
    assert v["confluent/operator/cfk_init_tag"] == "3.5.0"
    assert v["confluent/operator/fko_channel"] == "stable-v1.17"
    assert v["confluent/operator/fko_csv"] == "cp-fko.v1.17.0-cp1"


@pytest.mark.parametrize("bad", ["key: value\n", "platform:\nconfluent_version 8\n", "  orphan: 1\n"])
def test_malformed_lines_raise(bad):
    with pytest.raises(ValueError):
        vc.parse_master(bad)


def test_catalog_reads_the_master():
    v = vc.master_values(_master())
    for path in vc.MASTER_PATHS:
        assert vc.catalog_value(path) == v[path]
    op = vc.catalog_value("confluent/operator")
    row = op["compat"]["cfk"][op["cfk_channel"]]
    assert (row["csv"], row["init_tag"]) == (op["cfk_csv"], op["cfk_init_tag"])
    assert op["compat"]["cmf"]["2.5"]["fko_csv"] == op["fko_csv"]
    assert op["flink_version_max"]  # JSON-only keys survive the overlay


def test_missing_master_falls_back_to_legacy(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(vc, "CONFLUENT_MASTER", str(tmp_path / "absent.yaml"))
    assert vc.catalog_value("confluent/version") == legacy.legacy_pin("confluent/version")
    assert "unreadable" in capsys.readouterr().err


def test_cli_get_has_no_warnings():
    py = REPO / ".venv/bin/python"
    r = subprocess.run([str(py if py.exists() else sys.executable), "-I", str(REPO / "src/helpers/version_catalog.py"),
                        "get", "confluent/operator/fko_channel"], capture_output=True, text=True)
    assert r.returncode == 0 and r.stdout.strip().startswith("stable-v") and r.stderr == ""
