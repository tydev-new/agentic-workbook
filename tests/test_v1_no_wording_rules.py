"""Fail if V1 code matches question or history text with regex, word lists, or substrings.

The one named exception is an exact catalog name or id lookup, and that lookup
may only cause a clarification.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FILES = sorted((ROOT / "agent").glob("v1_*.py"))
TEXT_NAMES = {"prompt", "question", "history", "history_text", "latest", "user_text"}
MATCH_CALLS = {"search", "match", "findall", "fullmatch", "finditer"}
EXCEPTION = "exact_named_items"


def _names(node: ast.AST) -> set[str]:
    found = set()
    for child in ast.walk(node):
        if isinstance(child, ast.Name):
            found.add(child.id)
        elif isinstance(child, ast.Attribute):
            found.add(child.attr)
    return found


def _function_name(stack: list[ast.AST]) -> str:
    for node in reversed(stack):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            return node.name
    return ""


def violations(path: Path) -> list[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []

    class Visitor(ast.NodeVisitor):
        def __init__(self):
            self.stack = []

        def generic_visit(self, node):
            self.stack.append(node)
            super().generic_visit(node)
            self.stack.pop()

        def visit_Call(self, node):
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if name in MATCH_CALLS or name in {"compile_patterns", "_first_match"}:
                args = list(node.args)
                if any(_names(arg) & TEXT_NAMES for arg in args):
                    if _function_name(self.stack) != EXCEPTION:
                        found.append(f"{path.name}:{node.lineno} {name} on question or history text")
            self.generic_visit(node)

        def visit_Compare(self, node):
            if any(isinstance(op, ast.In) for op in node.ops):
                names = _names(node)
                if names & TEXT_NAMES and _function_name(self.stack) != EXCEPTION:
                    found.append(f"{path.name}:{node.lineno} substring check on question or history text")
            self.generic_visit(node)

    Visitor().visit(tree)
    return found


def test_v1_code_does_not_match_question_or_history_wording():
    problems = []
    for path in FILES:
        problems.extend(violations(path))
    assert problems == [], problems


def test_exact_catalog_lookup_is_not_used_to_choose_an_answer():
    engine = (ROOT / "agent" / "v1_engine.py").read_text(encoding="utf-8")
    assert "exact_named_items(" not in engine
    assert "exact_named_metrics(" not in engine
