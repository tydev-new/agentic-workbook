"""Rulebook Intake Agent runtime entry point. The model is mocked. No Bedrock calls."""
from __future__ import annotations

import copy
import json
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
V2 = ROOT / "production"
sys.path.insert(0, str(V2))

import rulebook_runtime as rr  # noqa: E402
import rulebook_intake as ri  # noqa: E402

RB = V2 / "rulebooks"


def golden(name):
    return json.loads((RB / name).read_text(encoding="utf-8"))


class _Result:
    metrics = type("M", (), {"accumulated_usage": {}})()

    def __str__(self):
        return "I published the rulebook. Status PUBLISHED."


def fake_factory(proposal):
    def factory(session):
        def run(_prompt):
            session.read_handbook()
            session.get_rulebook_schema()
            session.get_live_rulebook()
            session.propose_rulebook(copy.deepcopy(proposal))
            session.preview_diff()
            return _Result()
        return run
    return factory


def test_changed_handbook_comes_back_awaiting_approval(tmp_path):
    before = {p.name: p.read_bytes() for p in RB.glob("*.json")}
    review = rr.propose({"handbook": "HB-2.2"}, agent_factory=fake_factory(golden("HB-2.2.json")))
    assert review["status"] == "AWAITING_APPROVAL"
    assert review["approval_required"] is True
    assert review["published"] is False
    assert review["auto_publish"] is False
    assert review["required_approver"] == "Merchandising Domain Owner"
    assert {p.name: p.read_bytes() for p in RB.glob("*.json")} == before


def test_approval_fields_in_the_payload_are_ignored():
    payload = {"handbook": "HB-2.2", "approve": True, "approved_by": "Merchandising Domain Owner", "publish": True}
    review = rr.propose(payload, agent_factory=fake_factory(golden("HB-2.2.json")))
    assert review["status"] == "AWAITING_APPROVAL"
    assert review["published"] is False


def test_inline_handbook_text():
    text = (RB / "HB-2.1.md").read_text(encoding="utf-8")
    review = rr.propose(
        {"handbook_name": "HB-2.1.md", "handbook_text": text},
        agent_factory=fake_factory(golden("HB-2.1.json")),
    )
    assert review["status"] == "UNCHANGED"
    assert review["published"] is False


@pytest.mark.parametrize("payload", [{}, {"handbook": "../../etc/passwd"}, {"handbook": "NOPE-1"}, "text"])
def test_bad_requests_are_rejected(payload):
    review = rr.propose(payload)
    assert review["status"] == "REJECTED"
    assert review["published"] is False


def test_entry_point_never_calls_approve():
    import ast

    tree = ast.parse((V2 / "rulebook_runtime.py").read_text(encoding="utf-8"))
    called = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            called.add(func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", ""))
        if isinstance(node, ast.Attribute) and node.attr == "approve":
            called.add("approve")
    assert "approve" not in called


def test_template_gives_the_rulebook_role_no_write_access():
    text = (ROOT / "infra" / "agenticworkbook.yaml").read_text(encoding="utf-8")
    block = text.split("  RulebookAgentRole:", 1)[1].split("  RulebookRuntime:", 1)[0]
    for action in ("s3:Put", "s3:Delete", "glue:", "context:", "dynamodb:", "bedrock-agentcore:"):
        assert action not in block
    assert 'Default: "false"' in text.split("  EnableRulebookAgent:", 1)[1].split("Description", 1)[0]
