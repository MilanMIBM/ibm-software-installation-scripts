#!/usr/bin/env python3
"""Repair a mis-indented line in install-options.yml before cpd-cli reads it.

    install_options_autoheal.py <install-options.yml> [--check]

A file that parses is left alone. A file that does not parse because a line
sits at an indent YAML can't place (3 spaces where 2 or 4 fit, or a tab) gets
that line moved to an indent that works, along with any lines nested under it.
When more than one indent parses, the key has to land at a path one of the
install-options templates defines, otherwise nothing is changed. The original
is kept as <file>.bak.<UTC timestamp>.

--check reports what would change and writes nothing.

Exit codes: 0 parses (as is or after the repair), 2 does not parse and can't be
repaired safely (file unchanged), 3 PyYAML is missing (file unchanged).
"""
from __future__ import annotations

import re
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    import yaml
except ImportError:  # pragma: no cover - exercised by the shell wrapper
    yaml = None

TEMPLATE_DIR = Path(__file__).resolve().parent / "config_file_jinja2_templates"
TEMPLATES = ("install_options_template_v2.sh.j2", "install_options_template.sh.j2")
MAX_REPAIRS = 20

# "key:" or "- key:" at the start of a line, after the indent.
_KEY_RE = re.compile(r"^(?P<ind>[ \t]*)(?P<dash>-[ \t]+)?(?P<key>[^\s#:'\"\-{][^:#]*?|'[^']*'|\"[^\"]*\"):(?:[ \t]|$)")
_ITEM_RE = re.compile(r"^(?P<ind>[ \t]*)-(?:[ \t]|$)")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" \t"))


def _meaningful(line: str) -> bool:
    s = line.strip()
    return bool(s) and not s.startswith("#") and not s.startswith("{%") and not s.startswith("{#")


def key_paths(lines: list[str]) -> list[tuple[int, tuple[str, ...]]]:
    """(line index, key path) for each key line, from indentation alone.

    List items count as "[]" so paths ignore list positions. A '---' line starts
    a new document. Works on text that does not parse, which is the point.
    """
    out: list[tuple[int, tuple[str, ...]]] = []
    stack: list[tuple[int, str]] = []
    for i, line in enumerate(lines):
        if line.rstrip() == "---":
            stack = []
            continue
        if not _meaningful(line):
            continue
        n = _indent(line)
        while stack and stack[-1][0] >= n:
            stack.pop()
        m = _KEY_RE.match(line)
        if m:
            if m.group("dash"):
                stack.append((n, "[]"))
                n = n + len(m.group("dash"))
            key = m.group("key").strip().strip("'\"")
            out.append((i, tuple(k for _, k in stack) + (key,)))
            stack.append((n, key))
        elif _ITEM_RE.match(line):
            stack.append((n, "[]"))
    return out


def known_paths() -> set[tuple[str, ...]]:
    """Key paths the templates define, commented-out options included."""
    paths: set[tuple[str, ...]] = set()
    for name in TEMPLATES:
        f = TEMPLATE_DIR / name
        if not f.is_file():
            continue
        lines = []
        for line in f.read_text(encoding="utf-8").splitlines():
            # An option commented out as "#    key: v" keeps its column once the
            # '#' goes: the templates comment out with the '#' in column 0.
            if line.startswith("#") and _KEY_RE.match(line[1:]):
                line = line[1:]
            lines.append(line)
        paths.update(p for _, p in key_paths(lines))
    return paths


def parse_error(text: str):
    """None when every document parses, else the yaml error."""
    try:
        for _ in yaml.safe_load_all(text):
            pass
        return None
    except yaml.YAMLError as exc:
        return exc


def _error_line(exc) -> int | None:
    mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark", None)
    return mark.line if mark is not None else None


def _subtree_end(lines: list[str], i: int) -> int:
    """Index after the last line nested under line i (comments in between ride along)."""
    base = _indent(lines[i])
    j, end = i + 1, i + 1
    while j < len(lines):
        line = lines[j]
        if line.rstrip() == "---":
            break
        if _meaningful(line):
            if _indent(line) <= base:
                break
            end = j + 1
        j += 1
    return end


def _reindent(lines: list[str], start: int, end: int, new: int) -> list[str]:
    old = _indent(lines[start])
    out = list(lines)
    for k in range(start, end):
        line = lines[k]
        if not line.strip():
            continue
        cur = _indent(line)
        body = line[cur:]
        target = new + (cur - old) if k > start else new
        # A tab-indented child keeps its offset from the line it belongs to.
        out[k] = " " * max(target, 0) + body
    return out


