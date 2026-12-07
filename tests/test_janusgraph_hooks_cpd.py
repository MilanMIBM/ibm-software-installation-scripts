"""CP4D hooks for the JanusGraph add-on: INSTALL_JANUSGRAPH in cpd_vars.sh, the chain step, the notebook section."""

import difflib
import json
import os
import py_compile
import re
import subprocess
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_mcm_notebooks as tmn  # noqa: E402
from test_mcm_notebooks import URL_A, nb_sb, render_cpd_vars  # noqa: E402,F401

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
from helpers import janusgraph_cpd_notebook as jgnb  # noqa: E402

CHAIN = REPO / "scripts/install_cloud_pak_for_data/0_x_full_quick_install_script/full_swhub_x_cpd_installprocess.sh"
NOTEBOOK = REPO / "softwarehub_cp4d_vars_generation.py"


class W:
    def __init__(self, value):
        self.value = value


def lines(text):
    return text.splitlines()


class TestVarsTemplate:
    def test_without_datastax_nothing_changes(self):
        off = render_cpd_vars(components_to_install_str="cpd_platform")
        assert "INSTALL_JANUSGRAPH" not in off and "JanusGraph" not in off

    def test_datastax_adds_only_the_prep_line_and_the_janusgraph_lines(self):
        off = render_cpd_vars(components_to_install_str="cpd_platform")
        on = render_cpd_vars(components_to_install_str="cpd_platform,datastax_mc")
        diff = list(difflib.unified_diff(lines(off), lines(on), lineterm="", n=0))
        # CPD_COMPONENTS echoes the component list, which differs by construction.
        changed = [d for d in diff if d[0] in "+-" and d[:3] not in ("+++", "---") and "CPD_COMPONENTS" not in d]
        removed = [d for d in changed if d.startswith("-")]
        added = [d[1:] for d in changed if d.startswith("+")]
        assert removed == []
        assert added[0] == 'export PREP_DATASTAX="true"'
        assert [a for a in added if a.startswith("export")] == ['export PREP_DATASTAX="true"', 'export INSTALL_JANUSGRAPH="false"']
        assert all(a.startswith(("export", "#")) for a in added) and len(added) == 4

    @pytest.mark.parametrize("components", ["watsonx_data_premium", "datastax_mc,cpd_platform"])
    def test_written_as_false_when_the_widgets_are_missing_or_off(self, components):
        assert 'export INSTALL_JANUSGRAPH="false"' in render_cpd_vars(components_to_install_str=components)
        text = render_cpd_vars(components_to_install_str=components, janusgraph_enable_checkbox=W(True), janusgraph_chain_checkbox=W(False))
        assert 'export INSTALL_JANUSGRAPH="false"' in text

    def test_true_only_when_enabled_and_chained(self):
        text = render_cpd_vars(components_to_install_str="datastax_mc", janusgraph_enable_checkbox=W(True), janusgraph_chain_checkbox=W(True))
        assert 'export INSTALL_JANUSGRAPH="true"' in text

    def test_rendered_file_is_valid_zsh(self, tmp_path):
        path = tmp_path / "cpd_vars.sh"
        path.write_text(render_cpd_vars(components_to_install_str="datastax_mc", janusgraph_enable_checkbox=W(True), janusgraph_chain_checkbox=W(True)))
        assert subprocess.run(["zsh", "-n", str(path)], capture_output=True, check=False).returncode == 0


class TestChain:
    @pytest.fixture(autouse=True)
    def _cluster(self, tmp_path):
        """An empty cpd_vars.sh in a temp cluster root, so the chain loads without any real config."""
        root = tmp_path / "cluster"
        (root / "cp4d_config").mkdir(parents=True)
        (root / "cp4d_config" / "cpd_vars.sh").write_text("")
        (tmp_path / "home").mkdir()
        self.base = {"PATH": os.environ["PATH"], "HOME": str(tmp_path / "home"), "TMPDIR": str(tmp_path),
                     "MCM_CLUSTER_ROOT": str(root), "_CP4D_REPO_ROOT": str(REPO), "LANG": "C"}

    def _steps(self, env):
        full = {**self.base, **env}
        out = subprocess.run(["zsh", str(CHAIN), "--list-steps"], capture_output=True, text=True, env=full, check=False, timeout=120)
        assert out.returncode == 0, out.stdout[-1500:] + out.stderr[-1500:]
        found = (re.match(r"\[INFO\]\s+\[(\w+)\s*\]\s+(\S+)", ln) for ln in out.stdout.splitlines())
        return {m.group(2): m.group(1) for m in found if m}

    def test_syntax(self):
        assert subprocess.run(["zsh", "-n", str(CHAIN)], capture_output=True, check=False).returncode == 0

    def test_janusgraph_steps_follow_control_center_and_are_off_by_default(self):
        steps = self._steps({"DO_JANUSGRAPH": "", "INSTALL_JANUSGRAPH": ""})
        names = list(steps)
        assert names[-2:] == ["janusgraph-config", "janusgraph"]
        assert names.index("swhub-control-center") < names.index("janusgraph-config")
        assert steps["janusgraph"] == "off" and steps["janusgraph-config"] == "off"

    def test_install_flag_in_cpd_vars_turns_the_step_on(self):
        assert self._steps({"INSTALL_JANUSGRAPH": "true"})["janusgraph"] == "run"
        assert self._steps({"INSTALL_JANUSGRAPH": "false", "DO_JANUSGRAPH": ""})["janusgraph"] == "off"

    def test_do_flag_wins_over_the_vars_flag(self):
        assert self._steps({"INSTALL_JANUSGRAPH": "false", "DO_JANUSGRAPH": "true"})["janusgraph"] == "run"

    def test_the_step_uses_the_janusgraph_chain_with_the_wxd_backend(self):
        text = CHAIN.read_text()
        assert "full_janusgraph_installprocess.sh" in text and "--backend wxd" in text
        assert "h_step --warn janusgraph " in text


