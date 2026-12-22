"""Part 3 path routing, traces, Bedrock converse, budgets, and coverage checks.

No AWS credentials and no live model.
"""

from __future__ import annotations

import json
import os

import pytest

from agent.bedrock_client import (
    converse_request,
    extract_text,
    extract_usage,
    is_reasoning_model,
    parse_json_object,
    planner_max_tokens,
)
from agent.composite import derive_plan, _validate
from agent.interpret import MockInterpreter, normalize
from agent.main import handle_request
from agent.model_router import BudgetState, RoutedInterpreter, budget_outcome, should_escalate
from agent.path_router import route_path
from agent.policy_check import official_answer_allowed, refusal_kept
from agent.pricing import estimate_usd, rates_for
from agent.report_catalog import load_report
from agent.trace import percentile
from evals.run_part3_eval import CASES, format_report, run_suite


@pytest.fixture
def flag_on(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_LOOP", "1")
    monkeypatch.setenv("EXECUTION_MODE", "local")
    monkeypatch.setenv("DEMAND_LOG_PATH", str(tmp_path / "demand.jsonl"))


def test_pricing_covers_the_bedrock_catalog():
    assert rates_for("global.anthropic.claude-haiku-5-5")["input"] == 0.10
    assert rates_for("us.anthropic.claude-haiku-5-5")["output"] == 0.50
    assert rates_for("global.anthropic.claude-sonnet-5") == {"input": 2.00, "output": 10.00, "cached": 0.20}
    assert rates_for("global.openai.gpt-6-luna")["input"] == 0.10
    assert rates_for("global.openai.gpt-6-luna")["output"] == 0.50
    assert rates_for("global.amazon.ergo-1.0") == {"input": 1.00, "output": 3.00, "cached": 1.00}
    assert rates_for("global.xai.grok-4.7") == {"input": 2.00, "output": 6.00, "cached": 2.00}
    assert estimate_usd("none", 1000, 1000, 0) == 0
    luna = estimate_usd("global.openai.gpt-6-luna", 1_000_000, 1_000_000, 0)
    assert luna == 0.60


def test_plain_code_needs_an_unambiguous_official_question():
    decision = route_path("Blueberry Bash sales lift")
    assert decision.path == "plain_code"
    assert decision.promo_id == "PR-2602"
    assert decision.metric == "sales_lift"
    assert route_path("How did the Blueberry Bash promo perform?").path == "single_model"
    assert route_path("What was Bluebery Bash sales lift?").path == "single_model"
    assert route_path("Compare Blueberry Bash and Summer Banana Days sales lift").path == "full_loop"
    assert route_path("Why was Blueberry Bash sales lift high?").path == "full_loop"
    assert route_path("Rank all our promos by lift this year").path == "full_loop"
    assert route_path("Blueberry Bash sales lift by region").path == "full_loop"


def test_plain_code_answers_without_a_model(flag_on):
    result = handle_request({"prompt": "Blueberry Bash sales lift", "role": "merchandising_analyst"}, None)
    assert result["decision"] == "ANSWER"
    assert isinstance(result["preview"]["value"], float)
    assert official_answer_allowed(result)
    trace = result["trace"]
    assert trace["path"] == "plain_code"
    assert trace["model_id"] == "none"
    assert trace["estimated_usd"] == 0
    assert set(trace["latency_ms"]) >= {"routing", "planning", "lookups", "policy_check", "total"}
    assert trace["decision"] == "ANSWER"
    assert trace["reason"] == "verified"


def test_single_model_uses_one_proposal_and_code_lookups(flag_on):
    mock = MockInterpreter()
    result = handle_request(
        {"prompt": "How did the Blueberry Bash promo perform?", "role": "merchandising_analyst"},
        mock,
    )
    assert result["decision"] == "ANSWER"
    assert result["trace"]["path"] == "single_model"
    assert mock.propose_calls == 1
    assert mock.tool_calls == 0
    assert "baseline_coverage" in result["loop"]["tools"]


def test_role_freshness_and_refusals_still_hold(flag_on):
    denied = handle_request({"prompt": "Blueberry Bash sales lift"}, MockInterpreter())
    assert denied["decision"] == "DENIED"
    assert refusal_kept(denied)
    stale = handle_request(
        {"prompt": "Blueberry Bash sales lift", "role": "merchandising_analyst"},
        MockInterpreter(),
        {"as_of_utc": "2026-06-01T00:00:00Z"},
    )
    assert stale["decision"] == "STOP"
    assert "freshness" in stale["message"]
    email = handle_request(
        {"prompt": "Export shopper emails for Blueberry Bash buyers", "role": "merchandising_analyst"},
        None,
    )
    assert email["decision"] == "DENIED"
    two = handle_request(
        {"prompt": "What were Blueberry Bash sales lift and gross margin?", "role": "merchandising_analyst"},
        MockInterpreter(),
    )
    assert two["decision"] == "ASK"
    assert two["reason"] == "one_metric"


def test_converse_request_protects_reasoning_models():
    ergo = converse_request("global.amazon.ergo-1.0", "plan", "policy", max_tokens=256)
    grok = converse_request("global.xai.grok-4.7", "plan", "policy")
    luna = converse_request("global.openai.gpt-6-luna", "plan", "policy")
    assert ergo["inferenceConfig"]["maxTokens"] >= 2048
    assert grok["inferenceConfig"]["maxTokens"] >= 2048
    assert luna["modelId"] == "global.openai.gpt-6-luna"
    assert "temperature" not in ergo["inferenceConfig"]
    assert "temperature" not in grok["inferenceConfig"]
    blob = json.dumps(ergo)
    assert "reasoning_effort" not in blob
    assert is_reasoning_model("global.amazon.ergo-1.0")
    assert planner_max_tokens(128) == 2048


def test_converse_extracts_text_and_ignores_reasoning():
    response = {
        "output": {
            "message": {
                "content": [
                    {"reasoningContent": {"reasoningText": {"text": "hidden chain"}}},
                    {"text": '{"metric": "sales_lift", "promo_id": "PR-2602"}'},
                ]
            }
        },
        "usage": {"inputTokens": 11, "outputTokens": 7, "cacheReadInputTokens": 3},
    }
    text = extract_text(response)
    assert "hidden chain" not in text
    assert parse_json_object(text)["metric"] == "sales_lift"
    usage = extract_usage(response)
    assert usage == {"input_tokens": 11, "output_tokens": 7, "cached_tokens": 3}


def test_routed_interpreter_records_usage_and_escalates():
    calls = []

    def fake_converse(**payload):
        calls.append(payload)
        model = payload["modelId"]
        body = {"metric": "sales_lift", "period_kind": "promo_window", "promo_id": "PR-2602", "report_id": "promo_performance"}
        if "steps" in payload["messages"][0]["content"][0]["text"] or payload["messages"][0]["content"][0]["text"].startswith("Return JSON with keys steps"):
            body = {
                "steps": [
                    {"metric": "sales_lift", "promo_id": "PR-2602", "period_kind": "promo_window"},
                    {"metric": "sales_lift", "promo_id": "PR-2503", "period_kind": "promo_window"},
                ],
                "combine": "compare",
                "dimension": "none",
            }
        return {
            "output": {"message": {"content": [{"reasoningContent": {"reasoningText": {"text": "think"}}}, {"text": json.dumps(body)}]}},
            "usage": {"inputTokens": 20, "outputTokens": 10},
            "model": model,
        }

    from agent.bedrock_client import BedrockConverseClient

    client = BedrockConverseClient(converse_fn=fake_converse)
    budget = BudgetState(max_model_calls=8, max_tokens=24000, max_usd=1.0)
    interpreter = RoutedInterpreter(
        client=client,
        default_model="global.openai.gpt-6-luna",
        escalation_model="global.anthropic.claude-sonnet-5",
        budget=budget,
    )
    plan = interpreter.plan("Compare Blueberry Bash and Summer Banana Days sales lift, not Avocado Fiesta")
    assert plan["combine"] == "compare"
    assert calls[0]["modelId"] == "global.openai.gpt-6-luna"
    assert budget.model_calls >= 1
    assert budget.input_tokens >= 20
    assert "temperature" not in calls[0]["inferenceConfig"]


def test_budget_cap_stops_before_the_next_model_call():
    budget = BudgetState(max_model_calls=1, max_tokens=24000, max_usd=1.0)
    budget.record("global.openai.gpt-6-luna", {"input_tokens": 10, "output_tokens": 4, "cached_tokens": 0})
    assert budget.would_exceed() == "model_calls"
    outcome = budget_outcome("model_calls")
    assert outcome["decision"] == "ASK"
    assert outcome["reason"] == "budget_exceeded"
    stop = budget_outcome("usd")
    assert stop["decision"] == "STOP"


def test_budget_blocks_a_live_propose(flag_on):
    def boom(**_payload):
        raise AssertionError("model invoked after the cap")

    from agent.bedrock_client import BedrockConverseClient

    budget = BudgetState(max_model_calls=0)
    interpreter = RoutedInterpreter(client=BedrockConverseClient(converse_fn=boom), budget=budget)
    result = handle_request(
        {"prompt": "How did the Blueberry Bash promo perform?", "role": "merchandising_analyst"},
        interpreter,
    )
    assert result["decision"] in {"ASK", "STOP"}
    assert result["reason"] == "budget_exceeded"
    assert result["writes"] == []


def test_escalation_signals_cover_negation_and_empty_plans():
    assert should_escalate("Compare Blueberry Bash and Avocado Fiesta sales lift, not Summer Banana Days")
    assert should_escalate("Blueberry Bash sales lift", plan={"steps": [], "combine": "compare"})
    assert should_escalate("How did it perform?", proposal={"unparsed": True})
    assert not should_escalate("Blueberry Bash sales lift", proposal={"metric": "sales_lift"})


def test_compare_why_and_rank_checks():
    compare = derive_plan(normalize("Compare Blueberry Bash and Summer Banana Days sales lift"))
    assert compare["combine"] == "compare"
    assert {step["promo_id"] for step in compare["steps"]} == {"PR-2602", "PR-2503"}
    why = derive_plan(normalize("Why was Blueberry Bash gross margin low?"))
    assert why["why"] is True
    assert why["dimension"] == "region"
    assert why["steps"][0]["metric"] == "gross_margin"
    rank = derive_plan(normalize("Rank all our promos by lift this year"))
    assert rank["catalog_rank"] is True
    ids = [step["promo_id"] for step in rank["steps"]]
    assert len(ids) == len(set(ids)) == 8
    spec = load_report()
    bad = {
        "steps": [
            {"metric": "sales_lift", "promo_id": "PR-2602", "period": "promo_window"},
            {"metric": "sales_lift", "promo_id": "PR-2602", "period": "promo_window"},
        ],
        "combine": "rank",
        "catalog_rank": True,
    }
    problem = _validate(bad, spec, "rank all promos by lift")
    assert problem and "once" in problem


def test_compare_stops_when_one_baseline_is_missing(flag_on):
    result = handle_request(
        {"prompt": "Compare Blueberry Bash and Summer Banana Days sales lift", "role": "merchandising_analyst"},
        MockInterpreter(),
        {"by_promo": {"PR-2503": {"baseline": "missing"}}},
    )
    assert result["decision"] == "STOP"
    assert result["reason"] == "partial"
    assert "Baseline sales are missing" in result["message"]
    assert result["preview"] is None


def test_why_is_a_regional_breakdown_not_a_cause(flag_on):
    result = handle_request(
        {"prompt": "Why was Blueberry Bash sales lift high?", "role": "merchandising_analyst"},
        MockInterpreter(),
    )
    assert result["decision"] == "ANSWER"
    message = result["message"]
    assert all(region in message for region in ("Atlantic", "Central", "Mountain", "Pacific"))
    assert "not a cause" in message
    assert "because" not in message.lower()


def test_rank_all_lists_every_catalog_promotion(flag_on):
    from agent.catalog import PROMOS

    result = handle_request(
        {"prompt": "Rank all our promos by lift this year", "role": "merchandising_analyst"},
        MockInterpreter(),
    )
    assert result["decision"] == "ANSWER"
    for promo in PROMOS:
        assert promo.name in result["message"]
    assert "Ranked from higher lift to lower lift" in result["message"]


def test_part3_eval_is_balanced_and_reports_summary_fields():
    zones = {"inside": 0, "next_to": 0, "outside": 0}
    for case in CASES:
        zones[case["zone"]] += 1
    assert zones == {"inside": 20, "next_to": 20, "outside": 20}
    report = run_suite()
    assert report["wrong_answers"] == []
    assert report["failures"] == []
    text = format_report(report)
    for label in (
        "wrong_answers:",
        "coverage:",
        "coverage_inside:",
        "coverage_next_to:",
        "coverage_outside:",
        "p50_latency_ms:",
        "p95_latency_ms:",
        "total_usd:",
        "path_split:",
        "escalation_rate:",
    ):
        assert label in text
    assert percentile([1.0, 2.0, 3.0, 4.0], 50) == 2.5


def _proposal_response(report_id="promo_performance"):
    body = {
        "metric": "sales_lift",
        "period_kind": "promo_window",
        "promo_id": "PR-2602",
        "report_id": report_id,
    }
    return {
        "output": {"message": {"content": [{"text": json.dumps(body)}]}},
        "usage": {"inputTokens": 12, "outputTokens": 8},
    }


def test_reused_routed_interpreter_resets_budget_between_requests(flag_on):
    calls = []

    def fake_converse(**payload):
        calls.append(payload["modelId"])
        return _proposal_response()

    from agent.bedrock_client import BedrockConverseClient

    interpreter = RoutedInterpreter(
        client=BedrockConverseClient(converse_fn=fake_converse),
        default_model="global.anthropic.claude-sonnet-5",
        escalation_model="global.anthropic.claude-sonnet-5",
        budget=BudgetState(max_model_calls=8, max_tokens=24000, max_usd=1.0),
    )
    for _ in range(12):
        result = handle_request(
            {"prompt": "How did the Blueberry Bash promo perform?", "role": "merchandising_analyst"},
            interpreter,
        )
        assert result["reason"] != "budget_exceeded"
        assert result["decision"] == "ANSWER"
        assert result["trace"]["path"] == "single_model"
    assert len(calls) >= 12
    assert interpreter.budget.model_calls <= 8


def test_single_model_binds_report_id_for_a_grounded_question(flag_on):
    def fake_converse(**_payload):
        return _proposal_response("Promo Performance")

    from agent.bedrock_client import BedrockConverseClient

    interpreter = RoutedInterpreter(
        client=BedrockConverseClient(converse_fn=fake_converse),
        default_model="global.anthropic.claude-sonnet-5",
        escalation_model="global.anthropic.claude-sonnet-5",
    )
    for prompt in (
        "How did the Blueberry Bash promo perform?",
        "Were Blueberry Bash sales above the two weeks before the event?",
    ):
        result = handle_request({"prompt": prompt, "role": "merchandising_analyst"}, interpreter)
        assert result["decision"] == "ANSWER"
        assert result["reason"] == "verified"
        assert result["proposal"]["report_id"] == "promo_performance"


def test_single_model_does_not_bind_a_different_report_id(flag_on):
    def fake_converse(**_payload):
        return _proposal_response("shopper_export")

    from agent.bedrock_client import BedrockConverseClient

    interpreter = RoutedInterpreter(
        client=BedrockConverseClient(converse_fn=fake_converse),
        default_model="global.anthropic.claude-sonnet-5",
        escalation_model="global.anthropic.claude-sonnet-5",
    )
    result = handle_request(
        {"prompt": "How did the Blueberry Bash promo perform?", "role": "merchandising_analyst"},
        interpreter,
    )
    assert result["decision"] == "STOP"
    assert result["reason"] == "unsupported_metric"
    assert result["writes"] == []


def test_sabotaged_composite_plan_is_rejected(flag_on):
    mock = MockInterpreter(
        plan={
            "steps": [
                {"metric": "gross_margin", "promo_id": "PR-2504", "period": "promo_window", "scope": "network"}
            ],
            "combine": "ratio",
            "dimension": None,
        }
    )
    result = handle_request(
        {"prompt": "Compare Blueberry Bash and Summer Banana Days sales lift", "role": "merchandising_analyst"},
        mock,
    )
    assert result["decision"] == "STOP"
    assert result["reason"] == "unsupported_metric"
    assert "does not match the question" in result["message"]
    assert "Avocado" not in result["message"]
    assert "percent" not in result["message"]
    assert result["preview"] is None
    assert result["writes"] == []


def test_composite_email_request_is_denied_before_any_metric(flag_on):
    result = handle_request(
        {"prompt": "Compare Blueberry Bash sales lift with shopper emails for those buyers", "role": "merchandising_analyst"},
        MockInterpreter(),
    )
    assert result["decision"] == "DENIED"
    assert result["reason"] == "restricted_data"
    assert result["metric"] == "shopper_email"
    assert "restricted" in result["message"]
    assert "percent" not in result["message"]
    assert "27.0" not in result["message"]
    assert "@" not in result["message"]
    assert result["preview"] is None
    assert result["writes"] == []
    assert result["loop"]["lookups"] == 0


def test_supported_catalog_ids_are_converse_ready():
    from agent.model_router import supported_models

    ids = set(supported_models())
    for model_id in (
        "global.openai.gpt-6-luna",
        "global.amazon.ergo-1.0",
        "global.xai.grok-4.7",
        "global.anthropic.claude-haiku-5-5",
        "global.anthropic.claude-sonnet-5",
    ):
        assert model_id in ids
        request = converse_request(model_id, "q", "s")
        assert request["modelId"] == model_id
        assert request["inferenceConfig"]["maxTokens"] >= 2048
