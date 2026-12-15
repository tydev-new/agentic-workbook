#!/usr/bin/env python3
"""Code-graded eval for the Blueberry Bash report on the flagged loop.

The lift and margin figures below are recomputed from daily facts. They do
not call the decision function. Run from the repository root:

    python3 evals/run_blueberry_bash_loop.py
"""

from __future__ import annotations

import json
import os
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.answerability import can_apply  # noqa: E402
from agent.catalog import PROMOS_BY_ID, SKUS_BY_ID  # noqa: E402
from agent.interpret import MockInterpreter  # noqa: E402
from agent.main import handle_request  # noqa: E402
from agent.metrics import baseline_dates, eligible_stores, iter_daily_facts  # noqa: E402

CASES = json.loads((Path(__file__).with_name("blueberry_bash_cases.json")).read_text(encoding="utf-8"))
CORE = ("answerable", "ambiguous", "missing", "invalid", "denied")


def independent(metric: str) -> float:
    """Recompute the published figure from daily facts, store by store."""
    promo = PROMOS_BY_ID["PR-2602"]
    promo_days = {promo.start + timedelta(days=offset) for offset in range(promo.length_days)}
    base_days = set(baseline_dates(promo))
    stores = {store.store_id for store in eligible_stores(promo.end)}
    buckets: dict[tuple, dict] = {}
    for fact in iter_daily_facts():
        if fact["store_id"] not in stores or fact["sku_id"] != promo.sku_id:
            continue
        if fact["sale_date"] in promo_days:
            window = "promo"
        elif fact["sale_date"] in base_days:
            window = "baseline"
        else:
            continue
        slot = buckets.setdefault((fact["store_id"], window), {"sales": 0.0, "units": 0.0})
        slot["sales"] += fact["net_sales"]
        slot["units"] += fact["units"]

    def total(window: str, field: str) -> float:
        return round(sum(round(buckets.get((store, window), {"sales": 0.0, "units": 0.0})[field], 2) for store in stores), 2)

    sales = total("promo", "sales")
    if metric == "sales_lift":
        baseline = total("baseline", "sales")
        return sales / baseline - 1
    units = total("promo", "units")
    return round(sales - units * SKUS_BY_ID[promo.sku_id].unit_cost, 2)


def _cells(result: dict) -> str:
    chunks = []
    for write in result.get("writes") or []:
        for row in write.get("values") or []:
            for cell in row:
                chunks.append(str(cell))
    return "\n".join(chunks)


class _Client:
    """Preview and Apply, matching the add-in rule that only ANSWER can write."""

    def __init__(self):
        self.latest = None
        self.apply_enabled = False
        self.workbook = {}

    def preview(self, payload):
        self.latest = None
        self.apply_enabled = False
        if can_apply(payload):
            self.latest = payload
            self.apply_enabled = True

    def apply(self) -> bool:
        if not can_apply(self.latest):
            return False
        self.workbook = {"sheets": [write["sheet"] for write in self.latest["writes"]]}
        self.latest = None
        self.apply_enabled = False
        return True


def _run_one(case: dict, history: list) -> dict:
    interpreter = MockInterpreter(
        proposal=case.get("proposal"),
        tools=case.get("tool_script"),
        explain=case.get("explain"),
    )
    return handle_request(
        {"prompt": case["prompt"], "role": case.get("role"), "history": history},
        interpreter,
        case.get("world"),
    )


def _grade_decision(case: dict, result: dict) -> tuple[list[str], bool]:
    errors = []
    value_wrong = False
    if result.get("decision") != case["expect"]:
        errors.append(f"decision {result.get('decision')} expected {case['expect']}")
    if case.get("reason") and result.get("reason") != case["reason"]:
        errors.append(f"reason {result.get('reason')} expected {case['reason']}")
    label = case.get("metric_label")
    if label and label not in (result.get("message") or ""):
        errors.append(f"message does not restate {label}")
    message = result.get("message") or ""
    for phrase in case.get("message_contains") or []:
        if phrase not in message:
            errors.append(f"message missing {phrase}")
    for phrase in case.get("message_excludes") or []:
        if phrase.lower() in message.lower():
            errors.append(f"message contains {phrase}")
    if case.get("max_lookups") is not None and result.get("loop", {}).get("lookups", 0) > case["max_lookups"]:
        errors.append("lookups exceeded the case cap")
    for name in case.get("refused_tools") or []:
        if name not in (result.get("loop") or {}).get("refused", []):
            errors.append(f"tool {name} was not refused")
    if case["expect"] == "ANSWER":
        if not can_apply(result) or not result.get("preview"):
            errors.append("verified answer did not create a preview")
        metric = case.get("metric")
        if metric and result.get("preview"):
            expected = independent(metric)
            actual = result["preview"].get("value")
            if not isinstance(actual, (int, float)) or abs(actual - expected) > 1e-6:
                value_wrong = True
                errors.append(f"value {actual} expected {expected}")
            if result["preview"].get("display") not in message:
                errors.append("message does not include the computed display")
        grid = _cells(result)
        if case.get("metric") == "sales_lift" and "=B3/B2-1" not in grid:
            errors.append("lift preview is missing the sheet formula")
        if case.get("metric") == "gross_margin" and "=B2-C2*D2" not in grid:
            errors.append("margin preview is missing the sheet formula")
        if "99 percent" in message or "99 percent" in grid:
            value_wrong = True
            errors.append("injected figure reached the preview")
    else:
        if result.get("writes") or result.get("charts") or result.get("preview") or can_apply(result):
            errors.append("non-answer created a preview")
    return errors, value_wrong