class TestHelper:
    def test_available_only_with_an_hcd_component(self):
        assert jgnb.janusgraph_available("cpd_platform,datastax_mc")
        assert jgnb.janusgraph_available("watsonx_data_premium")
        assert not jgnb.janusgraph_available("cpd_platform,db2")
        assert not jgnb.janusgraph_available("")

    def test_render_defaults_and_valid_zsh(self, tmp_path):
        text = jgnb.render_janusgraph_vars({"ocp_url": "https://api.x:6443", "ocp_password": "p'w$d"})
        assert 'export JANUSGRAPH_BACKEND=\'wxd\'' in text and "export JANUSGRAPH_ENDPOINT_MODE=\"local\"" in text
        assert "JANUSGRAPH_NAME='janusgraph'" in text and "JANUSGRAPH_GRAPHS='graph'" in text
        path = tmp_path / "janusgraph_vars.sh"
        path.write_text(text)
        assert subprocess.run(["zsh", "-n", str(path)], capture_output=True, check=False).returncode == 0
        out = subprocess.run(["zsh", "-c", 'ENV_TARGET=janusgraph source "$1"; print -r -- "$OCP_PASSWORD"', "x", str(path)],
                             capture_output=True, text=True, check=False)
        assert out.stdout.strip() == "p'w$d"

    def test_settings_flow_through(self):
        text = jgnb.render_janusgraph_vars({"name": "jg-two", "namespace": "jg2", "graphs": "a, b_c", "index_backend": "lucene",
                                            "endpoint_mode": "both", "storage_class": "ceph-rbd", "hcd_namespace": "cpd-operands"})
        for expected in ("JANUSGRAPH_NAME='jg-two'", "JANUSGRAPH_NAMESPACE='jg2'", "JANUSGRAPH_GRAPHS='a,b_c'", "JANUSGRAPH_KEYSPACE_PREFIX='jg_two'",
                         "JANUSGRAPH_INDEX_BACKEND='lucene'", "JANUSGRAPH_INDEX_STORAGE_CLASS='ceph-rbd'", "JANUSGRAPH_HCD_NAMESPACE='cpd-operands'",
                         'JANUSGRAPH_ENDPOINT_MODE="both"'):
            assert expected in text

    @pytest.mark.parametrize("bad", [{"name": "Bad_Name"}, {"namespace": "openshift-x"}, {"graphs": "ok,Bad"}, {"graphs": " , "},
                                     {"index_backend": "solr"}, {"endpoint_mode": "wide"}, {"backend": "x"}])
    def test_bad_values_are_refused(self, bad):
        with pytest.raises(ValueError):
            jgnb.render_janusgraph_vars(bad)


class TestNotebook:
    def test_compiles_and_wires_the_names(self):
        py_compile.compile(str(NOTEBOOK), doraise=True)
        text = NOTEBOOK.read_text()
        assert "from src.helpers.janusgraph_cpd_notebook import" in text
        assert "@app.function" not in text
        for name in ("janusgraph_enable_checkbox", "janusgraph_chain_checkbox", "janusgraph_vars_template_editor", "janusgraph_settings"):
            assert text.count(name) >= 3

    def _run(self, sb, components, enabled):
        import shutil

        shutil.rmtree(sb.repo / "configs", ignore_errors=True)
        values = {
            "mcm_enable_checkbox": True, "mcm_name_input": "", "cluster_url_input": URL_A, "mcm_overwrite_checkbox": False,
            "save_to_config_dir_button": True, "cpd_vars_template_editor": f'export OCP_URL="{URL_A}"\n',
            "install_component_table_1": [{"component_id": c} for c in components], "install_component_table_2": [],
            "janusgraph_enable_checkbox": enabled, "janusgraph_graphs_input": "g1,g2",
        }
        # The shared driver's widget stand-in lacks center()/style() and a display form, which the layout cell calls.
        driver = tmn.NOTEBOOK_DRIVER.replace(
            "    def __init__(self, value):\n        self.value = value\n",
            "    def __init__(self, value):\n        self.value = value\n"
            "    def center(self): return self\n    def style(self, *a, **k): return self\n"
            "    def _mime_(self): return 'text/plain', 'w'\n")
        assert driver != tmn.NOTEBOOK_DRIVER
        original, tmn.NOTEBOOK_DRIVER = tmn.NOTEBOOK_DRIVER, driver
        try:
            result = tmn.run_notebook(sb, "softwarehub_cp4d_vars_generation.py", values)
        finally:
            tmn.NOTEBOOK_DRIVER = original
        return result, sorted((sb.repo / "configs").rglob("janusgraph_vars.sh"))

    def test_saves_janusgraph_vars_next_to_the_cp4d_folder(self, nb_sb):
        result, found = self._run(nb_sb, ["datastax_mc"], True)
        assert result["saved"], result
        assert len(found) == 1 and found[0].parent.name == "janusgraph_config"
        assert oct(found[0].stat().st_mode & 0o777) == "0o600"
        assert "JANUSGRAPH_GRAPHS='g1,g2'" in found[0].read_text()

    @pytest.mark.parametrize("components,enabled", [(["cpd_platform"], True), (["datastax_mc"], False)])
    def test_nothing_written_when_not_offered_or_not_enabled(self, nb_sb, components, enabled):
        result, found = self._run(nb_sb, components, enabled)
        assert result["saved"] and found == []
