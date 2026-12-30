"""Policy Check Script.

Every official answer passes through role, freshness, required-input,
reconciliation, and refusal checks. The model cannot skip them.
The V1 AWS Context path uses agent.v1_engine, which owns those checks.
"""

from __future__ import annotations


def official_answer_allowed(result: dict | None) -> bool:
    """True only when code published an official preview."""
    if not isinstance(result, dict):
        return False
    if result.get("decision") != "ANSWER":
        return False
    if not result.get("preview") or not result.get("writes"):
        return False
    return True


def refusal_kept(result: dict | None) -> bool:
    """ASK, STOP, DENIED, and EXPLORATORY never carry a write plan."""
    if not isinstance(result, dict):
        return False
    if result.get("decision") == "ANSWER":
        return official_answer_allowed(result)
    return not result.get("writes") and result.get("preview") is None


def outcome_name(result: dict | None) -> str:
    """Map the backward compatible decision field to the V1 outcome name."""
    if not isinstance(result, dict):
        return ""
    if result.get("outcome"):
        return str(result["outcome"])
    mapping = {
        "ANSWER": "official",
        "EXPLORATORY": "exploratory",
        "ASK": "ask",
        "STOP": "stop",
        "DENIED": "denied",
    }
    return mapping.get(str(result.get("decision") or ""), "")