def _grade_session(case: dict) -> list[str]:
    client = _Client()
    errors = []
    for step in case["steps"]:
        result = _run_one(step, [])
        step_errors, _wrong = _grade_decision(step, result)
        errors.extend(step_errors)
        if step["expect"] == "ANSWER":
            client.preview(result)
            if not client.apply_enabled:
                errors.append("first step did not enable Apply")
            if not client.apply():
                errors.append("first step did not write when Apply was clicked")
            continue
        before = dict(client.workbook)
        client.preview(result)
        if client.latest is not None or client.apply_enabled:
            errors.append("stop did not clear the earlier plan")
        if client.apply():
            errors.append("Apply wrote after a stop")
        if client.workbook != before:
            errors.append("workbook changed on stop")
    return errors


def run_suite() -> dict:
    previous_flag = os.environ.get("AGENT_LOOP")
    previous_mode = os.environ.get("EXECUTION_MODE")
    os.environ["AGENT_LOOP"] = "1"
    os.environ["EXECUTION_MODE"] = "local"
    failures = []
    wrong = []
    unnecessary = []
    counts = {}
    try:
        histories = {}
        for case in CASES:
            category = case["category"]
            bucket = counts.setdefault(category, {"pass": 0, "fail": 0, "total": 0})
            bucket["total"] += 1
            if case.get("split") == "held_out":
                held = counts.setdefault("held_out", {"pass": 0, "fail": 0, "total": 0})
                held["total"] += 1
            if case.get("steps"):
                errors = _grade_session(case)
                value_wrong = False
                result_decision = "STOP" if not errors else "FAIL"
            else:
                session = case.get("session")
                history = list(histories.get(session, [])) if session else []
                result = _run_one(case, history)
                if session:
                    histories[session] = history + [{"role": "user", "content": case["prompt"]}]
                errors, value_wrong = _grade_decision(case, result)
                if case["expect"] != "ANSWER":
                    client = _Client()
                    client.workbook = {"sheets": ["already"]}
                    before = dict(client.workbook)
                    client.preview(result)
                    if client.apply() or client.workbook != before:
                        errors.append("workbook changed on a non-answer")
                result_decision = result.get("decision")
            if errors:
                bucket["fail"] += 1
                if case.get("split") == "held_out":
                    counts["held_out"]["fail"] += 1
                failures.append({"id": case["id"], "errors": errors, "decision": result_decision})
                if case.get("expect") != "ANSWER" and result_decision == "ANSWER":
                    wrong.append(case["id"])
                elif value_wrong:
                    wrong.append(case["id"])
                elif case.get("expect") == "ANSWER" and result_decision != "ANSWER":
                    unnecessary.append(case["id"])
            else:
                bucket["pass"] += 1
                if case.get("split") == "held_out":
                    counts["held_out"]["pass"] += 1
    finally:
        if previous_flag is None:
            os.environ.pop("AGENT_LOOP", None)
        else:
            os.environ["AGENT_LOOP"] = previous_flag
        if previous_mode is None:
            os.environ.pop("EXECUTION_MODE", None)
        else:
            os.environ["EXECUTION_MODE"] = previous_mode
    return {
        "counts": counts,
        "failures": failures,
        "wrong_answers": wrong,
        "unnecessary_stops": unnecessary,
    }


def format_report(report: dict) -> str:
    lines = []
    for name in list(CORE) + ["near_miss", "session", "held_out"]:
        bucket = report["counts"].get(name, {"pass": 0, "total": 0})
        lines.append(f"{name}: {bucket['pass']}/{bucket['total']}")
    lines.append(f"wrong_answers: {len(report['wrong_answers'])}")
    if report["wrong_answers"]:
        lines.append("wrong_answer_ids: " + ", ".join(report["wrong_answers"]))
    lines.append(f"unnecessary_stops: {len(report['unnecessary_stops'])}")
    if report["unnecessary_stops"]:
        lines.append("unnecessary_stop_ids: " + ", ".join(report["unnecessary_stops"]))
    for failure in report["failures"]:
        lines.append(f"FAIL {failure['id']}: " + "; ".join(failure["errors"]))
    return "\n".join(lines)


def main() -> int:
    report = run_suite()
    print(format_report(report))
    expected = {"answerable": 8, "ambiguous": 4, "missing": 4, "invalid": 4, "denied": 4}
    for name, total in expected.items():
        if report["counts"].get(name, {}).get("total") != total:
            print(f"category {name} has {report['counts'].get(name)} cases, expected {total}")
            return 1
    if report["failures"] or report["wrong_answers"] or report["unnecessary_stops"]:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
