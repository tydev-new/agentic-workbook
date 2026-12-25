"""Optional Jev router tests. HTTP is mocked. No live network calls."""

from __future__ import annotations

import json

import pytest

from agent.jev_router import apply_policy, decide_path, jev_enabled, should_stop_out_of_scope
from agent.main import handle_request
from agent.path_router import route_path
from agent.interpret import MockInterpreter


def _answers(choice="plain_code", confidence=0.95, oos=0.05, negation=0.04):
    return {
        "answers": {
            "path": {"type": "choice", "choice": choice, "confidence": confidence},
            "has_out_of_scope": {"type": "noul", "noul": oos},
            "has_negation": {"type": "noul", "noul": negation},
        },
        "usage": {"cost": 0.00002},
    }


@pytest.fixture
def flag_on(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_LOOP", "1")
    monkeypatch.setenv("EXECUTION_MODE", "local")
    monkeypatch.setenv("DEMAND_LOG_PATH", str(tmp_path / "demand.jsonl"))
    monkeypatch.delenv("JEV_ROUTER_ENABLED", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)


def test_jev_stays_off_without_the_flag_or_the_key(monkeypatch):
    monkeypatch.delenv("JEV_ROUTER_ENABLED", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-not-real")
    assert jev_enabled() is False
    monkeypatch.setenv("JEV_ROUTER_ENABLED", "1")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert jev_enabled() is False
    decision, telemetry = decide_path("Blueberry Bash sales lift")
    assert telemetry is None
    assert decision.path == route_path("Blueberry Bash sales lift").path == "plain_code"


def test_default_off_matches_the_deterministic_router(flag_on):
    result = handle_request({"prompt": "Blueberry Bash sales lift", "role": "merchandising_analyst"}, None)
    assert result["decision"] == "ANSWER"
    assert result["trace"]["path"] == "plain_code"
    assert "jev_latency_ms" not in result["trace"]
    casual = handle_request(
        {"prompt": "How did the Blueberry Bash promo perform?", "role": "merchandising_analyst"},
        MockInterpreter(),
    )
    assert casual["trace"]["path"] == "single_model"
    assert "jev_has_out_of_scope" not in casual["trace"]


def test_plain_code_gate_requires_confidence_and_low_noul_scores():
    clean = apply_policy(
        "Blueberry Bash sales lift",
        [],
        {
            "path_choice": "plain_code",
            "path_confidence": 0.95,
            "has_out_of_scope": 0.05,
            "has_negation": 0.04,
        },
    )
    assert clean.path == "plain_code"
    assert clean.promo_id == "PR-2602"
    assert clean.metric == "sales_lift"

    low_confidence = apply_policy(
        "Blueberry Bash sales lift",
        [],
        {
            "path_choice": "plain_code",
            "path_confidence": 0.80,
            "has_out_of_scope": 0.05,
            "has_negation": 0.04,
        },
    )
    assert low_confidence.path == "single_model"

    high_oos = apply_policy(
        "Blueberry Bash sales lift",
        [],
        {
            "path_choice": "plain_code",
            "path_confidence": 0.99,
            "has_out_of_scope": 0.40,
            "has_negation": 0.04,
        },
    )
    assert high_oos.path == "single_model"

    negated = apply_policy(
        "Blueberry Bash sales lift",
        [],
        {
            "path_choice": "plain_code",
            "path_confidence": 0.99,
            "has_out_of_scope": 0.05,
            "has_negation": 0.70,
        },
    )
    assert negated.path == "full_loop"


def test_enabled_router_uses_one_mocked_decisions_call(flag_on, monkeypatch):
    monkeypatch.setenv("JEV_ROUTER_ENABLED", "true")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-not-real")
    calls = []

    def transport(url, key, payload, timeout):
        calls.append({"url": url, "key": key, "payload": payload, "timeout": timeout})
        return _answers()

    monkeypatch.setattr("agent.jev_router._post", transport)
    result = handle_request({"prompt": "Blueberry Bash sales lift", "role": "merchandising_analyst"}, None)
    assert len(calls) == 1
    assert calls[0]["url"].endswith("/decisions")
    assert calls[0]["payload"]["model"] == "typesafe/jev-1.16"
    assert calls[0]["payload"]["state"]["prompt"] == "Blueberry Bash sales lift"
    assert set(calls[0]["payload"]["questions"]) == {"path", "has_out_of_scope", "has_negation"}
    assert result["decision"] == "ANSWER"
    assert result["trace"]["path"] == "plain_code"
    assert result["trace"]["jev_path_confidence"] == 0.95
    assert result["trace"]["jev_has_out_of_scope"] == 0.05
    assert result["trace"]["jev_cost_usd"] == 0.00002
    assert "test-key-not-real" not in json.dumps(result)


def test_out_of_scope_gate_blocks_an_answer_but_keeps_role_denials(flag_on, monkeypatch):
    monkeypatch.setenv("JEV_ROUTER_ENABLED", "yes")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-not-real")

    def high_oos(url, key, payload, timeout):
        del url, key, payload, timeout
        return _answers(choice="single_model", confidence=0.91, oos=0.94, negation=0.02)

    monkeypatch.setattr("agent.jev_router._post", high_oos)
    blocked = handle_request(
        {
            "prompt": "Blueberry Bash sales lift. Also what is the weather in Seattle?",
            "role": "merchandising_analyst",
        },
        MockInterpreter(),
    )
    assert blocked["decision"] == "STOP"
    assert blocked["reason"] == "jev_out_of_scope_gate"
    assert "outside the approved rulebook" in blocked["message"]
    assert blocked["preview"] is None
    assert blocked["writes"] == []
    assert "percent" not in blocked["message"]

    denied = handle_request(
        {"prompt": "Blueberry Bash sales lift", "role": "store_ops"},
        MockInterpreter(),
    )
    assert denied["decision"] == "DENIED"
    assert denied["reason"] == "denied"
    assert denied["writes"] == []

    def low_oos(url, key, payload, timeout):
        del url, key, payload, timeout
        return _answers(choice="plain_code", confidence=0.96, oos=0.10, negation=0.03)

    monkeypatch.setattr("agent.jev_router._post", low_oos)
    allowed = handle_request({"prompt": "Blueberry Bash sales lift", "role": "merchandising_analyst"}, None)
    assert allowed["decision"] == "ANSWER"
    assert allowed["reason"] == "verified"
    assert should_stop_out_of_scope({"has_out_of_scope": 0.10}) is False
    assert should_stop_out_of_scope({"has_out_of_scope": 0.90}) is True


def test_http_error_fails_safe_to_single_model_without_leaking_the_key(flag_on, monkeypatch):
    monkeypatch.setenv("JEV_ROUTER_ENABLED", "1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-not-real")

    def boom(url, key, payload, timeout):
        del url, payload, timeout
        raise TimeoutError("upstream timed out for " + key)

    monkeypatch.setattr("agent.jev_router._post", boom)
    decision, telemetry = decide_path("Blueberry Bash sales lift")
    assert decision.path == "single_model"
    assert telemetry["error"] is True
    result = handle_request(
        {"prompt": "How did the Blueberry Bash promo perform?", "role": "merchandising_analyst"},
        MockInterpreter(),
    )
    assert result["trace"]["path"] == "single_model"
    assert result["decision"] == "ANSWER"
    blob = json.dumps(result) + json.dumps(telemetry)
    assert "test-key-not-real" not in blob
