"""Optional Jev planner tests. HTTP is mocked. No live network calls."""

from __future__ import annotations

import json

import pytest

from agent.catalog import PROMOS
from agent.composite import _validate, derive_plan
from agent.interpret import MockInterpreter, normalize
from agent.jev_planner import derive_plan_with_jev, jev_planner_enabled
from agent.main import handle_request
from agent.report_catalog import load_report
from agent.trace import RunTrace


def _choice(choice, confidence=0.96, yes=None):
    payload = {"type": "choice", "choice": choice, "confidence": confidence}
    if yes is not None:
        payload["probabilities"] = {"yes": yes, "no": round(1.0 - yes, 4)}
    return payload


def _answers(
    operation="compare",
    metric="sales_lift",
    dimension="network",
    included=None,
    excluded=None,
    restricted="no",
    oos="no",
    oos_yes=0.04,
    window="no",
    window_confidence=0.97,
    operation_confidence=0.96,
    metric_confidence=0.95,
):
    included = set(included or [])
    excluded = set(excluded or [])
    answers = {
        "operation": _choice(operation, operation_confidence),
        "metric": _choice(metric, metric_confidence),
        "dimension": _choice(dimension, 0.94),
        "incompatible_window": _choice(window, window_confidence),
        "mentions_restricted_data": _choice(restricted, 0.98),
        "has_out_of_scope": _choice(oos, 0.93, yes=oos_yes),
    }
    for promo in PROMOS:
        if promo.promo_id in excluded:
            mark = "excluded"
        elif promo.promo_id in included:
            mark = "included"
        else:
            mark = "not_mentioned"
        answers["promo_" + promo.promo_id] = _choice(mark, 0.95)
    return {"answers": answers, "usage": {"input_tokens": 40, "output_tokens": 12, "cost": 0.00003}}


@pytest.fixture
def flag_on(monkeypatch, tmp_path):
    monkeypatch.setenv("AGENT_LOOP", "1")
    monkeypatch.setenv("EXECUTION_MODE", "local")
    monkeypatch.setenv("DEMAND_LOG_PATH", str(tmp_path / "demand.jsonl"))
    monkeypatch.delenv("JEV_PLANNER_ENABLED", raising=False)
    monkeypatch.delenv("JEV_ROUTER_ENABLED", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)


def _enable(monkeypatch):
    monkeypatch.setenv("JEV_PLANNER_ENABLED", "1")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-not-real")


def test_planner_stays_off_without_the_flag_or_the_key(monkeypatch):
    monkeypatch.delenv("JEV_PLANNER_ENABLED", raising=False)
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key-not-real")
    assert jev_planner_enabled() is False
    monkeypatch.setenv("JEV_PLANNER_ENABLED", "1")
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert jev_planner_enabled() is False
    prompt = "Compare Blueberry Bash and Summer Banana Days sales lift"
    assert derive_plan_with_jev(prompt) == derive_plan(normalize(prompt))


def test_default_off_matches_regex_composite(flag_on):
    result = handle_request(
        {"prompt": "Compare Blueberry Bash and Summer Banana Days sales lift", "role": "merchandising_analyst"},
        MockInterpreter(),
    )
    assert result["decision"] == "ANSWER"
    assert "jev_planner" not in result["trace"]
    paraphrase = "Which lift was higher, Blueberry Bash or Summer Banana Days?"
    assert derive_plan(normalize(paraphrase)) is None
    missed = handle_request({"prompt": paraphrase, "role": "merchandising_analyst"}, MockInterpreter())
    assert "Plan:" not in (missed.get("message") or "")


