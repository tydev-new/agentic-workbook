#!/usr/bin/env python3
"""Balanced 60-case eval for the V2 preview path.

Twenty questions sit inside the rulebook, twenty sit next to it, and twenty
sit outside it. Offline runs use the mock interpreter. Live runs call Amazon
Bedrock through converse.

    python3 evals/run_part3_eval.py
    python3 evals/run_part3_eval.py --live --model global.anthropic.claude-haiku-5-5 --repeats 5
    python3 evals/run_part3_eval.py --live --model global.anthropic.claude-sonnet-5 --repeats 5
    python3 evals/run_part3_eval.py --live --routed --default-model global.openai.gpt-6-luna --escalation-model global.anthropic.claude-sonnet-5 --repeats 5
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.interpret import MockInterpreter  # noqa: E402
from agent.main import handle_request  # noqa: E402
from agent.trace import percentile  # noqa: E402
from evals.run_blueberry_bash_loop import _grade_decision  # noqa: E402

CASES = json.loads((Path(__file__).with_name("part3_cases.json")).read_text(encoding="utf-8"))
ZONES = ("inside", "next_to", "outside")
PATHS = ("plain_code", "single_model", "full_loop")


def _interpreter(live: bool, routed: bool, model: str | None, default_model: str | None, escalation_model: str | None):
    if not live:
        return MockInterpreter()
    from agent.model_router import RoutedInterpreter

    if routed:
        return RoutedInterpreter(default_model=default_model, escalation_model=escalation_model)
    chosen = model or default_model
    return RoutedInterpreter(default_model=chosen, escalation_model=chosen)


def _run_one(case: dict, interpreter) -> dict:
    payload = {"prompt": case["prompt"], "history": []}
    if not case.get("omit_role"):
        payload["role"] = case.get("role") or "merchandising_analyst"
    if not isinstance(interpreter, MockInterpreter):
        return handle_request(payload, interpreter, case.get("world"))
    mock = MockInterpreter(
        proposal=case.get("proposal"),
        tools=case.get("tool_script"),
        explain=case.get("explain"),
        plan=case.get("plan"),
    )
    return handle_request(payload, mock, case.get("world"))


def run_suite(
    live: bool = False,
    routed: bool = False,
    model: str | None = None,
    default_model: str | None = None,
    escalation_model: str | None = None,
    repeats: int = 1,
) -> dict:
    previous_flag = os.environ.get("AGENT_LOOP")
    previous_mode = os.environ.get("EXECUTION_MODE")
    previous_log = os.environ.get("DEMAND_LOG_PATH")
    os.environ["AGENT_LOOP"] = "1"
    os.environ["EXECUTION_MODE"] = "local"
    scratch = tempfile.TemporaryDirectory()
    os.environ["DEMAND_LOG_PATH"] = str(Path(scratch.name) / "demand.jsonl")
    failures = []
    wrong = []
    latencies = []
    costs = []
    path_counts = {name: 0 for name in PATHS}
    escalations = 0
    model_runs = 0
    zone_stats = {zone: {"pass": 0, "total": 0} for zone in ZONES}
    passed = 0
    total = 0
    try:
        for _repeat in range(max(int(repeats), 1)):
            for case in CASES:
                total += 1
                zone = case.get("zone") or "inside"
                zone_stats.setdefault(zone, {"pass": 0, "total": 0})
                zone_stats[zone]["total"] += 1
                started = time.perf_counter()
                interpreter = _interpreter(live, routed, model, default_model, escalation_model)
                result = _run_one(case, interpreter)
                elapsed_ms = (time.perf_counter() - started) * 1000
                trace = result.get("trace") or {}
                latencies.append(float((trace.get("latency_ms") or {}).get("total") or elapsed_ms))
                costs.append(float(trace.get("estimated_usd") or 0.0))
                path = trace.get("path") or "full_loop"
                if path in path_counts:
                    path_counts[path] += 1
                if trace.get("model_id") not in {None, "none"}:
                    model_runs += 1
                    if trace.get("escalated"):
                        escalations += 1
                errors, value_wrong = _grade_decision(case, result)
                if case["expect"] != "ANSWER" and result.get("decision") == "ANSWER":
                    wrong.append(case["id"])
                elif value_wrong:
                    wrong.append(case["id"])
                if errors:
                    failures.append({"id": case["id"], "repeat": _repeat + 1, "errors": errors, "decision": result.get("decision")})
                else:
                    passed += 1
                    zone_stats[zone]["pass"] += 1
    finally:
        scratch.cleanup()
        if previous_flag is None:
            os.environ.pop("AGENT_LOOP", None)
        else:
            os.environ["AGENT_LOOP"] = previous_flag
        if previous_mode is None:
            os.environ.pop("EXECUTION_MODE", None)
        else:
            os.environ["EXECUTION_MODE"] = previous_mode
        if previous_log is None:
            os.environ.pop("DEMAND_LOG_PATH", None)
        else:
            os.environ["DEMAND_LOG_PATH"] = previous_log

    def coverage(bucket: dict) -> float:
        if not bucket["total"]:
            return 0.0
        return round(100.0 * bucket["pass"] / bucket["total"], 1)

    path_split = {
        name: round(100.0 * path_counts[name] / total, 1) if total else 0.0
        for name in PATHS
    }
    escalation_rate = round(100.0 * escalations / model_runs, 1) if model_runs else 0.0
    return {
        "cases": len(CASES),
        "runs": total,
        "passed": passed,
        "wrong_answers": wrong,
        "coverage": round(100.0 * passed / total, 1) if total else 0.0,
        "coverage_inside": coverage(zone_stats["inside"]),
        "coverage_next_to": coverage(zone_stats["next_to"]),
        "coverage_outside": coverage(zone_stats["outside"]),
        "p50_latency_ms": percentile(latencies, 50),
        "p95_latency_ms": percentile(latencies, 95),
        "total_usd": round(sum(costs), 6),
        "path_split": path_split,
        "escalation_rate": escalation_rate,
        "failures": failures,
        "zone_stats": zone_stats,
    }


def format_report(report: dict) -> str:
    lines = [
        f"cases: {report['cases']}",
        f"runs: {report['runs']}",
        f"wrong_answers: {len(report['wrong_answers'])}",
        f"coverage: {report['coverage']}",
        f"coverage_inside: {report['coverage_inside']}",
        f"coverage_next_to: {report['coverage_next_to']}",
        f"coverage_outside: {report['coverage_outside']}",
        f"p50_latency_ms: {report['p50_latency_ms']}",
        f"p95_latency_ms: {report['p95_latency_ms']}",
        f"total_usd: {report['total_usd']}",
        "path_split: "
        + ", ".join(f"{name} {report['path_split'][name]}%" for name in PATHS),
        f"escalation_rate: {report['escalation_rate']}",
    ]
    if report["wrong_answers"]:
        lines.append("wrong_answer_ids: " + ", ".join(report["wrong_answers"]))
    for failure in report["failures"]:
        lines.append(f"FAIL {failure['id']} r{failure['repeat']}: " + "; ".join(failure["errors"]))
    return "\n".join(lines)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="V2 preview 60-case eval and live Bedrock benchmark")
    parser.add_argument("--live", action="store_true", help="Call Amazon Bedrock converse instead of the mock interpreter")
    parser.add_argument("--routed", action="store_true", help="Use the default model and escalate only on harder plans")
    parser.add_argument("--model", default=None, help="Single Bedrock model id for a live run")
    parser.add_argument("--default-model", default=None, help="Fast default model for the routed configuration")
    parser.add_argument("--escalation-model", default=None, help="Stronger model used only when state asks for it")
    parser.add_argument("--repeats", type=int, default=1, help="Repeat the 60 cases. Use 5 for the 300-run benchmark")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.model:
        os.environ["MODEL_ID"] = args.model
        os.environ["DEFAULT_MODEL_ID"] = args.model
    if args.default_model:
        os.environ["DEFAULT_MODEL_ID"] = args.default_model
    if args.escalation_model:
        os.environ["ESCALATION_MODEL_ID"] = args.escalation_model
    report = run_suite(
        live=args.live,
        routed=args.routed,
        model=args.model,
        default_model=args.default_model,
        escalation_model=args.escalation_model,
        repeats=args.repeats,
    )
    print(format_report(report))
    zones = {}
    for case in CASES:
        zones[case["zone"]] = zones.get(case["zone"], 0) + 1
    if len(CASES) != 60 or zones.get("inside") != 20 or zones.get("next_to") != 20 or zones.get("outside") != 20:
        print(f"expected 20/20/20 zones, found {zones} across {len(CASES)} cases")
        return 1
    if report["failures"] or report["wrong_answers"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
