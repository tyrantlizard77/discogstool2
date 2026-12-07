"""Guard Python 3.9 compatibility — the Python that ships with macOS.

The project venv may be a newer Homebrew Python, but `python3 -m venv .venv`
on a stock Mac (the documented setup, and what install_server.sh uses) gives
3.9.  Code that only runs on 3.10+ therefore breaks a fresh install while the
developer's own suite stays green.

The real proof is running the suite under 3.9 (see CLAUDE.md).  This test is
the cheap guard that runs on any Python: it statically rejects the 3.10+
constructs that are easy to write without noticing.

Annotations are not checked for `X | Y`, because every module starts with
`from __future__ import annotations` and so never evaluates them — which is
why that import is required everywhere.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

# typing names added in 3.10 or later
NEW_TYPING = {
    "TypeAlias", "ParamSpec", "TypeGuard", "Concatenate", "ParamSpecArgs",
    "ParamSpecKwargs", "Self", "LiteralString", "Never", "assert_never",
    "reveal_type", "Required", "NotRequired", "Unpack", "TypeVarTuple",
    "is_typeddict", "TypeIs", "override", "dataclass_transform",
}
# stdlib modules added in 3.10 or later
NEW_MODULES = {"tomllib"}
# calls added in 3.10 or later, by the name they are called through
NEW_CALLS = {
    "itertools.pairwise", "pairwise", "itertools.batched", "batched",
    "hashlib.file_digest", "file_digest", "aiter", "anext",
}
NEW_ATTRS = {"datetime.UTC", "enum.StrEnum"}

_TYPEISH = {"int", "str", "float", "bool", "bytes", "dict", "list", "tuple",
            "set", "frozenset", "object", "type", "Any"}


def _project_sources() -> list[Path]:
    """Every Python file the project ships: modules, entry scripts, tests."""
    files = sorted(ROOT.glob("*.py")) + sorted((ROOT / "tests").glob("*.py"))
    for p in sorted(ROOT.glob("dt_*")):
        if p.is_file() and p.read_text(encoding="utf-8").startswith("#!/usr/bin/env python"):
            files.append(p)
    return files


def _looks_like_type(node: ast.AST) -> bool:
    """Heuristic: could this operand of `|` be a type rather than a value?

    ALL_CAPS names are constants (`os.O_WRONLY | os.O_CREAT`), not types.
    """
    if isinstance(node, ast.Constant):
        return node.value is None
    if isinstance(node, ast.Name):
        return node.id in _TYPEISH or (node.id[:1].isupper() and not node.id.isupper())
    if isinstance(node, ast.Attribute):
        return node.attr[:1].isupper() and not node.attr.isupper()
    if isinstance(node, ast.Subscript):
        return _looks_like_type(node.value)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _looks_like_type(node.left) or _looks_like_type(node.right)
    return False


class _Finder(ast.NodeVisitor):
    def __init__(self, name: str) -> None:
        self.name = name
        self.hits: list[str] = []
        self._in_annotation = 0

    def _hit(self, node: ast.AST, msg: str) -> None:
        self.hits.append(f"{self.name}:{getattr(node, 'lineno', '?')}: {msg}")

    def _annotation(self, node: ast.AST | None) -> None:
        if node is not None:
            self._in_annotation += 1
            self.visit(node)
            self._in_annotation -= 1

    def visit_arg(self, node: ast.arg) -> None:
        self._annotation(node.annotation)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        for d in node.decorator_list:
            self.visit(d)
        self.visit(node.args)
        self._annotation(node.returns)
        for stmt in node.body:
            self.visit(stmt)

    visit_AsyncFunctionDef = visit_FunctionDef

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        self._annotation(node.annotation)
        if node.value is not None:
            self.visit(node.value)

    def visit_BinOp(self, node: ast.BinOp) -> None:
        if (not self._in_annotation and isinstance(node.op, ast.BitOr)
                and _looks_like_type(node.left) and _looks_like_type(node.right)):
            self._hit(node, f"runtime type union `{ast.unparse(node)[:60]}` needs 3.10; use typing.Union")
            return  # the nested `|` operands are the same union
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module == "typing":
            for a in node.names:
                if a.name in NEW_TYPING:
                    self._hit(node, f"`from typing import {a.name}` needs 3.10+")
        if node.module in NEW_MODULES:
            self._hit(node, f"module {node.module} needs 3.11+")

    def visit_Import(self, node: ast.Import) -> None:
        for a in node.names:
            if a.name in NEW_MODULES:
                self._hit(node, f"module {a.name} needs 3.11+")

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if ast.unparse(node) in NEW_ATTRS:
            self._hit(node, f"{ast.unparse(node)} needs 3.11+")
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        func = ast.unparse(node.func)
        if func in NEW_CALLS:
            self._hit(node, f"{func}() needs 3.10+")
        if func == "zip" and any(k.arg == "strict" for k in node.keywords):
            self._hit(node, "zip(strict=) needs 3.10+")
        if func.endswith(".bit_count"):
            self._hit(node, "int.bit_count() needs 3.10+")
        self.generic_visit(node)


def _check(path: Path, root: Path = ROOT) -> list[str]:
    name = path.relative_to(root).as_posix()
    src = path.read_text(encoding="utf-8")
    hits = []
    try:
        # feature_version rejects newer *syntax* (match, except*, parenthesised
        # context managers) even when the running interpreter accepts it.
        tree = ast.parse(src, filename=name, feature_version=(3, 9))
    except SyntaxError as e:
        return [f"{name}:{e.lineno}: syntax needs a newer Python: {e.msg}"]
    if "from __future__ import annotations" not in src:
        hits.append(f"{name}: missing `from __future__ import annotations` "
                    "(3.9 evaluates annotations like `str | None` without it)")
    finder = _Finder(name)
    finder.visit(tree)
    return hits + finder.hits


def test_sources_found():
    names = {p.name for p in _project_sources()}
    assert {"beatport.py", "client_interface.py", "dt_label", "dt_server",
            "conftest.py"} <= names


def test_no_python_310_constructs():
    hits = [h for p in _project_sources() for h in _check(p)]
    assert not hits, "Python 3.9 incompatibilities:\n" + "\n".join(hits)


@pytest.mark.parametrize("src, expected", [
    ("from __future__ import annotations\nX = int | None\n", "runtime type union"),
    ("from __future__ import annotations\nfrom typing import TypeAlias\n", "TypeAlias"),
    ("def f(x: str | None): pass\n", "missing `from __future__"),
    ("from __future__ import annotations\nmatch x:\n    case 1: pass\n", "syntax"),
    ("from __future__ import annotations\nzip(a, b, strict=True)\n", "zip(strict=)"),
    ("from __future__ import annotations\nimport tomllib\n", "tomllib"),
    ("from __future__ import annotations\nimport hashlib\nhashlib.file_digest(f, 'sha256')\n", "file_digest"),
])
def test_checker_catches(tmp_path, src, expected):
    """The checker itself must flag each construct it claims to."""
    p = tmp_path / "mod.py"
    p.write_text(src)
    hits = _check(p, tmp_path)
    assert any(expected in h for h in hits), hits


@pytest.mark.parametrize("src", [
    # annotations are never evaluated under the __future__ import
    "from __future__ import annotations\ndef f(x: str | None) -> int | None: pass\n",
    "from __future__ import annotations\ny: dict[str, int] | None = None\n",
    # integer flags, not types
    "from __future__ import annotations\nimport os\nflags = os.O_WRONLY | os.O_CREAT\n",
    "from __future__ import annotations\nm = a | b\n",
    "from __future__ import annotations\nfrom typing import Union\nX = Union[int, None]\n",
])
def test_checker_allows(tmp_path, src):
    p = tmp_path / "mod.py"
    p.write_text(src)
    assert _check(p, tmp_path) == []
