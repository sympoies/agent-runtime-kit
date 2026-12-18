#!/usr/bin/env python3
"""Guard the topic-radar Python floor declared in its SKILL.md prerequisites.

Issue #518: `from datetime import UTC` (added in Python 3.11) broke the skill
on hosts whose `python3` resolves to the macOS system 3.9 interpreter. The
canonical gate runs on a resolved 3.11+ interpreter, so the import failure was
invisible there. These checks parse the source instead of importing it, so
they fail on any stdlib name or syntax newer than the declared 3.9 floor
regardless of the interpreter running the gate.
"""
from __future__ import annotations

import ast
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
TOPIC_RADAR_PATH = REPO_ROOT / "core/skills/reporting/topic-radar/bin/topic_radar.py"

FLOOR = "Python 3.9"

# Stdlib names newer than the declared floor, as (module, name) pairs mapped to
# the version that introduced them. They are matched against
# `from <module> import <name>` bindings and against `<module>.<name>`
# attribute access through a module imported by its root name.
NEWER_STDLIB_NAMES = {
    ("types", "UnionType"): "Python 3.10",
    ("typing", "ParamSpec"): "Python 3.10",
    ("typing", "TypeAlias"): "Python 3.10",
    ("typing", "TypeGuard"): "Python 3.10",
    ("contextlib", "chdir"): "Python 3.11",
    ("datetime", "UTC"): "Python 3.11",
    ("enum", "ReprEnum"): "Python 3.11",
    ("enum", "StrEnum"): "Python 3.11",
    ("hashlib", "file_digest"): "Python 3.11",
    ("typing", "Self"): "Python 3.11",
}

# Whole stdlib modules newer than the declared floor.
NEWER_STDLIB_MODULES = {
    "tomllib": "Python 3.11",
}


def _module_roots(tree: ast.AST) -> dict[str, str]:
    """Map names bound by `import ...` statements to their module roots."""
    roots: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                roots[alias.asname or root] = root
    return roots


def _attribute_chain(node: ast.Attribute) -> tuple[str, str] | None:
    """Return (root name, final attribute) for a dotted attribute chain."""
    value: ast.expr = node
    attr = node.attr
    while isinstance(value, ast.Attribute):
        value = value.value
    if isinstance(value, ast.Name):
        return value.id, attr
    return None


class TopicRadarPythonFloorTest(unittest.TestCase):
    def test_source_uses_no_syntax_newer_than_floor(self) -> None:
        source = TOPIC_RADAR_PATH.read_text(encoding="utf-8")
        try:
            ast.parse(source, filename=str(TOPIC_RADAR_PATH), feature_version=(3, 9))
        except SyntaxError as exc:
            self.fail(
                f"topic_radar.py uses syntax newer than the {FLOOR} floor "
                f"at line {exc.lineno}: {exc.msg}"
            )

    def test_source_imports_no_stdlib_names_newer_than_floor(self) -> None:
        source = TOPIC_RADAR_PATH.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(TOPIC_RADAR_PATH))
        module_roots = _module_roots(tree)
        violations: list[str] = []

        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level or not node.module:
                    continue
                root = node.module.split(".", 1)[0]
                if root in NEWER_STDLIB_MODULES:
                    violations.append(
                        f"line {node.lineno}: `from {node.module} import ...` "
                        f"requires {NEWER_STDLIB_MODULES[root]}"
                    )
                for alias in node.names:
                    pair = (node.module, alias.name)
                    if pair in NEWER_STDLIB_NAMES:
                        violations.append(
                            f"line {node.lineno}: `from {node.module} import "
                            f"{alias.name}` requires {NEWER_STDLIB_NAMES[pair]}"
                        )
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    root = alias.name.split(".", 1)[0]
                    if root in NEWER_STDLIB_MODULES:
                        violations.append(
                            f"line {node.lineno}: `import {alias.name}` "
                            f"requires {NEWER_STDLIB_MODULES[root]}"
                        )
            elif isinstance(node, ast.Attribute):
                chain = _attribute_chain(node)
                if chain is None:
                    continue
                root, attr = chain
                module_root = module_roots.get(root)
                if module_root is None:
                    continue
                pair = (module_root, attr)
                if pair in NEWER_STDLIB_NAMES:
                    violations.append(
                        f"line {node.lineno}: `{root}.{attr}` requires "
                        f"{NEWER_STDLIB_NAMES[pair]}"
                    )

        self.assertEqual(
            violations,
            [],
            "topic_radar.py uses stdlib names newer than the declared "
            f"{FLOOR} floor; use 3.9-compatible equivalents, or raise the "
            "declared floor and this guard together",
        )


if __name__ == "__main__":
    unittest.main()