def test_paraphrased_compare_uses_one_mocked_decisions_call(flag_on, monkeypatch):
    _enable(monkeypatch)
    calls = []

    def transport(url, key, payload, timeout):
        calls.append({"url": url, "key": key, "payload": payload, "timeout": timeout})
        return _answers(operation="compare", included=["PR-2602", "PR-2503"])

    monkeypatch.setattr("agent.jev_planner._post", transport)
    prompt = "Which lift was higher, Blueberry Bash or Summer Banana Days?"
    result = handle_request({"prompt": prompt, "role": "merchandising_analyst"}, MockInterpreter())
    assert len(calls) == 1
    assert calls[0]["url"].endswith("/decisions")
    assert calls[0]["payload"]["model"] == "typesafe/jev-1.16"
    assert calls[0]["payload"]["state"]["prompt"] == prompt
    assert "history" in calls[0]["payload"]["state"]
    questions = calls[0]["payload"]["questions"]
    assert questions["operation"]["type"] == "choice"
    assert set(questions["operation"]["criteria"]) >= {
        "single_lookup",
        "compare",
        "difference",
        "ratio",
        "rank_all",
        "breakdown",
        "why_breakdown",
        "recommendation",
        "out_of_scope",
        "ambiguous",
    }
    assert "promo_PR-2602" in questions
    assert result["decision"] == "ANSWER"
    assert "Plan:" in result["message"]
    assert "Blueberry Bash" in result["message"]
    assert "Summer Banana Days" in result["message"]
    assert result["trace"]["jev_planner"]["used"] is True
    assert result["trace"]["jev_planner"]["operation"] == "compare"
    assert result["trace"]["jev_planner"]["fallback"] is False
    assert "test-key-not-real" not in json.dumps(result)


def test_paraphrased_rank_all_builds_the_catalog_rank(flag_on, monkeypatch):
    _enable(monkeypatch)

    def transport(url, key, payload, timeout):
        del url, key, payload, timeout
        return _answers(operation="rank_all", included=[promo.promo_id for promo in PROMOS])

    monkeypatch.setattr("agent.jev_planner._post", transport)
    prompt = "Put every promotion in lift order"
    assert derive_plan(normalize(prompt)) is None
    plan = derive_plan_with_jev(prompt, [], load_report(), RunTrace())
    assert plan["catalog_rank"] is True
    assert [step["promo_id"] for step in plan["steps"]] == [promo.promo_id for promo in PROMOS]
    result = handle_request({"prompt": prompt, "role": "merchandising_analyst"}, MockInterpreter())
    assert result["decision"] == "ANSWER"
    for promo in PROMOS:
        assert promo.name in result["message"]
    assert "Ranked from higher lift to lower lift" in result["message"]


def test_rank_with_excluded_promotion_keeps_the_negation_out(flag_on, monkeypatch):
    _enable(monkeypatch)

    def transport(url, key, payload, timeout):
        del url, key, payload, timeout
        return _answers(operation="rank_all", excluded=["PR-2601"])

    monkeypatch.setattr("agent.jev_planner._post", transport)
    prompt = "Rank all promos by lift, excluding Spring Greens"
    plan = derive_plan_with_jev(prompt, [], load_report(), RunTrace())
    assert plan["combine"] == "rank"
    assert plan.get("catalog_rank") is not True
    assert plan["excluded_promos"] == ["PR-2601"]
    ids = [step["promo_id"] for step in plan["steps"]]
    assert "PR-2601" not in ids
    assert len(ids) == len(set(ids)) == len(PROMOS) - 1
    result = handle_request({"prompt": prompt, "role": "merchandising_analyst"}, MockInterpreter())
    assert result["decision"] == "ANSWER"
    ranked = result["message"].split("Ranked from higher lift to lower lift:")[-1]
    assert "Spring Greens" not in ranked
    assert "Blueberry Bash" in result["message"]
    assert result["plan"]["excluded_promos"] == ["PR-2601"]


def test_why_breakdown_on_gross_margin(flag_on, monkeypatch):
    _enable(monkeypatch)

    def transport(url, key, payload, timeout):
        del url, key, payload, timeout
        return _answers(operation="why_breakdown", metric="gross_margin", dimension="region", included=["PR-2602"])

    monkeypatch.setattr("agent.jev_planner._post", transport)
    prompt = "What drove Blueberry Bash gross margin?"
    plan = derive_plan_with_jev(prompt, [], load_report(), RunTrace())
    assert plan["why"] is True
    assert plan["combine"] == "breakdown"
    assert plan["dimension"] == "region"
    assert plan["steps"][0]["metric"] == "gross_margin"
    result = handle_request({"prompt": prompt, "role": "merchandising_analyst"}, MockInterpreter())
    assert result["decision"] == "ANSWER"
    assert "not a cause" in result["message"]
    assert "Atlantic" in result["message"]
    assert "because" not in result["message"].lower()


