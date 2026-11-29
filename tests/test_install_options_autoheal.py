"""install_options_autoheal.py: repair a mis-indented line, leave everything else alone."""
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src" / "helpers"))
import install_options_autoheal as ah  # noqa: E402

KNOWN = {("top", "block", "list"), ("top", "block", "opt")}

# "opt" sits 3 spaces in: between "block" (2) and "list" (4).
BROKEN = """\
top:
  block:
    list:
      - a
   opt: x
"""


def test_valid_file_is_left_alone():
    assert ah.heal(BROKEN.replace("   opt", "    opt"), KNOWN) == (None, [], None)


def test_misindented_line_moves_to_the_known_path():
    new, _, err = ah.heal(BROKEN, KNOWN)
    assert err is None
    assert yaml.safe_load(new) == {"top": {"block": {"list": ["a"], "opt": "x"}}}


def test_unknown_key_is_not_guessed():
    new, _, err = ah.heal(BROKEN, known={("top", "block", "list")})
    assert new is None and err is not None


def test_cli_keeps_a_backup(tmp_path, monkeypatch):
    monkeypatch.setattr(ah, "known_paths", lambda: KNOWN)
    f = tmp_path / "install-options.yml"
    f.write_text(BROKEN)
    assert ah.main([str(f)]) == 0
    assert yaml.safe_load(f.read_text())["top"]["block"]["opt"] == "x"
    assert [b.read_text() for b in tmp_path.glob("*.bak.*")] == [BROKEN]
