"""The Brewfile and README's dependency table must list the same formulae."""

from __future__ import annotations

import os
import re

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _brewfile_formulae() -> set[str]:
    """Formulae in the Brewfile, commented-out (optional) ones included."""
    with open(os.path.join(ROOT, "Brewfile"), encoding="utf-8") as f:
        return set(re.findall(r'^\s*#?\s*brew "([^"]+)"', f.read(), re.M))


def _readme_table_tools() -> set[str]:
    with open(os.path.join(ROOT, "README.md"), encoding="utf-8") as f:
        text = f.read()
    section = text[text.index("### System Dependencies"):
                   text.index("### Python Dependencies")]
    return set(re.findall(r"^\| \*\*([\w@.\-]+)\*\*", section, re.M))


def test_brewfile_lists_the_known_dependencies():
    assert {"ffmpeg", "fribidi", "node", "normalize"} <= _brewfile_formulae()


def test_readme_table_matches_brewfile():
    """Every tool in README's table is in the Brewfile and vice versa (the
    optional Python formula aside, which README covers in prose)."""
    brew = _brewfile_formulae() - {f for f in _brewfile_formulae()
                                   if f.startswith("python@")}
    assert _readme_table_tools() == brew