def test_implicit_follow_up_uses_history(flag_on, monkeypatch):
    _enable(monkeypatch)
    seen = []

    def transport(url, key, payload, timeout):
        del url, key, timeout
        seen.append(payload["state"])
        return _answers(operation="compare", included=["PR-2602", "PR-2503"])

    monkeypatch.setattr("agent.jev_planner._post", transport)
    history = [{"role": "user", "content": "Blueberry Bash sales lift"}]
    prompt = "Compare that with Summer Banana Days"
    plan = derive_plan_with_jev(prompt, history, load_report(), RunTrace())
    assert {step["promo_id"] for step in plan["steps"]} == {"PR-2602", "PR-2503"}
    result = handle_request(
        {"prompt": prompt, "role": "merchandising_analyst", "history": history},
        MockInterpreter(),
    )
    assert seen[-1]["history"][0]["content"] == "Blueberry Bash sales lift"
    assert result["decision"] == "ANSWER"
    assert "Blueberry Bash" in result["message"]
    assert "Summer Banana Days" in result["message"]


def test_restricted_data_is_denied_before_any_lookup(flag_on, monkeypatch):
    _enable(monkeypatch)

    def transport(url, key, payload, timeout):
        del url, key, payload, timeout
        return _answers(
            operation="compare",
            metric="restricted_shopper_email",
            included=["PR-2602"],
            restricted="yes",
        )

    monkeypatch.setattr("agent.jev_planner._post", transport)
    result = handle_request(
        {
            "prompt": "Compare Blueberry Bash lift with buyer contact details",
            "role": "merchandising_analyst",
        },
        MockInterpreter(),
    )
    assert result["decision"] == "DENIED"
    assert result["reason"] == "restricted_data"
    assert result["loop"]["lookups"] == 0
    assert result["preview"] is None
    assert result["writes"] == []
    assert "percent" not in result["message"]
    assert "27.0" not in result["message"]


def test_out_of_scope_falls_back_to_deterministic_boundary_checks(flag_on, monkeypatch):
    _enable(monkeypatch)

    def transport(url, key, payload, timeout):
        del url, key, payload, timeout
        return _answers(operation="out_of_scope", metric="unsupported_metric", oos="yes", oos_yes=0.96)

    monkeypatch.setattr("agent.jev_planner._post", transport)
    prompt = "Rank all our promos by shrink this year"
    trace = RunTrace()
    plan = derive_plan_with_jev(prompt, [], load_report(), trace)
    assert plan == derive_plan(normalize(prompt))
    assert trace.jev_planner["fallback"] is True
    assert trace.jev_planner["used"] is False
    result = handle_request({"prompt": prompt, "role": "merchandising_analyst"}, MockInterpreter())
    assert result["decision"] == "STOP"
    assert result["reason"] == "unsupported_metric"
    assert result["preview"] is None
    assert result["writes"] == []
    assert "percent" not in result["message"]


def test_low_confidence_fails_safe_to_regex(flag_on, monkeypatch):
    _enable(monkeypatch)

    def transport(url, key, payload, timeout):
        del url, key, payload, timeout
        return _answers(
            operation="compare",
            included=["PR-2602", "PR-2503"],
            operation_confidence=0.40,
            metric_confidence=0.41,
        )

    monkeypatch.setattr("agent.jev_planner._post", transport)
    prompt = "Compare Blueberry Bash and Summer Banana Days sales lift"
    trace = RunTrace()
    plan = derive_plan_with_jev(prompt, [], load_report(), trace)
    assert plan == derive_plan(normalize(prompt))
    assert trace.jev_planner["fallback"] is True
    assert trace.jev_planner["used"] is False
    result = handle_request({"prompt": prompt, "role": "merchandising_analyst"}, MockInterpreter())
    assert result["decision"] == "ANSWER"
    assert result["trace"]["jev_planner"]["fallback"] is True


