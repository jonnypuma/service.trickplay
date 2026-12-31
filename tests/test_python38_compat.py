"""Kodi 19 to 21 on Windows ship Python 3.8: every module must load there."""

from __future__ import annotations

import ast
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MODULES = sorted(path.stem for path in ROOT.glob("*.py"))

# Python 3.8 cannot subscript the classes in collections.abc (Callable[...]); newer
# versions can. Taking that ability away gives the same error as on 3.8.
_IMPORT_LIKE_PYTHON_38 = """
import collections.abc, importlib, sys, traceback
sys.path[:0] = [{root!r}, {tests!r}]
from kodi_test_stubs import install_kodi_stubs
install_kodi_stubs()
for name in collections.abc.__all__:
    cls = getattr(collections.abc, name)
    if "__class_getitem__" in vars(cls):
        del cls.__class_getitem__
failed = []
for name in {modules!r}:
    try:
        importlib.import_module(name)
    except TypeError as exc:
        failed.append(name + ": " + str(exc))
print("\\n".join(failed))
"""


def _drop_annotations(tree: ast.AST) -> None:
    """Annotations are never evaluated: all modules have the __future__ import."""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            node.returns = None
            args = node.args
            for arg in [*args.posonlyargs, *args.args, *args.kwonlyargs, args.vararg, args.kwarg]:
                if arg is not None:
                    arg.annotation = None
        elif isinstance(node, ast.AnnAssign):
            node.annotation = ast.Constant(None)


class Python38Tests(unittest.TestCase):
    def test_every_module_loads_without_subscriptable_abc_classes(self) -> None:
        code = _IMPORT_LIKE_PYTHON_38.format(
            root=str(ROOT), tests=str(ROOT / "tests"), modules=MODULES
        )
        done = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True, timeout=120
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(done.stdout.strip(), "")

    def test_syntax_and_type_aliases_work_on_python_38(self) -> None:
        for name in MODULES:
            source = (ROOT / f"{name}.py").read_text(encoding="utf-8")
            with self.subTest(module=name):
                tree = ast.parse(source, feature_version=(3, 8))
                self.assertIn("from __future__ import annotations", source)
                _drop_annotations(tree)
                newer = {"list", "dict", "tuple", "set", "frozenset", "type"}
                for node in ast.walk(tree):
                    if isinstance(node, ast.ImportFrom) and node.module in (
                        "collections",
                        "collections.abc",
                    ):
                        newer.update(alias.asname or alias.name for alias in node.names)
                found = [
                    node.lineno
                    for node in ast.walk(tree)
                    if isinstance(node, ast.Subscript)
                    and isinstance(node.value, ast.Name)
                    and node.value.id in newer
                ]
                self.assertEqual(found, [])


if __name__ == "__main__":
    unittest.main()