def _candidate_indents(lines: list[str], i: int) -> list[int]:
    """Indents line i could take: those of its open parents, plus one level deeper."""
    cands: set[int] = set()
    prev = None
    stack: list[int] = []
    for k in range(i - 1, -1, -1):
        line = lines[k]
        if line.rstrip() == "---":
            break
        if not _meaningful(line):
            continue
        n = _indent(line)
        if prev is None:
            prev = (n, line)
        if not stack or n < stack[-1]:
            stack.append(n)
            m = _KEY_RE.match(line)
            if m and m.group("dash"):
                cands.add(n + len(m.group("dash")))
        if n == 0:
            break
    cands.update(stack)
    if prev is not None and prev[1].rstrip().endswith(":"):
        cands.add(prev[0] + 2)
    if not stack:
        cands.add(0)
    return sorted(cands)


def _attempt(lines: list[str], i: int, known: set, start_err_line: int):
    """(new lines, new indent) for line i, or None if no repair is safe."""
    raw = lines[i]
    has_tab = "\t" in raw[: _indent(raw)]
    cur = len(raw[: _indent(raw)].expandtabs(2)) if has_tab else _indent(raw)
    end = _subtree_end(lines, i)
    viable = []
    for c in _candidate_indents(lines, i):
        if c == cur and not has_tab:
            continue
        trial = _reindent(lines, i, end, c)
        err = parse_error("\n".join(trial) + "\n")
        if err is not None:
            el = _error_line(err)
            # It must at least get past this line.
            if el is None or el <= max(i, start_err_line):
                continue
        trial_paths = key_paths(trial)
        moved = [p for k, p in trial_paths if i <= k < end]
        others = {p for k, p in trial_paths if not i <= k < end}
        if any(p in others for p in moved):
            continue  # would duplicate a key that is already there
        viable.append((c, trial, moved, err is None))
    if not viable:
        return None
    if len(viable) == 1:
        c, trial, moved, _ = viable[0]
        if not known or not moved or moved[0] in known:
            return trial, c, moved
        return None
    fits = [v for v in viable if v[2] and v[2][0] in known]
    if len(fits) == 1:
        c, trial, moved, _ = fits[0]
        return trial, c, moved
    return None


def heal(text: str, known: set | None = None):
    """(new text or None, changes, error). New text None means: leave it as is.

    known: the key paths a repair may land on; the templates' paths by default.
    """
    if parse_error(text) is None:
        return None, [], None
    if known is None:
        known = known_paths()
    lines = text.split("\n")
    changes = []
    for _ in range(MAX_REPAIRS):
        err = parse_error("\n".join(lines))
        if err is None:
            return "\n".join(lines), changes, None
        el = _error_line(err)
        if el is None or el >= len(lines):
            return None, changes, err
        # The error mark is the line yaml could not place, or the one before it.
        done = False
        for i in (el, el - 1):
            if 0 <= i < len(lines) and _meaningful(lines[i]):
                got = _attempt(lines, i, known, el - 1 if i == el else el)
                if got:
                    old = _indent(lines[i])
                    lines, new, moved = got
                    changes.append((i + 1, lines[i].strip(), old, new, ".".join(moved[0]) if moved else ""))
                    done = True
                    break
        if not done:
            return None, changes, err
    return None, changes, parse_error("\n".join(lines))


def main(argv: list[str]) -> int:
    args = [a for a in argv if a != "--check"]
    check = "--check" in argv
    if len(args) != 1:
        print(__doc__.strip().splitlines()[2], file=sys.stderr)
        return 2
    if yaml is None:
        print("[WARN] install-options auto-heal: PyYAML is not available - not checked.", file=sys.stderr)
        return 3
    path = Path(args[0])
    text = path.read_text(encoding="utf-8")
    new, changes, err = heal(text)
    if new is None and err is None:
        return 0
    if new is None:
        mark = _error_line(err)
        where = f" line {mark + 1}" if mark is not None else ""
        print(f"[ERROR] {path.name} does not parse ({where.strip() or 'unknown line'}), and no safe "
              f"automatic fix was found. cpd-cli will reject it. Fix the indentation by hand:", file=sys.stderr)
        print("        " + str(err).replace("\n", "\n        "), file=sys.stderr)
        return 2
    for line_no, body, old, new_ind, kpath in changes:
        dest = f" (now {kpath})" if kpath else ""
        print(f"[WARN] {path.name} line {line_no}: '{body}' indented {old} -> {new_ind}{dest}.", file=sys.stderr)
    if check:
        print(f"[WARN] --check: {path} not changed.", file=sys.stderr)
        return 0
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup = path.with_name(f"{path.name}.bak.{stamp}")
    shutil.copy2(path, backup)
    path.write_text(new, encoding="utf-8")
    print(f"[WARN] {path.name} did not parse and was repaired; original kept as {backup.name}.", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