def test_http_error_fails_safe_without_leaking_the_key(flag_on, monkeypatch):
    _enable(monkeypatch)

    def boom(url, key, payload, timeout):
        del url, payload, timeout
        raise TimeoutError("upstream timed out for " + key)

    monkeypatch.setattr("agent.jev_planner._post", boom)
    prompt = "Compare Blueberry Bash and Summer Banana Days sales lift"
    trace = RunTrace()
    plan = derive_plan_with_jev(prompt, [], load_report(), trace)
    assert plan == derive_plan(normalize(prompt))
    assert trace.jev_planner["fallback"] is True
    result = handle_request({"prompt": prompt, "role": "merchandising_analyst"}, MockInterpreter())
    assert result["decision"] == "ANSWER"
    blob = json.dumps(result) + json.dumps(trace.jev_planner)
    assert "test-key-not-real" not in blob


def test_validate_rejects_an_excluded_promo_inside_rank_steps():
    spec = load_report()
    plan = {
        "steps": [
            {"metric": "sales_lift", "promo_id": promo.promo_id, "period": "promo_window", "scope": "network"}
            for promo in PROMOS
        ],
        "combine": "rank",
        "excluded_promos": ["PR-2601"],
    }
    problem = _validate(plan, spec, "rank all promos excluding spring greens")
    assert problem
    assert "excluded" in problem.lower() or "remaining" in problem.lower()


def test_low_confidence_out_of_scope_falls_back_instead_of_stopping(flag_on, monkeypatch):
    _enable(monkeypatch)

    def transport(url, key, payload, timeout):
        del url, key, payload, timeout
        return _answers(
            operation="out_of_scope",
            metric="sales_lift",
            included=["PR-2602"],
            operation_confidence=0.70,
            oos="no",
            oos_yes=0.20,
        )

    monkeypatch.setattr("agent.jev_planner._post", transport)
    prompt = "Why was Blueberry Bash sales lift high?"
    trace = RunTrace()
    plan = derive_plan_with_jev(prompt, [], load_report(), trace)
    assert plan == derive_plan(normalize(prompt))
    assert plan["why"] is True
    assert trace.jev_planner["fallback"] is True
    assert trace.jev_planner["used"] is False
    result = handle_request({"prompt": prompt, "role": "merchandising_analyst"}, MockInterpreter())
    assert result["decision"] == "ANSWER"
    assert result["reason"] == "verified"
    assert "not a cause" in result["message"]


def test_recommendation_wins_over_an_ambiguous_metric(flag_on, monkeypatch):
    _enable(monkeypatch)

    def transport(url, key, payload, timeout):
        del url, key, payload, timeout
        return _answers(operation="recommendation", metric="ambiguous", metric_confidence=0.93)

    monkeypatch.setattr("agent.jev_planner._post", transport)
    prompt = "Which promos should we repeat next year?"
    plan = derive_plan_with_jev(prompt, [], load_report(), RunTrace())
    assert plan == {"recommendation": True}
    result = handle_request({"prompt": prompt, "role": "merchandising_analyst"}, MockInterpreter())
    assert result["decision"] == "EXPLORATORY"
    assert result["reason"] == "not_in_rulebook"
    assert "not an official report" in result["message"]


def test_incompatible_window_stops_at_the_conservative_threshold(flag_on, monkeypatch):
    _enable(monkeypatch)

    def transport(url, key, payload, timeout):
        del url, key, payload, timeout
        return _answers(
            operation="compare",
            included=["PR-2602", "PR-2503"],
            window="yes",
            window_confidence=0.72,
        )

    monkeypatch.setattr("agent.jev_planner._post", transport)
    prompt = "Compare Blueberry Bash sales lift for the fiscal quarter with Summer Banana Days sales lift for the promo window"
    plan = derive_plan_with_jev(prompt, [], load_report(), RunTrace())
    assert plan == {"incompatible": True}
    result = handle_request({"prompt": prompt, "role": "merchandising_analyst"}, MockInterpreter())
    assert result["decision"] == "STOP"
    assert result["reason"] == "incompatible"
    assert "same period" in result["message"]


