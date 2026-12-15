"""Opt-in, synthetic-data-only answerability pilot for one report."""
from __future__ import annotations

import logging
import math
import os
import re
from datetime import timedelta
from typing import Callable

from agent.catalog import AS_OF_UTC, PROMOS_BY_ID
from agent.report_catalog import METRICS, ReportRequest
from agent.metrics import baseline_dates, eligible_stores, iter_daily_facts
from agent.sheets import (
    _chart, _emit_trace, _package, _percent, _remember, _sourced, _write,
    glue_table, initial_state, provenance,
)

logger = logging.getLogger(__name__)
LEAD = r"(?:(?:show(?: me)?|what (?:was|is)|calculate|give me) (?:the )?)?"
OUT_OF_SCOPE = re.compile(r"\b(?:shoppers?|customers?) (?:e-?mails?|addresses?|phone numbers?)\b")
EXPOSURE = re.compile(r"\b(?:saw|viewed|impressions?|exposure|reach)\b")


def _catalog_candidates(question: str) -> tuple[list[ReportRequest], bool]:
    """Conservative independent check of the model's proposed catalog scope.

    The grammar is shared; only catalog aliases change across metrics and
    promotions. Unrecognized phrases and dimensions never get a write plan.
    """
    matches = []
    needs_promotion = False
    for metric in METRICS.values():
        terms = "|".join(re.escape(alias) for alias in metric.aliases)
        comparison = (
            r"(?: (?:against|vs|versus|compared (?:with|to)) (?:the )?(?:handbook |prior )?baseline)?"
            if metric.calculation == "relative_change" else ""
        )
        if re.fullmatch(LEAD + rf"(?:{terms})", question):
            needs_promotion = True
        for promo in PROMOS_BY_ID.values():
            name = rf"(?:{re.escape(promo.name.lower())}|{re.escape(promo.promo_id.lower())})"
            scope = rf"(?:{name} (?:(?:promo|promotion) )?(?:{terms})|(?:{terms}) (?:for|of|from|during) (?:the )?{name}(?: (?:promo|promotion))?)"
            if re.fullmatch(LEAD + scope + comparison, question):
                matches.append(ReportRequest(metric, promo))
    return matches, needs_promotion


def _reply(decision: str, reason: str, message: str) -> dict:
    return {"decision": decision, "reason": reason, "message": message, "writes": [], "charts": []}


def run_pilot(prompt: str, propose: Callable[[str], dict], read_evidence: Callable[[ReportRequest], list[dict]]) -> dict:
    """The proposer never owns numbers, SQL, access, or write plans."""
    if not prompt.strip() or len(prompt) > 500:
        return _reply("ASK", "QUESTION_REQUIRED", "Ask a single question about a promotion's net sales or sales lift.")
    normalized = " ".join(prompt.lower().split()).rstrip("?.!")
    if OUT_OF_SCOPE.search(normalized):
        return _reply("DENIED", "OUTSIDE_PILOT_SCOPE", "This pilot cannot access shopper contact data.")
    if EXPOSURE.search(normalized):
        return _reply("STOP", "EXPOSURE_DATA_MISSING",
                      "This dataset records sales, not shopper exposure. I can't tell how many shoppers saw the promotion.")
    candidates, needs_promotion = _catalog_candidates(normalized)
    if needs_promotion:
        return _reply("ASK", "PROMOTION_REQUIRED",
                      "Which promotion? Resubmit with its name, for example, Blueberry Bash sales lift.")
    if len(candidates) != 1:
        return _reply("STOP", "REPORT_UNSUPPORTED",
                      "This pilot supports promotion net sales and sales lift across all eligible stores. It can't answer this question.")
    request = candidates[0]
    try:
        proposal = propose(prompt)
    except Exception:
        logger.warning("answerability pilot: planner unavailable")
        return _reply("STOP", "PLANNER_UNAVAILABLE", "I couldn't verify the requested report. No preview was created.")
    if not isinstance(proposal, dict) or (
        proposal.get("metric"), proposal.get("promotion")
    ) != (request.metric.id, request.promotion.promo_id):
        return _reply("STOP", "REPORT_UNCONFIRMED", "I couldn't confirm that the question matches this report. No preview was created.")
    try:
        rows = read_evidence(request)
    except Exception:
        logger.warning("answerability pilot: source unavailable")
        return _reply("STOP", "SOURCE_UNAVAILABLE", "The sales source couldn't be read. No preview was created.")
    expected = {store.store_id for store in eligible_stores(request.promotion.end)}
    if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
        return _reply("STOP", "INVALID_EVIDENCE", "The sales source returned an unexpected result.")
    stores = [row.get("store_id") for row in rows]
    if any(not isinstance(store, str) for store in stores) or set(stores) - expected or len(stores) != len(set(stores)):
        return _reply("STOP", "INVALID_EVIDENCE", "The source returned duplicate or unexpected store data.")
    if set(stores) != expected:
        return _reply("STOP", "MISSING_COVERAGE", "The sales source is missing one or more eligible stores.")
    for window in request.metric.windows:
        for row in rows:
            n = request.promotion.length_days
            count, days = row.get(window + "_rows"), row.get(window + "_days")
            if type(count) is not int or type(days) is not int:
                return _reply("STOP", "INVALID_EVIDENCE", "The sales source didn't provide valid coverage counts.")
            if count > days:
                return _reply("STOP", "INVALID_EVIDENCE", "The sales data contains duplicate or incomplete daily records.")
            if count != n or days != n:
                return _reply("STOP", "MISSING_COVERAGE", f"The {window} window is missing required daily sales data.")
            amount = row.get(window + "_sales")
            if type(amount) not in (int, float) or not math.isfinite(amount):
                return _reply("STOP", "INVALID_EVIDENCE", f"The {window} sales total is missing or invalid.")
    totals = {window: round(sum(row[window + "_sales"] for row in rows), 2) for window in request.metric.windows}
    if not all(math.isfinite(value) for value in totals.values()):
        return _reply("STOP", "INVALID_EVIDENCE", "The sales totals could not be represented as finite values.")
    if request.metric.calculation == "relative_change" and totals["baseline"] <= 0:
        return _reply("STOP", "INVALID_BASELINE", "The observed baseline isn't positive, so percentage sales lift is undefined.")
    return _answer(request, prompt, totals, len(rows))