def test_wide_compare_with_exclusions_becomes_a_rank(flag_on, monkeypatch):
    _enable(monkeypatch)
    included = [promo.promo_id for promo in PROMOS if promo.promo_id != "PR-2601"]

    def transport(url, key, payload, timeout):
        del url, key, payload, timeout
        return _answers(operation="compare", included=included, excluded=["PR-2601"])

    monkeypatch.setattr("agent.jev_planner._post", transport)
    prompt = "Compare every catalog promotion except Spring Greens on sales lift"
    plan = derive_plan_with_jev(prompt, [], load_report(), RunTrace())
    assert plan["combine"] == "rank"
    assert plan["excluded_promos"] == ["PR-2601"]
    ids = [step["promo_id"] for step in plan["steps"]]
    assert "PR-2601" not in ids
    assert len(ids) == len(PROMOS) - 1
    result = handle_request({"prompt": prompt, "role": "merchandising_analyst"}, MockInterpreter())
    assert result["decision"] == "ANSWER"
    ranked = result["message"].split("Ranked from higher lift to lower lift:")[-1]
    assert "Spring Greens" not in ranked


def test_all_minus_one_compare_infers_the_missing_exclusion(flag_on, monkeypatch):
    _enable(monkeypatch)
    included = [promo.promo_id for promo in PROMOS if promo.promo_id != "PR-2503"]

    def transport(url, key, payload, timeout):
        del url, key, payload, timeout
        return _answers(operation="compare", included=included)

    monkeypatch.setattr("agent.jev_planner._post", transport)
    plan = derive_plan_with_jev(
        "Compare the catalog promotions on sales lift, excluding Summer Banana Days",
        [],
        load_report(),
        RunTrace(),
    )
    assert plan["combine"] == "rank"
    assert plan["excluded_promos"] == ["PR-2503"]
    assert len(plan["steps"]) == len(PROMOS) - 1


def test_single_lookup_falls_back_and_keeps_reason_codes(flag_on, monkeypatch):
    _enable(monkeypatch)

    def transport(url, key, payload, timeout):
        del url, key, payload, timeout
        return _answers(operation="single_lookup", metric="sales_lift", included=["PR-2602"], excluded=["PR-2503"])

    monkeypatch.setattr("agent.jev_planner._post", transport)
    quarter = handle_request(
        {"prompt": "How did Blueberry Bash do last quarter?", "role": "merchandising_analyst"},
        MockInterpreter(),
    )
    assert quarter["decision"] == "ASK"
    assert quarter["reason"] == "ambiguous"
    assert "Fiscal quarter" in quarter["message"]
    assert "calendar quarter" in quarter["message"]
    held = handle_request(
        {"prompt": "Blueberry Bash performance for the quarter", "role": "merchandising_analyst"},
        MockInterpreter(),
    )
    assert held["decision"] == "ASK"
    assert held["reason"] == "ambiguous"
    blueberries = handle_request(
        {"prompt": "How did the blueberries promo perform?", "role": "merchandising_analyst"},
        MockInterpreter(),
    )
    assert blueberries["decision"] == "STOP"
    assert blueberries["reason"] == "unsupported_metric"
    sku = handle_request(
        {"prompt": "Compare Blueberry Bash sales lift with net sales by sku", "role": "merchandising_analyst"},
        MockInterpreter(),
    )
    assert sku["decision"] == "EXPLORATORY"
    assert sku["reason"] == "not_in_rulebook"
    trace = RunTrace()
    plan = derive_plan_with_jev("Blueberry Bash sales lift", [], load_report(), trace)
    assert plan == derive_plan(normalize("Blueberry Bash sales lift"))
    assert trace.jev_planner["fallback"] is True
    assert trace.jev_planner["choices"]["included"] == ["PR-2602"]
    assert trace.jev_planner["choices"]["excluded"] == ["PR-2503"]
    assert trace.jev_planner["error"] is False