def _dates(request: ReportRequest) -> dict[str, list]:
    promo = request.promotion
    windows = {"promo": [promo.start + timedelta(days=i) for i in range(promo.length_days)]}
    if "baseline" in request.metric.windows:
        windows["baseline"] = baseline_dates(promo)
    return windows


def evidence_sql(request: ReportRequest) -> str:
    windows = _dates(request)

    def dates(values):
        return ", ".join(f"DATE '{value.isoformat()}'" for value in values)

    columns = []
    for name, values in windows.items():
        in_window = f"sale_date IN ({dates(values)})"
        columns.extend((
            f"COUNT(CASE WHEN {in_window} THEN 1 END) AS {name}_rows",
            f"COUNT(DISTINCT CASE WHEN {in_window} AND net_sales IS NOT NULL THEN sale_date END) AS {name}_days",
            f"SUM(CASE WHEN {in_window} THEN net_sales END) AS {name}_sales",
        ))
    stores = ", ".join(f"'{store.store_id}'" for store in eligible_stores(request.promotion.end))
    return (
        f"SELECT store_id, {', '.join(columns)} FROM {glue_table('daily_sales')} "
        f"WHERE sku_id = '{request.promotion.sku_id}' AND store_id IN ({stores}) "
        f"AND sale_date IN ({dates(sum(windows.values(), []))}) GROUP BY store_id ORDER BY store_id"
    )


def read_evidence(request: ReportRequest) -> list[dict]:
    mode = os.environ.get("EXECUTION_MODE", "local").strip().lower()
    if mode == "context":
        from agent.context_exec import execute_sql
        return execute_sql(evidence_sql(request), ["daily_sales"])
    if mode != "local":
        raise ValueError("Unknown execution mode for answerability pilot.")

    by_day = {day: window for window, days in _dates(request).items() for day in days}
    stores = {store.store_id for store in eligible_stores(request.promotion.end)}
    groups: dict[tuple, list] = {}
    for fact in iter_daily_facts():
        store, day = fact["store_id"], fact["sale_date"]
        if store in stores and fact["sku_id"] == request.promotion.sku_id and day in by_day:
            groups.setdefault((store, by_day[day]), []).append(fact)
    result = []
    for store in sorted(stores):
        item = {"store_id": store}
        if not any((store, window) in groups for window in request.metric.windows):
            continue
        for window in request.metric.windows:
            facts = groups.get((store, window), [])
            item[window + "_rows"] = len(facts)
            item[window + "_days"] = len({fact["sale_date"] for fact in facts})
            item[window + "_sales"] = round(sum(fact["net_sales"] for fact in facts), 2)
        result.append(item)
    return result


def _answer(request: ReportRequest, prompt: str, totals: dict, stores: int) -> dict:
    metric, promo = request.metric, request.promotion
    sheet = f"{promo.name[:21]} {'Lift' if metric.calculation == 'relative_change' else 'Sales'}"
    source = "daily_sales"

    def sourced(window):
        return _sourced(totals[window], provenance(source, "net_sales", f"{promo.name} {window}", metric.rules))

    if metric.calculation == "relative_change":
        values = [["Comparison", "Net sales", "Sales lift"], ["Handbook baseline", sourced("baseline")],
                  ["Promotion", sourced("promo"), "=B3/B2-1"]]
        summary = f"{promo.name} net sales lift was {_percent(totals['promo'] / totals['baseline'] - 1)} across {stores} eligible stores."
        charts = [_chart(sheet, "COLUMN", "Net sales by period", "A1:B3", "E2")]
    else:
        values = [["Period", "Net sales"], ["Promotion", sourced("promo")]]
        summary = f"{promo.name} net sales were ${totals['promo']:,.2f} across {stores} eligible stores."
        charts = []
    state = initial_state()
    _remember(state, step=metric.id, target_tab=sheet, as_of_utc=AS_OF_UTC, row_count=stores,
              handbook_rules=",".join(metric.rules), source=source, sql=evidence_sql(request))
    result = _package(metric.id, f"{promo.name} {metric.title.lower()}", [summary], state, prompt, sheet,
                      [_write(sheet, values, {"currency": ["B"], "percent": ["C"]} if charts else {"currency": ["B"]})],
                      charts, metric.rules)
    result.update(decision="ANSWER", reason="VERIFIED", message=summary)
    return result


def log_decision(prompt: str, result: dict) -> None:
    logger.info("answerability pilot: %s/%s", result["decision"], result["reason"])
    if result["decision"] == "ANSWER":
        _emit_trace(result["intent"], prompt, result["handbook_rules"])