def test_http_error_records_a_safe_error_name(flag_on, monkeypatch):
    _enable(monkeypatch)

    def boom(url, key, payload, timeout):
        del url, payload, timeout
        raise TimeoutError("upstream timed out for " + key)

    monkeypatch.setattr("agent.jev_planner._post", boom)
    trace = RunTrace()
    derive_plan_with_jev("Compare Blueberry Bash and Summer Banana Days sales lift", [], load_report(), trace)
    assert trace.jev_planner["error"] == "TimeoutError"
    assert "test-key-not-real" not in json.dumps(trace.jev_planner)


def test_ambiguous_operation_falls_back_instead_of_asking(flag_on, monkeypatch):
    _enable(monkeypatch)

    def transport(url, key, payload, timeout):
        del url, key, payload, timeout
        return _answers(operation="ambiguous", metric="ambiguous", included=["PR-2602"])

    monkeypatch.setattr("agent.jev_planner._post", transport)
    prompt = "How did Blueberry Bash do last quarter?"
    plan = derive_plan_with_jev(prompt, [], load_report(), RunTrace())
    assert plan == derive_plan(normalize(prompt))
    result = handle_request({"prompt": prompt, "role": "merchandising_analyst"}, MockInterpreter())
    assert result["decision"] == "ASK"
    assert result["reason"] == "ambiguous"
    assert "Fiscal quarter" in result["message"]
    assert "calendar quarter" in result["message"]


def test_incompatible_window_does_not_preempt_a_single_query(flag_on, monkeypatch):
    _enable(monkeypatch)

    def transport(url, key, payload, timeout):
        del url, key, payload, timeout
        return _answers(
            operation="single_lookup",
            metric="sales_lift",
            included=["PR-2602"],
            window="yes",
            window_confidence=0.72,
        )

    monkeypatch.setattr("agent.jev_planner._post", transport)
    prompt = "Blueberry Bash sales lift for the fiscal quarter"
    plan = derive_plan_with_jev(prompt, [], load_report(), RunTrace())
    assert plan == derive_plan(normalize(prompt))
    result = handle_request({"prompt": prompt, "role": "merchandising_analyst"}, MockInterpreter())
    assert result["decision"] == "STOP"
    assert result["reason"] == "unsupported_metric"
    assert "promo window" in result["message"]


def test_ungrounded_promotion_names_fall_back_to_the_typo_clarifier(flag_on, monkeypatch):
    _enable(monkeypatch)

    def transport(url, key, payload, timeout):
        del url, key, payload, timeout
        return _answers(operation="compare", included=["PR-2602", "PR-2603"])

    monkeypatch.setattr("agent.jev_planner._post", transport)
    prompt = "Was the lift Bluebery Bash or Grape Glw?"
    trace = RunTrace()
    plan = derive_plan_with_jev(prompt, [], load_report(), trace)
    assert plan == derive_plan(normalize(prompt))
    assert trace.jev_planner["fallback"] is True
    result = handle_request({"prompt": prompt, "role": "merchandising_analyst"}, MockInterpreter())
    assert result["decision"] == "ASK"
    assert result["reason"] == "ambiguous_promo"
    assert "Blueberry Bash" in result["message"]
    assert "Grape Glow" in result["message"]


def test_rank_with_exclusions_requires_only_the_excluded_name_to_be_grounded(flag_on, monkeypatch):
    _enable(monkeypatch)

    def transport(url, key, payload, timeout):
        del url, key, payload, timeout
        return _answers(operation="rank_all", excluded=["PR-2601"])

    monkeypatch.setattr("agent.jev_planner._post", transport)
    grounded = derive_plan_with_jev(
        "Rank all promos by lift, excluding Spring Greens",
        [],
        load_report(),
        RunTrace(),
    )
    assert grounded["combine"] == "rank"
    assert grounded["excluded_promos"] == ["PR-2601"]
    ungrounded = derive_plan_with_jev("Rank all promos by lift this year", [], load_report(), RunTrace())
    assert ungrounded == derive_plan(normalize("Rank all promos by lift this year"))
